"""Provider registry integration; synthetic rows only, no live authentication."""
from datetime import date, datetime, timezone
import json

import pytest

from hub import providers
from hub.cli import export_snapshot
from hub.libraries import parse_catalog_spec, parse_catalog_url
from hub.providers import Credentials, LibraryItem, Snapshot, UnknownLibrary
from hub.reminders import plan_export_reminders
from hub.store import Store
from hub.sync import SyncService

MV = 'https://librarycatalog.mountainview.gov'


def test_exact_mountain_view_spec_and_legacy():
    for suffix in ('', '/'):
        assert parse_catalog_spec(MV + suffix) == {
            'library_id':'mountainview', 'provider':'vega', 'catalog_url':MV}
        assert parse_catalog_url(MV + suffix) == 'mountainview'
    assert parse_catalog_spec('https://custom.bibliocommons.com/') == {
        'library_id':'custom', 'provider':'bibliocommons',
        'catalog_url':'https://custom.bibliocommons.com'}


@pytest.mark.parametrize('url', [MV + ':443', MV + '?', MV + '#', MV + '/account',
    MV + '//', MV + '\n', MV.upper(), MV.replace('https:', 'http:'),
    MV.replace('https://', 'https://user@'), MV + '.evil.invalid',
    'https://mvpl.na5.iiivega.com', 'https://other.iiivega.com'])
def test_unreviewed_vega_origins_rejected(url):
    with pytest.raises(ValueError):
        parse_catalog_spec(url)


def test_provider_registry_dispatch_export_and_hide(tmp_path, monkeypatch):
    from hub import vega
    store = Store(tmp_path / 'state')
    assert set(store.libraries()) == {'paloalto', 'sjpl', 'sunnyvale'}
    identifier = store.add_library('Mountain View', MV + '/')
    assert identifier == 'mountainview'
    assert store.catalogs()[identifier] == {'provider':'vega', 'catalog_url':MV}
    assert next(x for x in store.library_definitions() if x['library_id']==identifier) == {
        'library_id':identifier, 'name':'Mountain View', 'catalog_url':MV, 'enabled':True}
    store.set_credentials(identifier, Credentials('synthetic-card', 'synthetic-pin'))
    calls = []
    snapshot = Snapshot((LibraryItem('loan', 'Synthetic physical book', 'Checked Out',
        due_date=date(2026, 11, 14), item_id='transaction-1', format='Book', source_url=MV),))
    def fetch(card, pin, *, catalog_url):
        calls.append((card, pin, catalog_url))
        return snapshot
    monkeypatch.setattr(vega, 'fetch', fetch)
    assert SyncService(store).sync(identifier)[identifier]['ok']
    assert calls == [('synthetic-card','synthetic-pin',MV)]
    state = next(s for s in store.read_snapshot()['libraries'] if s['library_id']==identifier)
    assert (state['provider'], state['catalog_url']) == ('vega', MV)
    exported = export_snapshot(Store.open_readonly(store.directory))
    assert exported['items'][0]['source_url'] == MV
    reminder = plan_export_reminders(exported, datetime(2026,11,13,18,tzinfo=timezone.utc))
    assert 'Synthetic physical book' in reminder['text'] and reminder['fingerprints']
    with store.connection() as con:
        cipher = con.execute('SELECT credentials FROM accounts WHERE library_id=?',(identifier,)).fetchone()[0]
        raw = con.execute('SELECT data FROM items WHERE library_id=?',(identifier,)).fetchone()[0]
    store.update_library(identifier, 'Renamed', False)
    assert identifier not in store.catalogs()
    assert store.catalogs(include_disabled=True)[identifier]['provider'] == 'vega'
    assert export_snapshot(store)['items'] == []
    with pytest.raises(UnknownLibrary):
        SyncService(store).sync(identifier)
    reopened = Store(store.directory)
    with reopened.connection() as con:
        assert con.execute('SELECT credentials FROM accounts WHERE library_id=?',(identifier,)).fetchone()[0] == cipher
        assert con.execute('SELECT data FROM items WHERE library_id=?',(identifier,)).fetchone()[0] == raw


def test_pair_corruption_fails_closed_before_dispatch(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state')
    store.add_library('Mountain View', MV)
    with store.connection() as con:
        con.execute("UPDATE library_registry SET provider='bibliocommons' WHERE library_id='mountainview'")
    with pytest.raises(ValueError):
        store.catalogs()
    with pytest.raises(ValueError):
        store.read_snapshot()
    calls = []
    monkeypatch.setattr('hub.bibliocommons.fetch', lambda *a: calls.append(a))
    with pytest.raises(ValueError):
        providers.fetch_snapshot('mountainview', Credentials('synthetic','synthetic'),
            libraries={'mountainview':'Mountain View'},
            catalogs={'mountainview':{'provider':'bibliocommons','catalog_url':MV}})
    assert not calls


def test_export_rejects_noncanonical_vega_source(tmp_path):
    store = Store(tmp_path / 'state')
    store.add_library('Mountain View', MV)
    store.save_snapshot('mountainview', Snapshot((LibraryItem('loan','Synthetic','Out',source_url=MV+'/?code=synthetic'),)))
    with pytest.raises(ValueError, match='Unsafe source URL'):
        export_snapshot(store)


def protected_rows(store):
    with store.connection() as con:
        return {table:[tuple(r) for r in con.execute(f'SELECT * FROM {table} ORDER BY 1')]
                for table in ('accounts','meta','sessions','library_state','items','rate_limits')}


def test_additive_existing_three_column_registry_migration_preserves_all_six_tables(tmp_path):
    store = Store(tmp_path / 'synthetic-legacy')
    identifier = store.add_library('Legacy custom', 'https://custom.bibliocommons.com')
    store.set_credentials(identifier,Credentials('synthetic-card','synthetic-pin'))
    store.set_admin_password('synthetic dashboard password')
    store.new_session(authenticated=True)
    store.rate_limit('synthetic-key',5,60)
    store.record_attempt(identifier)
    store.save_snapshot(identifier,Snapshot((LibraryItem('loan','Synthetic legacy book','Out',
                        source_url='https://custom.bibliocommons.com/v2/checkedout'),)))
    store.update_library(identifier,'Renamed and hidden',False)
    # Reconstruct only the legacy three-column registry in a private test DB.
    with store.connection() as con:
        rows = [tuple(r) for r in con.execute('SELECT library_id,name,enabled FROM library_registry ORDER BY library_id')]
        con.execute('DROP TABLE library_registry')
        con.execute('CREATE TABLE library_registry (library_id TEXT PRIMARY KEY,name TEXT NOT NULL,enabled INTEGER NOT NULL)')
        con.executemany('INSERT INTO library_registry VALUES (?,?,?)',rows)
    before = protected_rows(store)
    key = (store.directory/'fernet.key').read_bytes()
    reopened = Store(store.directory)
    assert protected_rows(reopened) == before
    assert (store.directory/'fernet.key').read_bytes() == key
    assert reopened.get_credentials(identifier) == Credentials('synthetic-card','synthetic-pin')
    with reopened.connection() as con:
        assert [tuple(r) for r in con.execute('SELECT library_id,name,enabled FROM library_registry ORDER BY library_id')] == rows
        assert {r['name']:r['type'] for r in con.execute('PRAGMA table_info(library_registry)')}['provider'] == 'TEXT'
        assert {r['name']:r['type'] for r in con.execute('PRAGMA table_info(library_registry)')}['catalog_url'] == 'TEXT'
    assert reopened.catalogs(include_disabled=True)[identifier] == {
        'provider':'bibliocommons','catalog_url':'https://custom.bibliocommons.com'}
    assert 'mountainview' not in reopened.libraries(include_disabled=True)
    reopened.add_library('Mountain View',MV)
    with reopened.connection() as con:
        assert con.execute('SELECT credentials FROM accounts WHERE library_id=?',('mountainview',)).fetchone() is None
    for table,values in before.items():
        actual = protected_rows(reopened)[table]
        # Only a new, empty MV library_state row is additive.
        if table == 'library_state': actual = [r for r in actual if r[0] != 'mountainview']
        assert actual == values


def test_real_adapter_synthetic_transport_preserves_snapshot_on_partial_failure(tmp_path,monkeypatch):
    import httpx
    from hub import vega
    from test_vega import SyntheticFlow
    store = Store(tmp_path/'state')
    store.add_library('Mountain View',MV)
    store.set_credentials('mountainview',Credentials('synthetic-card','synthetic-pin'))
    real = vega.fetch
    flow = SyntheticFlow()
    monkeypatch.setattr(vega,'fetch',lambda card,pin,**kwargs:real(card,pin,transport=httpx.MockTransport(flow),**kwargs))
    assert SyncService(store).sync('mountainview')['mountainview']['ok']
    before_items = store.items('mountainview')
    before_success = next(x for x in store.status() if x['library_id']=='mountainview')['last_success']
    flow = SyntheticFlow('holds-fail')
    result = SyncService(store).sync('mountainview')['mountainview']
    assert result['error_code'] == 'ConnectorUnavailable'
    assert store.items('mountainview') == before_items
    state = next(x for x in store.status() if x['library_id']=='mountainview')
    assert state['last_success'] == before_success and state['stale']
    assert 'synthetic-' not in json.dumps(result)


def test_export_uses_coherent_snapshot_metadata_not_catalogs_reread(tmp_path,monkeypatch):
    store = Store(tmp_path/'state')
    store.add_library('Mountain View',MV)
    store.save_snapshot('mountainview',Snapshot((LibraryItem('loan','Synthetic','Out',source_url=MV),)))
    monkeypatch.setattr(store,'catalogs',lambda *a,**k:pytest.fail('Metadata must come from the same snapshot read'))
    assert export_snapshot(store)['items'][0]['source_url'] == MV
