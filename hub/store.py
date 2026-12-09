"""Private SQLite state with additive card mappings and atomic per-card snapshots."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from cryptography.fernet import Fernet
from hub.libraries import parse_catalog_spec, validate_catalog_spec, validate_library_name
from hub.providers import Credentials, LIBRARIES, NotConfigured, require_library, validate_snapshot


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def private_file(path: Path):
    """Create/open an owned regular file without following a final symlink."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_nlink != 1:
        os.close(fd)
        raise PermissionError('Private state must be owned regular files with one link')
    os.fchmod(fd, 0o600)
    return fd


class UnknownCard(ValueError):
    """Fixed safe membership error, never an echo of a supplied identifier."""

    def __init__(self):
        super().__init__('Unsupported card identifier')


class Store:
    def __init__(self, directory: Path):
        self.directory = Path(directory).expanduser().absolute()
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        metadata = self.directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise PermissionError('State directory must be an owned directory, not a symlink')
        self.directory.chmod(0o700)
        self.database = self.directory / 'hub.sqlite3'
        init_fd = private_file(self.directory / 'setup.lock')
        try:
            fcntl.flock(init_fd, fcntl.LOCK_EX)
            key_fd = private_file(self.directory / 'fernet.key')
            try:
                if os.fstat(key_fd).st_size == 0:
                    # Never silently replace a missing/lost key for existing credentials.
                    if self.database.exists() and self.database.stat().st_size > 0:
                        raise RuntimeError('Missing encryption key for existing database; restore the key')
                    os.write(key_fd, Fernet.generate_key())
                    os.fsync(key_fd)
                os.lseek(key_fd, 0, os.SEEK_SET)
                self.cipher = Fernet(os.read(key_fd, 256))
            finally:
                os.close(key_fd)
            os.close(private_file(self.database))
            with self.connection() as con:
                con.executescript('''
                    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS accounts (library_id TEXT PRIMARY KEY, credentials BLOB NOT NULL);
                    CREATE TABLE IF NOT EXISTS library_state (
                        library_id TEXT PRIMARY KEY, last_attempt TEXT, last_success TEXT,
                        error_code TEXT, error TEXT
                    );
                    CREATE TABLE IF NOT EXISTS items (
                        library_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                        deadline TEXT, data TEXT NOT NULL,
                        PRIMARY KEY(library_id, ordinal)
                    );
                    CREATE TABLE IF NOT EXISTS sessions (
                        token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL,
                        authenticated INTEGER NOT NULL, expires REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rate_limits (
                        key TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS library_registry (
                        library_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                        enabled INTEGER NOT NULL CHECK(enabled IN (0, 1))
                    );
                    -- Existing library_id key columns remain account keys. Never
                    -- rebuild/re-encrypt the legacy tables to introduce cards.
                    CREATE TABLE IF NOT EXISTS library_cards (
                        card_id TEXT PRIMARY KEY, library_id TEXT NOT NULL,
                        account_key TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
                        enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                        is_default INTEGER NOT NULL CHECK(is_default IN (0, 1))
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS library_cards_default
                        ON library_cards(library_id) WHERE is_default=1;
                    CREATE TABLE IF NOT EXISTS card_snapshot_archive (
                        archive_id INTEGER PRIMARY KEY, card_id TEXT NOT NULL,
                        archived_at TEXT NOT NULL, last_attempt TEXT, last_success TEXT,
                        error_code TEXT, error TEXT
                    );
                    CREATE TABLE IF NOT EXISTS card_snapshot_archive_items (
                        archive_id INTEGER NOT NULL, ordinal INTEGER NOT NULL,
                        deadline TEXT, data TEXT NOT NULL,
                        PRIMARY KEY(archive_id, ordinal)
                    );
                    CREATE TRIGGER IF NOT EXISTS archive_state_no_update
                        BEFORE UPDATE ON card_snapshot_archive
                        BEGIN SELECT RAISE(ABORT,'Snapshot archive is append-only'); END;
                    CREATE TRIGGER IF NOT EXISTS archive_state_no_delete
                        BEFORE DELETE ON card_snapshot_archive
                        BEGIN SELECT RAISE(ABORT,'Snapshot archive is append-only'); END;
                    CREATE TRIGGER IF NOT EXISTS archive_items_no_update
                        BEFORE UPDATE ON card_snapshot_archive_items
                        BEGIN SELECT RAISE(ABORT,'Snapshot archive is append-only'); END;
                    CREATE TRIGGER IF NOT EXISTS archive_items_no_delete
                        BEFORE DELETE ON card_snapshot_archive_items
                        BEGIN SELECT RAISE(ABORT,'Snapshot archive is append-only'); END;
                ''')
                columns = {row['name'] for row in con.execute('PRAGMA table_info(library_registry)')}
                for column in ('provider', 'catalog_url'):
                    if column not in columns:
                        con.execute(f'ALTER TABLE library_registry ADD COLUMN {column} TEXT')
                # Only validated legacy BC identifiers may be backfilled. No protected
                # account/snapshot/session value is rewritten by this additive migration.
                for row in con.execute('SELECT * FROM library_registry').fetchall():
                    if row['provider'] is None and row['catalog_url'] is None:
                        spec = parse_catalog_spec(f"https://{row['library_id']}.bibliocommons.com")
                        con.execute('UPDATE library_registry SET provider=?,catalog_url=? WHERE library_id=?',
                                    (spec['provider'], spec['catalog_url'], row['library_id']))
                    else:
                        validate_catalog_spec(row['library_id'], row['provider'], row['catalog_url'])
                for library_id, name in LIBRARIES.items():
                    con.execute('INSERT OR IGNORE INTO library_registry(library_id,name,enabled,provider,catalog_url) VALUES (?,?,1,?,?)', (library_id, name, 'bibliocommons', f'https://{library_id}.bibliocommons.com'))
                    con.execute('INSERT OR IGNORE INTO library_state(library_id) VALUES (?)', (library_id,))
                con.execute("""INSERT OR IGNORE INTO library_cards
                    (card_id,library_id,account_key,label,enabled,is_default)
                    SELECT library_id,library_id,library_id,'My card',1,1 FROM library_registry""")
        finally:
            os.close(init_fd)

    @classmethod
    def open_readonly(cls, directory: Path):
        """Read snapshots using Unix ownership alone; never open the Fernet key."""
        result = cls.__new__(cls)
        result.directory = Path(directory).expanduser().absolute()
        result.database = result.directory / 'hub.sqlite3'
        for path, is_directory in ((result.directory, True), (result.database, False)):
            metadata = path.lstat()
            expected_type = stat.S_ISDIR if is_directory else stat.S_ISREG
            if (not expected_type(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or stat.S_IMODE(metadata.st_mode) & 0o077
                    or (not is_directory and metadata.st_nlink != 1)):
                raise PermissionError('Read-only export requires owned private state')
        result.read_only = True
        return result

    @contextmanager
    def connection(self):
        read_only = getattr(self, 'read_only', False)
        con = sqlite3.connect(self.database.as_uri()+'?mode=ro' if read_only else self.database,
                              uri=read_only, timeout=10)
        if read_only:
            con.execute('PRAGMA query_only=ON')
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def library_definitions(self, include_disabled=True):
        with self.connection() as con:
            rows = con.execute('SELECT library_id,name,enabled,provider,catalog_url FROM library_registry'
                               + ('' if include_disabled else ' WHERE enabled=1')
                               + ' ORDER BY library_id').fetchall()
        for row in rows:
            validate_catalog_spec(row['library_id'], row['provider'], row['catalog_url'])
        return [{'library_id':row['library_id'], 'name':row['name'],
                 'catalog_url':row['catalog_url'],
                 'enabled':bool(row['enabled'])} for row in rows]

    def catalogs(self, include_disabled=False):
        with self.connection() as con:
            rows = con.execute('SELECT library_id,provider,catalog_url FROM library_registry'
                               + ('' if include_disabled else ' WHERE enabled=1')
                               + ' ORDER BY library_id').fetchall()
        output = {}
        for row in rows:
            spec = validate_catalog_spec(row['library_id'], row['provider'], row['catalog_url'])
            output[row['library_id']] = {key:spec[key] for key in ('provider', 'catalog_url')}
        return output

    def libraries(self, include_disabled=False):
        return {row['library_id']:row['name']
                for row in self.library_definitions(include_disabled=include_disabled)}

    def require_library(self, library_id, *, include_disabled=False):
        return require_library(library_id, self.libraries(include_disabled=include_disabled))

    def add_library(self, name, catalog_url):
        name = validate_library_name(name)
        spec = parse_catalog_spec(catalog_url)
        library_id = spec['library_id']
        from hub.sync import sync_lock
        with sync_lock(self):
            with self.connection() as con:
                con.execute('BEGIN IMMEDIATE')
                if con.execute('SELECT 1 FROM library_registry WHERE library_id=?', (library_id,)).fetchone():
                    raise ValueError('Library is already registered')
                if con.execute('SELECT COUNT(*) FROM library_registry').fetchone()[0] >= 100:
                    raise ValueError('Library registry limit reached')
                self._check_card_limit(con)
                con.execute('INSERT INTO library_registry(library_id,name,enabled,provider,catalog_url) VALUES (?,?,1,?,?)', (library_id, name, spec['provider'], spec['catalog_url']))
                con.execute('INSERT INTO library_state(library_id) VALUES (?)', (library_id,))
                con.execute("INSERT INTO library_cards VALUES (?,?,?,'My card',1,1)", (library_id, library_id, library_id))
        return library_id

    def update_library(self, library_id, name, enabled):
        name = validate_library_name(name)
        if type(enabled) is not bool:
            raise ValueError('Invalid library enabled setting')
        from hub.sync import sync_lock
        with sync_lock(self):
            with self.connection() as con:
                con.execute('BEGIN IMMEDIATE')
                registry = {row['library_id']:row['name'] for row in con.execute('SELECT library_id,name FROM library_registry')}
                require_library(library_id, registry)
                con.execute('UPDATE library_registry SET name=?,enabled=? WHERE library_id=?', (name, int(enabled), library_id))

    def has_admin(self):
        with self.connection() as con:
            return con.execute("SELECT 1 FROM meta WHERE key='admin_password'").fetchone() is not None

    @staticmethod
    def password_hash(password, salt):
        return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024 * 1024).hex()

    def create_first_admin(self, password):
        if not isinstance(password, str) or not 14 <= len(password) <= 1024:
            raise ValueError('Dashboard password must be 14–1024 characters')
        salt = secrets.token_bytes(16)
        encoded = json.dumps({'algorithm':'scrypt', 'n':2**17, 'r':8, 'p':1, 'salt':salt.hex(), 'digest':self.password_hash(password, salt)})
        with self.connection() as con:
            con.execute("INSERT INTO meta(key,value) VALUES ('admin_password',?)", (encoded,))
            con.execute('DELETE FROM sessions')

    def set_admin_password(self, password):
        if not isinstance(password, str) or not 14 <= len(password) <= 1024:
            raise ValueError('Dashboard password must be 14–1024 characters')
        salt = secrets.token_bytes(16)
        encoded = json.dumps({'algorithm':'scrypt', 'n':2**17, 'r':8, 'p':1, 'salt':salt.hex(), 'digest':self.password_hash(password, salt)})
        with self.connection() as con:
            con.execute('INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)', ('admin_password', encoded))
            con.execute('DELETE FROM sessions')

    def verify_admin_password(self, password):
        if not isinstance(password, str) or len(password) > 1024:
            return False
        with self.connection() as con:
            row = con.execute("SELECT value FROM meta WHERE key='admin_password'").fetchone()
        if not row:
            return False
        encoded = json.loads(row['value'])
        return hmac.compare_digest(self.password_hash(password, bytes.fromhex(encoded['salt'])), encoded['digest'])

    @staticmethod
    def _validate_credentials(credentials):
        if not isinstance(credentials, Credentials) or not all(
                isinstance(v, str) and 0 < len(v) <= 1024
                for v in (credentials.card_number, credentials.pin)):
            raise ValueError('Both credential fields must be nonempty and at most 1024 characters')

    @staticmethod
    def _validate_card_label(label):
        try:
            return validate_library_name(label)
        except ValueError:
            raise ValueError('Invalid card label') from None

    @staticmethod
    def _require_card(con, card_id, *, include_disabled=True, library_id=None):
        # Syntax is validated before lookup. Routing always comes from the map,
        # never from stripping prefixes or guessing a catalog from a card ID.
        if (not isinstance(card_id, str) or not re.fullmatch(
                r'(?:[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?|card_[0-9a-f]{32})', card_id)):
            raise UnknownCard()
        row = con.execute('''SELECT c.*,r.name AS library_name,
                    r.enabled AS library_enabled,r.provider,r.catalog_url
                FROM library_cards c JOIN library_registry r ON r.library_id=c.library_id
                WHERE c.card_id=?''', (card_id,)).fetchone()
        if (row is None or (library_id is not None and row['library_id'] != library_id)
                or (not include_disabled and (not row['enabled'] or not row['library_enabled']))):
            raise UnknownCard()
        validate_catalog_spec(row['library_id'], row['provider'], row['catalog_url'])
        return row

    @staticmethod
    def _check_card_limit(con, library_id=None):
        if con.execute('SELECT COUNT(*) FROM library_cards').fetchone()[0] >= 100:
            raise ValueError('Card registry limit reached')
        if library_id is not None and con.execute(
                'SELECT COUNT(*) FROM library_cards WHERE library_id=?', (library_id,)).fetchone()[0] >= 20:
            raise ValueError('Library card limit reached')

    def _decrypt_credentials(self, value):
        return Credentials(**json.loads(self.cipher.decrypt(value)))

    def _reject_duplicate_number(self, con, library_id, credentials, *, except_card=None):
        for row in con.execute('''SELECT c.card_id,a.credentials FROM library_cards c
                JOIN accounts a ON a.library_id=c.account_key
                WHERE c.library_id=?''', (library_id,)):
            if row['card_id'] != except_card and self._decrypt_credentials(row['credentials']).card_number == credentials.card_number:
                raise ValueError('Card number is already registered for this library')

    def add_card(self, library_id, label, credentials):
        label = self._validate_card_label(label)
        self._validate_credentials(credentials)
        from hub.sync import sync_lock
        with sync_lock(self):
            with self.connection() as con:
                con.execute('BEGIN IMMEDIATE')
                registry = {r['library_id']:r['name'] for r in con.execute('SELECT library_id,name FROM library_registry')}
                require_library(library_id, registry)
                self._check_card_limit(con, library_id)
                self._reject_duplicate_number(con, library_id, credentials)
                card_id = 'card_' + secrets.token_hex(16)
                con.execute('INSERT INTO library_cards VALUES (?,?,?,?,1,0)', (card_id, library_id, card_id, label))
                con.execute('INSERT INTO library_state(library_id) VALUES (?)', (card_id,))
                encrypted = self.cipher.encrypt(json.dumps(asdict(credentials)).encode())
                con.execute('INSERT INTO accounts VALUES (?,?)', (card_id, encrypted))
        return card_id

    def update_card(self, card_id, label, enabled):
        from hub.sync import sync_lock
        with sync_lock(self):
            with self.connection() as con:
                con.execute('BEGIN IMMEDIATE')
                self._require_card(con, card_id)
                label = self._validate_card_label(label)
                if type(enabled) is not bool:
                    raise ValueError('Invalid card enabled setting')
                con.execute('UPDATE library_cards SET label=?,enabled=? WHERE card_id=?', (label, int(enabled), card_id))

    def set_credentials(self, library_id, credentials):
        self.require_library(library_id, include_disabled=True)
        self.set_card_credentials(library_id, credentials)

    def set_card_credentials(self, card_id, credentials, merge=False):
        from hub.sync import sync_lock
        with sync_lock(self):
            with self.connection() as con:
                con.execute('BEGIN IMMEDIATE')
                card = self._require_card(con, card_id)
                key = card['account_key']
                previous = con.execute('SELECT credentials FROM accounts WHERE library_id=?', (key,)).fetchone()
                if merge:
                    if (not isinstance(credentials, Credentials) or
                            not all(isinstance(v, str) and len(v) <= 1024
                                    for v in (credentials.card_number, credentials.pin)) or
                            not (credentials.card_number or credentials.pin)):
                        raise ValueError('Invalid credential update')
                    if previous:
                        old = self._decrypt_credentials(previous['credentials'])
                        credentials = Credentials(credentials.card_number or old.card_number,
                                                  credentials.pin or old.pin)
                self._validate_credentials(credentials)
                if previous and self._decrypt_credentials(previous['credentials']) == credentials:
                    return
                self._reject_duplicate_number(con, card['library_id'], credentials, except_card=card_id)
                # Retain exact old state and raw rows before invalidating only this
                # card. The archive contains snapshots, never credential material.
                has_items = con.execute('SELECT 1 FROM items WHERE library_id=?', (key,)).fetchone()
                state = con.execute('SELECT * FROM library_state WHERE library_id=?', (key,)).fetchone()
                if previous or has_items or (state and state['last_success'] is not None):
                    archived = con.execute('''INSERT INTO card_snapshot_archive
                            (card_id,archived_at,last_attempt,last_success,error_code,error)
                        SELECT ?,?,last_attempt,last_success,error_code,error
                        FROM library_state WHERE library_id=?''', (card_id, now(), key))
                    con.execute('''INSERT INTO card_snapshot_archive_items
                        SELECT ?,ordinal,deadline,data FROM items WHERE library_id=?''', (archived.lastrowid, key))
                encrypted = self.cipher.encrypt(json.dumps(asdict(credentials)).encode())
                con.execute('INSERT OR REPLACE INTO accounts VALUES (?,?)', (key, encrypted))
                con.execute('DELETE FROM items WHERE library_id=?', (key,))
                con.execute('UPDATE library_state SET last_attempt=NULL,last_success=NULL,error_code=NULL,error=NULL WHERE library_id=?', (key,))

    def get_credentials(self, library_id):
        self.require_library(library_id, include_disabled=True)
        return self.get_card_credentials(library_id)

    def get_card_credentials(self, card_id):
        with self.connection() as con:
            card = self._require_card(con, card_id)
            row = con.execute('SELECT credentials FROM accounts WHERE library_id=?', (card['account_key'],)).fetchone()
        if not row:
            raise NotConfigured('No local account configured')
        return self._decrypt_credentials(row['credentials'])

    # Worker helpers deliberately do not reacquire sync_lock: the service already
    # holds it for the complete batch. Public credential/metadata CRUD locks once.
    def record_attempt(self, library_id):
        self.require_library(library_id)
        self.record_card_attempt(library_id)

    def record_card_attempt(self, card_id):
        with self.connection() as con:
            card = self._require_card(con, card_id, include_disabled=False)
            con.execute('UPDATE library_state SET last_attempt=?,error_code=?,error=? WHERE library_id=?', (now(), 'SyncInProgress', 'Sync has not completed; previous snapshot retained.', card['account_key']))

    def record_failure(self, library_id, code, message):
        self.require_library(library_id)
        self.record_card_failure(library_id, code, message)

    def record_card_failure(self, card_id, code, message):
        with self.connection() as con:
            card = self._require_card(con, card_id, include_disabled=False)
            con.execute('UPDATE library_state SET error_code=?,error=? WHERE library_id=?', (code, message, card['account_key']))

    def save_snapshot(self, library_id, snapshot):
        self.require_library(library_id)
        self.save_card_snapshot(library_id, snapshot)

    def save_card_snapshot(self, card_id, snapshot):
        with self.connection() as con:
            con.execute('BEGIN IMMEDIATE')
            card = self._require_card(con, card_id, include_disabled=False)
            snapshot = validate_snapshot(snapshot, library_id=card['library_id'])
            key = card['account_key']
            rows = []
            for index, item in enumerate(snapshot.items):
                data = asdict(item)
                for field in ('due_date', 'pickup_deadline'):
                    data[field] = data[field].isoformat() if data[field] else None
                data['library_id'] = card['library_id']
                data['library_name'] = card['library_name']
                rows.append((key, index, data['due_date'] or data['pickup_deadline'], json.dumps(data)))
            con.execute('DELETE FROM items WHERE library_id=?', (key,))
            con.executemany('INSERT INTO items VALUES (?,?,?,?)', rows)
            con.execute('UPDATE library_state SET last_success=?,error_code=NULL,error=NULL WHERE library_id=?', (now(), key))

    @staticmethod
    def _select_items(con, *, library_id=None, include_disabled=False):
        conditions = [] if include_disabled else ['r.enabled=1', 'c.enabled=1']
        if library_id is not None:
            conditions.append('c.library_id=?')
        return con.execute(
            'SELECT c.library_id,c.card_id,c.label AS card_label,i.data,r.name FROM items i '
            'JOIN library_cards c ON c.account_key=i.library_id '
            'JOIN library_registry r ON r.library_id=c.library_id'
            + (' WHERE ' + ' AND '.join(conditions) if conditions else '')
            + ' ORDER BY i.deadline IS NULL,i.deadline,c.library_id,c.card_id,i.ordinal',
            (library_id,) if library_id is not None else (),
        ).fetchall()

    @staticmethod
    def _item_rows(rows):
        # Overlay display metadata on copies; never rewrite raw saved JSON on a
        # rename/pause, and never change provider IDs to carry card identity.
        output = []
        for row in rows:
            value = json.loads(row['data'])
            value.update(library_id=row['library_id'], library_name=row['name'],
                         card_id=row['card_id'], card_label=row['card_label'])
            # Legacy rows predate scope metadata. Default display copies only;
            # migration/metadata edits must not rewrite historical raw JSON.
            value.setdefault('material_scope', 'physical')
            if value['material_scope'] not in ('physical', 'unclassified'):
                raise ValueError('Invalid saved material scope')
            output.append(value)
        return output

    def items(self, library_id=None, *, include_disabled=False):
        if library_id is not None:
            self.require_library(library_id, include_disabled=include_disabled)
        with self.connection() as con:
            rows = self._select_items(con, library_id=library_id, include_disabled=include_disabled)
        return self._item_rows(rows)

    @staticmethod
    def _select_cards(con, *, library_id=None, include_disabled=False, include_unconfigured=True):
        conditions = [] if include_disabled else ['r.enabled=1', 'c.enabled=1']
        if library_id is not None:
            conditions.append('c.library_id=?')
        if not include_unconfigured:
            conditions.append('a.library_id IS NOT NULL')
        return con.execute('''SELECT c.card_id,c.library_id,c.label,c.enabled,c.is_default,
                r.name AS library_name,r.enabled AS library_enabled,r.provider,r.catalog_url,
                a.library_id IS NOT NULL AS connected,
                s.last_attempt,s.last_success,s.error_code,s.error
            FROM library_cards c JOIN library_registry r ON r.library_id=c.library_id
            LEFT JOIN library_state s ON s.library_id=c.account_key
            LEFT JOIN accounts a ON a.library_id=c.account_key'''
            + (' WHERE ' + ' AND '.join(conditions) if conditions else '')
            + ' ORDER BY c.library_id,c.is_default DESC,c.card_id',
            (library_id,) if library_id is not None else (),
        ).fetchall()

    @staticmethod
    def _is_stale(value):
        success = value['last_success']
        overdue = success is not None and time.time() - datetime.fromisoformat(success).timestamp() > 7200
        return not success or value['error_code'] is not None or overdue

    @classmethod
    def _card_rows(cls, rows):
        output = []
        for row in rows:
            value = dict(row)
            validate_catalog_spec(value['library_id'], value['provider'], value['catalog_url'])
            for key in ('enabled', 'library_enabled', 'is_default', 'connected'):
                value[key] = bool(value[key])
            value['stale'] = cls._is_stale(value)
            output.append(value)
        return output

    def cards(self, library_id=None, *, include_disabled=False, include_unconfigured=True):
        with self.connection() as con:
            con.execute('BEGIN')
            if library_id is not None:
                registry = {r['library_id']:r['name'] for r in con.execute(
                    'SELECT library_id,name FROM library_registry' + ('' if include_disabled else ' WHERE enabled=1'))}
                require_library(library_id, registry)
            rows = self._select_cards(con, library_id=library_id, include_disabled=include_disabled,
                                      include_unconfigured=include_unconfigured)
        return self._card_rows(rows)

    @classmethod
    def _select_status(cls, con, *, include_disabled=False, card_rows=None):
        # Aggregate from the same read transaction as cards/items. Unconfigured
        # placeholders do not poison a configured partner's freshness.
        cards = cls._card_rows(cls._select_cards(con, include_disabled=include_disabled)) if card_rows is None else card_rows
        libraries = con.execute('SELECT * FROM library_registry'
                                + ('' if include_disabled else ' WHERE enabled=1')
                                + ' ORDER BY library_id').fetchall()
        output = []
        for row in libraries:
            value = dict(row)
            validate_catalog_spec(value['library_id'], value['provider'], value['catalog_url'])
            value['enabled'] = bool(value['enabled'])
            members = [card for card in cards if card['library_id'] == value['library_id']]
            configured = [card for card in members if card['connected']]
            selected = configured or [card for card in members if card['is_default']]
            attempts = [card['last_attempt'] for card in selected if card['last_attempt'] is not None]
            successes = [card['last_success'] for card in selected if card['last_success'] is not None]
            failure = next((card for card in selected if card['error_code'] is not None), None)
            value.update(connected=bool(configured), last_attempt=max(attempts) if attempts else None,
                         last_success=min(successes) if successes else None,
                         error_code=failure['error_code'] if failure else None,
                         error=failure['error'] if failure else None)
            # A successful sibling must remain visible while an unverified card
            # is pending. The aggregate is stale, never a verified-empty account.
            if len(selected) > 1 and not failure and any(not card['last_success'] for card in selected):
                value.update(error_code='SyncInProgress', error='Sync has not completed; previous snapshot retained.')
            value['stale'] = not selected or any(card['stale'] for card in selected)
            output.append(value)
        return output

    def read_snapshot(self, include_disabled=False):
        """One coherent SQLite read transaction across libraries, cards and items."""
        with self.connection() as con:
            con.execute('BEGIN')
            cards = self._card_rows(self._select_cards(con, include_disabled=include_disabled))
            states = self._select_status(con, include_disabled=include_disabled, card_rows=cards)
            rows = self._select_items(con, include_disabled=include_disabled)
        return {'libraries':states, 'cards':cards, 'items':self._item_rows(rows)}

    def card_management(self):
        """Private settings view; the sole metadata API permitted masked numbers.

        Full credentials and account keys are never returned. Read the encrypted
        values in the same transaction, mask in memory, and never include a PIN.
        """
        with self.connection() as con:
            con.execute('BEGIN')
            cards = self._card_rows(self._select_cards(con, include_disabled=True))
            libraries = self._select_status(con, include_disabled=True, card_rows=cards)
            numbers = {}
            for row in con.execute('''SELECT c.card_id,a.credentials FROM library_cards c
                    JOIN accounts a ON a.library_id=c.account_key'''):
                number = self._decrypt_credentials(row['credentials']).card_number
                numbers[row['card_id']] = '*' * len(number) if len(number) <= 4 else '*' * (len(number) - 4) + number[-4:]
            for card in cards:
                card['masked_number'] = numbers.get(card['card_id'])
        return {'libraries':libraries, 'cards':cards}

    def status(self, include_disabled=False):
        with self.connection() as con:
            con.execute('BEGIN')
            return self._select_status(con, include_disabled=include_disabled)

    def new_session(self, authenticated=False, seconds=900):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.connection() as con:
            con.execute('DELETE FROM sessions WHERE expires < ?', (time.time(),))
            count = con.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
            if count >= 1000:
                con.execute('DELETE FROM sessions WHERE token_hash IN (SELECT token_hash FROM sessions WHERE authenticated=0 ORDER BY expires LIMIT 100)')
            con.execute('INSERT INTO sessions VALUES (?,?,?,?)', (self.session_hash(token), csrf, int(authenticated), time.time()+seconds))
        return token, csrf

    @staticmethod
    def session_hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def session(self, token):
        if not token or len(token) > 128:
            return None
        with self.connection() as con:
            row = con.execute('SELECT * FROM sessions WHERE token_hash=? AND expires > ?', (self.session_hash(token), time.time())).fetchone()
        return dict(row) if row else None

    def delete_session(self, token):
        if token:
            with self.connection() as con:
                con.execute('DELETE FROM sessions WHERE token_hash=?', (self.session_hash(token),))

    def rate_limit(self, key, limit, seconds):
        window = int(time.time()) // seconds
        with self.connection() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute('INSERT INTO rate_limits VALUES (?,?,1) ON CONFLICT(key) DO UPDATE SET count=CASE WHEN window=excluded.window THEN count+1 ELSE 1 END,window=excluded.window', (key, window))
            count = con.execute('SELECT count FROM rate_limits WHERE key=?', (key,)).fetchone()[0]
            # Bound rows even when client addresses are attacker controlled.
            con.execute('DELETE FROM rate_limits WHERE key IN (SELECT key FROM rate_limits ORDER BY rowid DESC LIMIT -1 OFFSET 2048)')
        return count <= limit
