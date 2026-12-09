"""Registry validation and byte-preserving additive migration regressions."""
from datetime import date
import json
import sqlite3
import threading

from cryptography.fernet import Fernet
import pytest

from hub.libraries import validate_catalog_id, parse_catalog_url, validate_library_name
from hub.providers import Credentials, LIBRARIES, LibraryItem, Snapshot, UnknownLibrary
from hub.store import Store
from hub.sync import SyncBusy, SyncService, sync_lock


@pytest.mark.parametrize('identifier', ['a', 'test-library', 'a' * 63, 'x0'])
def test_valid_catalog(identifier):
    assert validate_catalog_id(identifier) == identifier
    for suffix in ('', '/'):
        assert parse_catalog_url(f'https://{identifier}.bibliocommons.com{suffix}') == identifier


@pytest.mark.parametrize('value', [None, 1, [], '', 'A', 'a' * 64, '0abc', '-abc', 'abc-',
    'a_b', 'a.b', 'a\nb', 'a\n', 'аbc', 'gateway', 'api', 'www', 'secure', 'auth',
    'sso', 'assets', 'cdn', 'help', 'support', 'login'])
def test_invalid_catalog_fixed_errors(value):
    with pytest.raises(ValueError, match='^Invalid catalog identifier$'):
        validate_catalog_id(value)


@pytest.mark.parametrize('value', [None, 1, [], '', 'https://www.bibliocommons.com',
    'http://test.bibliocommons.com', 'HTTPS://test.bibliocommons.com',
    'https://TEST.bibliocommons.com', 'https://test.BIBLIOCOMMONS.com',
    'https://a.test.bibliocommons.com', 'https://test.bibliocommons.com.evil.invalid',
    'https://test.bibliocommons.com:443', 'https://u@test.bibliocommons.com',
    'https://test.bibliocommons.com?', 'https://test.bibliocommons.com#',
    'https://test.bibliocommons.com/path', 'https://test.bibliocommons.com//',
    ' https://test.bibliocommons.com', 'https://test.bibliocommons.com\n',
    'https://te%73t.bibliocommons.com', 'https://test.bibliocommons.com\\@evil.invalid'])
def test_invalid_catalog_url_fixed_errors(value):
    with pytest.raises(ValueError, match='^Invalid catalog URL$'):
        parse_catalog_url(value)


@pytest.mark.parametrize('value', [None, 3, [], '', ' \t ', 'x' * 121, 'hello\x00world',
    'hello\nworld', '\x7f', '\x85', '\ud800'])
def test_invalid_names(value):
    with pytest.raises(ValueError, match='^Invalid library name$'):
        validate_library_name(value)


def test_names_preserved():
    for name in ('San José Public Library', ' 図書館 ', 'x' * 120):
        assert validate_library_name(name) == name


def protected_rows(store):
    with store.connection() as con:
        return {table: [tuple(row) for row in con.execute(f'SELECT * FROM {table} ORDER BY 1')]
                for table in ('accounts', 'meta', 'sessions', 'library_state', 'items', 'rate_limits')}


def test_legacy_migration_preserves_every_protected_value(tmp_path):
    directory = tmp_path / 'legacy'
    directory.mkdir(mode=0o700)
    key = Fernet.generate_key()
    key_file = directory / 'fernet.key'
    key_file.write_bytes(key)
    key_file.chmod(0o600)
    database = directory / 'hub.sqlite3'
    cipher = Fernet(key).encrypt(json.dumps({'card_number':'synthetic-card', 'pin':'synthetic-pin'}).encode())
    raw = '{"kind":"loan", "title":"Legacy", "library_name":"Old saved name", "library_id":"paloalto", "due_date":"2026-12-01"}'
    with sqlite3.connect(database) as con:
        con.executescript('''
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE accounts (library_id TEXT PRIMARY KEY, credentials BLOB NOT NULL);
            CREATE TABLE library_state (library_id TEXT PRIMARY KEY, last_attempt TEXT, last_success TEXT, error_code TEXT, error TEXT);
            CREATE TABLE items (library_id TEXT NOT NULL, ordinal INTEGER NOT NULL, deadline TEXT, data TEXT NOT NULL, PRIMARY KEY(library_id,ordinal));
            CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, authenticated INTEGER NOT NULL, expires REAL NOT NULL);
            CREATE TABLE rate_limits (key TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL);
        ''')
        con.execute('INSERT INTO accounts VALUES (?,?)', ('paloalto', cipher))
        con.execute('INSERT INTO meta VALUES (?,?)', ('admin_password', '{"salt":"unchanged", "digest":"unchanged"}'))
        con.execute('INSERT INTO sessions VALUES (?,?,?,?)', ('opaque-hash', 'opaque-csrf', 1, 9000000000.125))
        for identifier in LIBRARIES:
            con.execute('INSERT INTO library_state VALUES (?,?,?,?,?)', (identifier, '2026-11-01T01:02:03+00:00', '2026-11-01T01:02:04+00:00', None, None))
        con.execute('INSERT INTO items VALUES (?,?,?,?)', ('paloalto', 0, '2026-12-01', raw))
        con.execute('INSERT INTO rate_limits VALUES (?,?,?)', ('opaque-key', 42, 3))
    database.chmod(0o600)
    reader = Store.open_readonly(directory)
    before = protected_rows(reader)
    store = Store(directory)
    assert store.libraries() == LIBRARIES
    assert protected_rows(store) == before
    assert key_file.read_bytes() == key
    assert store.get_credentials('paloalto') == Credentials('synthetic-card', 'synthetic-pin')
    store.update_library('paloalto', 'Renamed library', False)
    reopened = Store(directory)
    assert reopened.require_library('paloalto', include_disabled=True) == 'paloalto'
    assert 'paloalto' not in reopened.libraries()
    assert reopened.libraries(include_disabled=True)['paloalto'] == 'Renamed library'
    assert protected_rows(reopened) == before
    assert key_file.read_bytes() == key
    reopened.update_library('paloalto', 'Renamed library', True)
    assert protected_rows(reopened) == before
    assert reopened.items('paloalto')[0]['library_name'] == 'Renamed library'
    assert reopened.status()[0]['name'] == 'Renamed library'
    assert reopened.read_snapshot()['items'][0]['library_name'] == 'Renamed library'
    assert protected_rows(reopened) == before


def test_add_duplicate_limit_and_atomic_state(tmp_path):
    store = Store(tmp_path / 'state')
    identifier = store.add_library('A library', 'https://example-library.bibliocommons.com/')
    assert identifier == 'example-library'
    definition = next(row for row in store.library_definitions() if row['library_id'] == identifier)
    assert definition == {'library_id':identifier, 'name':'A library',
                          'catalog_url':'https://example-library.bibliocommons.com', 'enabled':True}
    assert next(s for s in store.status() if s['library_id'] == identifier)['last_success'] is None
    with pytest.raises(ValueError):
        store.add_library('Duplicate', definition['catalog_url'])
    with store.connection() as con:
        con.execute("CREATE TRIGGER fail_state BEFORE INSERT ON library_state WHEN new.library_id='atomic' BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.add_library('Atomic', 'https://atomic.bibliocommons.com')
    assert 'atomic' not in store.libraries(include_disabled=True)
    for index in range(96):
        store.add_library(f'Test {index}', f'https://test-{index}.bibliocommons.com')
    assert len(store.library_definitions()) == 100
    with pytest.raises(ValueError):
        store.add_library('Over limit', 'https://overflow.bibliocommons.com')
    assert len(Store(store.directory).library_definitions()) == 100


def test_invalid_registry_mutations_and_missing_selection(tmp_path):
    store = Store(tmp_path / 'state')
    for bad in (None, '', [], 'missing', 'secret\n'):
        with pytest.raises(UnknownLibrary, match='^Unsupported library identifier$'):
            store.require_library(bad)
        with pytest.raises(UnknownLibrary):
            store.items(bad) if bad is not None else store.require_library(bad)
    for name, enabled in [('', True), ('Valid', 1), ('Valid', 'false'), ('bad\n', False)]:
        with pytest.raises(ValueError):
            store.update_library('paloalto', name, enabled)
    with pytest.raises(UnknownLibrary):
        store.update_library('missing', 'Valid', False)
    for name, url in [('', 'https://test.bibliocommons.com'), ('Valid', 'https://evil.invalid')]:
        with pytest.raises(ValueError):
            store.add_library(name, url)
    assert store.libraries() == LIBRARIES


def test_non_destructive_hide_and_disabled_credentials(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state')
    identifier = store.add_library('Custom', 'https://custom.bibliocommons.com')
    store.set_credentials(identifier, Credentials('synthetic-card', 'synthetic-pin'))
    assert SyncService(store, lambda *_: Snapshot((LibraryItem('loan', 'Saved', 'out', due_date=date(2026, 12, 1)),))).sync(identifier)[identifier]['ok']
    before = protected_rows(store)
    key = (store.directory / 'fernet.key').read_bytes()
    monkeypatch.setattr(store, 'set_credentials', lambda *_: pytest.fail('Metadata must not reset credentials'))
    store.update_library(identifier, 'New custom name', False)
    assert store.items() == []
    with pytest.raises(UnknownLibrary):
        store.items(identifier)
    assert store.items(identifier, include_disabled=True)[0]['library_name'] == 'New custom name'
    assert store.get_credentials(identifier) == Credentials('synthetic-card', 'synthetic-pin')
    assert identifier not in store.libraries()
    assert identifier in store.libraries(include_disabled=True)
    assert len(store.status()) == 3 and len(store.status(include_disabled=True)) == 4
    assert len(store.read_snapshot()['items']) == 0
    assert len(store.read_snapshot(include_disabled=True)['items']) == 1
    assert protected_rows(store) == before
    store.update_library(identifier, 'New custom name', True)
    assert store.items()[0]['library_name'] == 'New custom name'
    assert protected_rows(store) == before
    assert (store.directory / 'fernet.key').read_bytes() == key
    # Saving credentials for a hidden registration remains supported.
    store.update_library(identifier, 'New custom name', False)
    Store(store.directory).set_credentials(identifier, Credentials('other', 'other'))
    assert store.get_credentials(identifier) == Credentials('other', 'other')


def test_registry_mutations_share_sync_lock(tmp_path):
    store = Store(tmp_path / 'state')
    with sync_lock(store):
        with pytest.raises(SyncBusy):
            store.update_library('paloalto', 'Changed', False)
        with pytest.raises(SyncBusy):
            store.add_library('Changed', 'https://changed.bibliocommons.com')
    assert store.libraries() == LIBRARIES


def test_read_snapshot_has_one_coherent_transaction(tmp_path):
    from contextlib import contextmanager
    store = Store(tmp_path / 'state')
    store.save_snapshot('paloalto', Snapshot((LibraryItem('loan', 'Saved', 'out'),)))
    original = store.connection
    statements = []
    @contextmanager
    def traced():
        with original() as con:
            con.set_trace_callback(statements.append)
            yield con
    store.connection = traced
    snapshot = store.read_snapshot()
    assert snapshot['items'][0]['library_name'] == snapshot['libraries'][0]['name']
    assert statements[0] == 'BEGIN'
    assert statements[-1] == 'COMMIT'
    assert sum(statement == 'BEGIN' for statement in statements) == 1
    assert sum(statement.lstrip().upper().startswith('SELECT') for statement in statements) >= 2
