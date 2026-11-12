"""Local SQLite state. Successful per-library snapshots replace atomically."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time

from cryptography.fernet import Fernet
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
                ''')
                for library_id in LIBRARIES:
                    con.execute('INSERT OR IGNORE INTO library_state(library_id) VALUES (?)', (library_id,))
        finally:
            os.close(init_fd)

    @contextmanager
    def connection(self):
        con = sqlite3.connect(self.database, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def has_admin(self):
        with self.connection() as con:
            return con.execute("SELECT 1 FROM meta WHERE key='admin_password'").fetchone() is not None

    @staticmethod
    def password_hash(password, salt):
        return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024 * 1024).hex()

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

    def set_credentials(self, library_id, credentials):
        require_library(library_id)
        if not isinstance(credentials, Credentials) or not all(isinstance(v, str) and 0 < len(v) <= 1024 for v in (credentials.card_number, credentials.pin)):
            raise ValueError('Both credential fields must be nonempty and at most 1024 characters')
        encrypted = self.cipher.encrypt(json.dumps(asdict(credentials)).encode())
        # Changing accounts must never show a different patron's previous items.
        from hub.sync import sync_lock
        with sync_lock(self):
            with self.connection() as con:
                con.execute('INSERT OR REPLACE INTO accounts VALUES (?,?)', (library_id, encrypted))
                con.execute('DELETE FROM items WHERE library_id=?', (library_id,))
                con.execute('UPDATE library_state SET last_attempt=NULL,last_success=NULL,error_code=NULL,error=NULL WHERE library_id=?', (library_id,))

    def get_credentials(self, library_id):
        require_library(library_id)
        with self.connection() as con:
            row = con.execute('SELECT credentials FROM accounts WHERE library_id=?', (library_id,)).fetchone()
        if not row:
            raise NotConfigured('No local account configured')
        return Credentials(**json.loads(self.cipher.decrypt(row['credentials'])))

    def record_attempt(self, library_id):
        with self.connection() as con:
            con.execute('UPDATE library_state SET last_attempt=?,error_code=?,error=? WHERE library_id=?', (now(), 'SyncInProgress', 'Sync has not completed; previous snapshot retained.', library_id))

    def record_failure(self, library_id, code, message):
        with self.connection() as con:
            con.execute('UPDATE library_state SET error_code=?,error=? WHERE library_id=?', (code, message, library_id))

    def save_snapshot(self, library_id, snapshot):
        require_library(library_id)
        validate_snapshot(snapshot)
        rows = []
        for index, item in enumerate(snapshot.items):
            data = asdict(item)
            for key in ('due_date', 'pickup_deadline'):
                data[key] = data[key].isoformat() if data[key] else None
            data['library_id'] = library_id
            data['library_name'] = LIBRARIES[library_id]
            rows.append((library_id, index, data['due_date'] or data['pickup_deadline'], json.dumps(data)))
        with self.connection() as con:
            con.execute('DELETE FROM items WHERE library_id=?', (library_id,))
            con.executemany('INSERT INTO items VALUES (?,?,?,?)', rows)
            con.execute('UPDATE library_state SET last_success=?,error_code=NULL,error=NULL WHERE library_id=?', (now(), library_id))

    def items(self, library_id=None):
        if library_id:
            require_library(library_id)
        with self.connection() as con:
            rows = con.execute('SELECT data FROM items' + (' WHERE library_id=?' if library_id else '') + ' ORDER BY deadline IS NULL, deadline, library_id, ordinal', (library_id,) if library_id else ()).fetchall()
        return [json.loads(row['data']) for row in rows]

    def status(self):
        with self.connection() as con:
            rows = con.execute('SELECT s.*,a.library_id IS NOT NULL AS connected FROM library_state s LEFT JOIN accounts a USING(library_id) ORDER BY s.library_id').fetchall()
        output = []
        for row in rows:
            value = dict(row)
            value['name'] = LIBRARIES[value['library_id']]
            value['connected'] = bool(value['connected'])
            success = value['last_success']
            overdue = success is not None and time.time() - datetime.fromisoformat(success).timestamp() > 7200
            value['stale'] = not success or value['error_code'] is not None or overdue
            output.append(value)
        return output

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
