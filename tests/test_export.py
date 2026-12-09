"""Local read-only reminder export never decrypts secrets or exposes auth data."""
from datetime import date
import json
import sys

from hub.cli import main, export_snapshot
from hub.providers import Credentials, LibraryItem, Snapshot
from hub.store import Store
from hub.sync import SyncService


def test_export_read_only_without_decrypting_secrets(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state')
    store.set_credentials('paloalto', Credentials('private-card', 'private-pin'))
    store.set_admin_password('private dashboard password')
    token, csrf = store.new_session(authenticated=True)
    SyncService(store, lambda *_: Snapshot((
        LibraryItem('loan', 'Title\x1b[31m\u202e', 'Checked out', due_date=date(2026, 11, 20), author='Author', item_id='copy-1'),
        LibraryItem('hold', 'Ready for pickup', 'Ready', pickup_deadline=date(2026, 11, 15), pickup_location='Main', queue_position=0),
    ))).sync('paloalto')
    # Extra fields in persisted data must not accidentally become part of the API.
    with store.connection() as con:
        row = con.execute("SELECT data FROM items WHERE library_id='paloalto' AND ordinal=0").fetchone()
        data = json.loads(row['data'])
        data.update({'credentials':'forbidden-secret', 'cookie':'forbidden-cookie'})
        con.execute("UPDATE items SET data=? WHERE library_id='paloalto' AND ordinal=0", (json.dumps(data),))
    before = store.database.read_bytes()
    def forbidden(*_):
        raise AssertionError('Export must not decrypt credentials')
    monkeypatch.setattr(store.cipher, 'decrypt', forbidden)
    monkeypatch.setattr(store, 'get_credentials', forbidden)
    exported = export_snapshot(store)
    assert store.database.read_bytes() == before
    assert set(exported) == {'schema_version','exported_at','libraries','items'}
    assert exported['schema_version'] == 1
    assert len(exported['libraries']) == 3
    paloalto = exported['libraries'][0]
    assert paloalto['library_id'] == 'paloalto' and paloalto['connected']
    assert paloalto['last_success'] and paloalto['error'] is None
    assert len(exported['items']) == 2
    assert exported['items'][0]['pickup_deadline'] == '2026-11-15'
    loan = exported['items'][1]
    assert loan['title'] == 'Title[31m'
    assert set(loan) == {'library_id','library_name','kind','title','status','due_date','pickup_deadline','item_id','author','pickup_location','queue_position','format','source_url','material_scope','card_id','card_label'}
    serialized = json.dumps(exported)
    for secret in ('private-card','private-pin','private dashboard password',token,csrf,'forbidden-secret','forbidden-cookie'):
        assert secret not in serialized
    assert '\\u001b' not in serialized and '\\u202e' not in serialized


def test_cli_export_noninteractive_no_web_login_or_decryption(tmp_path, monkeypatch, capsys):
    state = tmp_path / 'state'
    store = Store(state)
    store.set_credentials('sjpl', Credentials('private-card', 'private-pin'))
    monkeypatch.setenv('LIBRARY_HUB_DATA_DIR', str(state))
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    def forbidden(*_):
        raise AssertionError('Export must not decrypt credentials')
    monkeypatch.setattr('cryptography.fernet.Fernet.decrypt', forbidden)
    assert main(['export']) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported['items'] == []
    assert exported['libraries'][1]['connected']
    assert exported['libraries'][1]['last_success'] is None
    assert exported['libraries'][1]['stale']


def test_export_errors_are_fixed_safe_messages(tmp_path):
    store = Store(tmp_path / 'state')
    store.record_failure('sunnyvale', 'UntrustedProviderError', 'private upstream response body')
    exported = export_snapshot(store)
    assert 'private upstream response body' not in json.dumps(exported)
    assert exported['libraries'][2]['error_code'] == 'SyncFailed'


def test_export_needs_no_key_and_uses_readonly_database(tmp_path, monkeypatch):
    import sqlite3
    import pytest
    store = Store(tmp_path / 'state')
    store.set_credentials('sjpl', Credentials('private-card', 'private-pin'))
    (store.directory / 'fernet.key').unlink()
    monkeypatch.setenv('LIBRARY_HUB_DATA_DIR', str(store.directory))
    before = store.database.read_bytes()
    exported = export_snapshot()
    assert exported['libraries'][1]['connected']
    assert store.database.read_bytes() == before
    assert not (store.directory / 'fernet.key').exists()
    reader = Store.open_readonly(store.directory)
    with pytest.raises(sqlite3.OperationalError):
        reader.record_attempt('sjpl')
    store.directory.chmod(0o755)
    with pytest.raises(PermissionError):
        Store.open_readonly(store.directory)
