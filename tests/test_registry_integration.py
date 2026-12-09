"""Registry flows exercise real Store/adapter/export with mocked transport only."""
from datetime import date, datetime, timedelta, timezone
import json
import sys

import pytest
from fastapi.testclient import TestClient

from hub import bibliocommons, providers
from hub.cli import export_snapshot, main
from hub.config import Settings
from hub.providers import Credentials, LIBRARIES, InvalidSnapshot, LibraryItem, Snapshot, UnknownLibrary
from hub.reminders import plan_export_reminders
from hub.store import Store
from hub.sync import SyncService, sync_lock


def response(identifier):
    return {'loans':[{'id':'copy-1', 'title':'Custom physical book', 'author':'Author',
                      'due_date':(datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat(),
                      'pickup_by':None, 'pickup_location':None, 'status':'CHECKED_OUT',
                      'format':'BOOK', 'source_url':f'https://{identifier}.bibliocommons.com/v2/checkedout'}],
            'holds':[]}


def test_registry_default_adapter_export_reminder_and_rename(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state')
    identifier = store.add_library('Custom library', 'https://custom.bibliocommons.com/')
    store.set_credentials(identifier, Credentials('synthetic-card', 'synthetic-pin'))
    calls = []
    def fetch(library_id, card, pin):
        calls.append((library_id, card, pin))
        return response(library_id)
    monkeypatch.setattr(bibliocommons, 'fetch', fetch)
    assert SyncService(store).sync(identifier) == {identifier:{'ok':True, 'error_code':None, 'error':None}}
    assert calls == [(identifier, 'synthetic-card', 'synthetic-pin')]
    store.update_library(identifier, 'Renamed custom library', True)
    # APIs get current names from parsed copies, export consumes same read model.
    from hub.app import create_app
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False,
                              trusted_origins=('https://localhost',)), store=store)
    # A session alone is not authenticated until local admin setup exists.
    store.create_first_admin('synthetic dashboard password')
    session, _ = store.new_session(authenticated=True)
    with TestClient(app, base_url='https://localhost') as client:
        client.cookies.set('library_hub_session', session)
        items = client.get(f'/api/items?library={identifier}')
        assert items.status_code == 200
        assert items.json()['items'][0]['library_name'] == 'Renamed custom library'
        states = client.get('/api/status').json()['libraries']
        assert next(s for s in states if s['library_id'] == identifier)['name'] == 'Renamed custom library'
    before = store.database.read_bytes()
    # No export path is allowed to open/decrypt the key.
    def forbidden(*args, **kwargs):
        raise AssertionError('Export must not open encryption key')
    monkeypatch.setattr('hub.store.private_file', forbidden)
    monkeypatch.setattr('cryptography.fernet.Fernet.decrypt', forbidden)
    reader = Store.open_readonly(store.directory)
    exported = export_snapshot(reader)
    assert exported['schema_version'] == 1
    assert exported['items'][0]['library_name'] == 'Renamed custom library'
    assert exported['items'][0]['source_url'] == 'https://custom.bibliocommons.com/v2/checkedout'
    reminder = plan_export_reminders(exported, datetime.now(timezone.utc))
    assert 'Renamed custom library' in reminder['text']
    assert 'Custom physical book' in reminder['text']
    assert reminder['fingerprints']
    assert store.database.read_bytes() == before
    assert 'synthetic-card' not in json.dumps(exported) and 'synthetic-pin' not in json.dumps(exported)


def test_optional_mapping_enforced_and_validation_retained(monkeypatch):
    calls = []
    monkeypatch.setattr(bibliocommons, 'fetch', lambda *args: calls.append(args) or response(args[0]))
    creds = Credentials('synthetic-card', 'synthetic-pin')
    assert providers.require_library('custom', {'custom':'Custom'}) == 'custom'
    for identifier, mapping in [('custom', None), ('paloalto', {}), ('missing', {'custom':'Custom'})]:
        with pytest.raises(UnknownLibrary):
            providers.fetch_snapshot(identifier, creds, libraries=mapping)
    assert calls == []
    assert providers.fetch_snapshot('custom', creds, libraries={'custom':'Custom'}).items[0].kind == 'loan'
    data = response('custom')
    data['loans'][0]['source_url'] = 'https://evil.invalid'
    monkeypatch.setattr(bibliocommons, 'fetch', lambda *_: data)
    with pytest.raises(InvalidSnapshot):
        providers.fetch_snapshot('custom', creds, libraries={'custom':'Custom'})


def test_only_enabled_sync_all_disabled_and_reenable(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state')
    custom = store.add_library('Custom', 'https://custom.bibliocommons.com')
    store.set_credentials(custom, Credentials('synthetic-card', 'synthetic-pin'))
    calls = []
    service = SyncService(store, lambda identifier, credentials: calls.append(identifier) or Snapshot((LibraryItem('loan', 'Saved', 'out'),)))
    service.sync(custom)
    with store.connection() as con:
        protected = [tuple(r) for r in con.execute('SELECT * FROM items')]
        ciphertext = con.execute('SELECT credentials FROM accounts').fetchone()[0]
    for identifier, name in store.libraries().items():
        store.update_library(identifier, name, False)
    calls.clear()
    assert service.sync() == {}
    assert store.status() == [] and store.items() == []
    assert store.read_snapshot() == {'libraries':[], 'cards':[], 'items':[]}
    assert export_snapshot(store)['items'] == [] and export_snapshot(store)['libraries'] == []
    assert plan_export_reminders(export_snapshot(store), datetime.now(timezone.utc)) == {'text':'', 'fingerprints':[]}
    for identifier in (custom, 'missing', ''):
        with pytest.raises(UnknownLibrary):
            service.sync(identifier)
    assert calls == []
    store.update_library(custom, 'Renamed', True)
    assert store.items()[0]['library_name'] == 'Renamed'
    assert service.sync() == {custom:{'ok':True,'error_code':None,'error':None}}
    assert calls == [custom]
    with store.connection() as con:
        assert con.execute('SELECT credentials FROM accounts').fetchone()[0] == ciphertext
        # Rename/hide did not rewrite persisted item snapshots.
        assert protected[0][3].find('Custom') >= 0


def test_sync_registry_discovery_occurs_inside_lock(tmp_path, monkeypatch):
    import fcntl
    store = Store(tmp_path / 'state')
    real = store.libraries
    calls = []
    def checked(*args, **kwargs):
        with pytest.raises(Exception) as error:
            with sync_lock(store):
                pass
        assert type(error.value).__name__ == 'SyncBusy'
        calls.append(True)
        return real(*args, **kwargs)
    monkeypatch.setattr(store, 'libraries', checked)
    SyncService(store, lambda *_: Snapshot(())).sync()
    assert calls


def test_cli_registered_additions_and_safe_missing_errors(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path / 'state')
    store.add_library('Custom', 'https://custom.bibliocommons.com')
    monkeypatch.setenv('LIBRARY_HUB_DATA_DIR', str(store.directory))
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    replies = iter(['synthetic-card', 'synthetic-pin'])
    monkeypatch.setattr('hub.cli.getpass.getpass', lambda _: next(replies))
    assert main(['connect', 'custom']) == 0
    monkeypatch.setattr(bibliocommons, 'fetch', lambda identifier, *_: response(identifier))
    assert main(['sync', 'custom']) == 0
    assert main(['export']) == 0
    captured = capsys.readouterr()
    assert 'synthetic-card' not in captured.out + captured.err
    monkeypatch.setattr('hub.cli.getpass.getpass', lambda *_: pytest.fail('Validate selection before prompts'))
    for command in ('connect', 'sync'):
        assert main([command, 'do-not-echo-selection-secret']) == 2
        captured = capsys.readouterr()
        assert 'do-not-echo-selection-secret' not in captured.out + captured.err
        assert 'Unsupported library identifier' in captured.err
