"""Additional regressions for security boundaries and local operations."""
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from fastapi.testclient import TestClient
import pytest

from hub.app import create_app, COOKIE
from hub.cli import main
from hub.config import Settings, DEFAULT_HOSTS, DEFAULT_ORIGINS
from hub.providers import Credentials, LibraryItem, Snapshot, local_date, InvalidSnapshot, validate_snapshot
from hub.store import Store
from hub.sync import SyncService, SyncWorker
from test_hub import token, login


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / 'state')


def test_cli_only_hidden_terminal_setup(monkeypatch, capsys, tmp_path):
    from hub import bibliocommons
    def unavailable(*_):
        raise bibliocommons.ConnectorError('network_error')
    monkeypatch.setattr(bibliocommons, 'fetch', unavailable)
    monkeypatch.setenv('LIBRARY_HUB_DATA_DIR', str(tmp_path / 'state'))
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    assert main(['admin']) == 2
    assert main(['connect', 'sjpl']) == 2
    assert 'interactive terminal' in capsys.readouterr().err
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    replies = iter(['unique test password 123', 'unique test password 123', 'fake-card-XYZ', 'fake-pin-XYZ'])
    monkeypatch.setattr('hub.cli.getpass.getpass', lambda _: next(replies))
    assert main(['admin']) == 0
    assert main(['connect', 'sjpl']) == 0
    assert main(['sync', 'sjpl']) == 1
    assert main(['status']) == 0
    output = capsys.readouterr()
    assert 'ConnectorUnavailable' in output.out
    for secret in ('unique test password 123', 'fake-card-XYZ', 'fake-pin-XYZ'):
        assert secret not in output.out + output.err
    store = Store(tmp_path / 'state')
    assert store.verify_admin_password('unique test password 123')
    assert store.get_credentials('sjpl') == Credentials('fake-card-XYZ', 'fake-pin-XYZ')


def test_wrong_cli_arguments_do_not_echo_credentials(capsys):
    with pytest.raises(SystemExit):
        main(['connect', 'sjpl', '--pin', 'do-not-echo-me'])
    assert 'do-not-echo-me' not in capsys.readouterr().err


def test_csrf_unicode_rejected_not_server_error(store):
    store.set_admin_password('long dashboard password')
    with TestClient(create_app(Settings(data_dir=store.directory, worker_enabled=False, trusted_origins=('https://localhost',)), store=store), base_url='https://localhost') as client:
        page = client.get('/login')
        assert page.status_code == 200
        response = client.post('/login', data={'password':'wrong', 'csrf_token':'非ASCII'}, headers={'origin':'https://localhost'})
        assert response.status_code == 403


def test_password_reset_revokes_sessions_and_login_rotates(store):
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False, trusted_origins=('https://localhost',)), store=store)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        store.set_admin_password('long dashboard password')
        page = client.get('/login')
        preauth = client.cookies.get(COOKIE)
        response = client.post('/login', data={'password':'long dashboard password', 'csrf_token':token(page)}, headers={'origin':'https://localhost'})
        assert response.status_code == 303
        authenticated = client.cookies.get(COOKIE)
        assert preauth != authenticated
        assert store.session(preauth) is None
        assert client.get('/api/items').status_code == 200
        store.set_admin_password('new dashboard password')
        assert client.get('/api/status').status_code == 401
        assert client.get('/refresh').status_code == 405
        assert client.get('/logout').status_code == 405
        assert client.post('/api/credentials', json={'pin':'test'}).status_code == 404


def test_worker_runs_and_stops_without_overlapping(store):
    store.set_credentials('paloalto', Credentials('test', 'test'))
    first_entered = threading.Event()
    release_first = threading.Event()
    two_entered = threading.Event()
    lock = threading.Lock()
    count = active = max_active = 0
    def provider(*_):
        nonlocal count, active, max_active
        with lock:
            count += 1
            active += 1
            max_active = max(max_active, active)
            call = count
            if call == 1:
                first_entered.set()
            if call >= 2:
                two_entered.set()
        try:
            if call == 1:
                release_first.wait(10)
            return Snapshot(())
        finally:
            with lock:
                active -= 1
    worker = SyncWorker(SyncService(store, provider), interval=0.05)
    worker.start()
    try:
        assert first_entered.wait(10), 'first sync did not start'
        assert not two_entered.wait(0.2), 'a second sync overlapped the first'
        release_first.set()
        assert two_entered.wait(10), 'second sync did not start'
    finally:
        release_first.set()
        worker.stop()
    assert not worker.thread.is_alive()
    assert count >= 2 and max_active == 1 and active == 0
    assert store.status()[0]['last_success']


def test_snapshot_transaction_rollback_on_insert_failure(store):
    store.set_credentials('paloalto', Credentials('test', 'test'))
    service = SyncService(store, lambda *_: Snapshot((LibraryItem('loan', 'Existing', 'out', due_date=date(2026, 12, 1)),)))
    assert service.sync('paloalto')['paloalto']['ok']
    before = store.items()
    with store.connection() as con:
        con.execute("CREATE TRIGGER fail_new BEFORE INSERT ON items WHEN new.data LIKE '%New%' BEGIN SELECT RAISE(ABORT, 'test interruption'); END")
    service.connector = lambda *_: Snapshot((LibraryItem('loan', 'New', 'out'),))
    assert not service.sync('paloalto')['paloalto']['ok']
    assert store.items() == before
    assert store.status()[0]['stale']


def test_partial_failure_keeps_other_library_success(store):
    for library in ('paloalto', 'sjpl'):
        store.set_credentials(library, Credentials('test', 'test'))
    def mixed(library, credentials):
        if library == 'sjpl':
            return Snapshot((), complete=False)
        return Snapshot((LibraryItem('hold', 'Real shape, fixture only', 'waiting'),))
    report = SyncService(store, mixed).sync()
    assert report['paloalto']['ok']
    assert report['sjpl']['error_code'] == 'IncompleteSnapshot'
    assert report['sunnyvale']['error_code'] == 'NotConfigured'
    assert len(store.items('paloalto')) == 1
    assert store.status()[1]['last_success'] is None


def test_date_dst_and_invalid_item_dates():
    assert local_date(datetime(2026, 7, 1, 6, 59, tzinfo=timezone.utc)) == date(2026, 6, 30)
    assert local_date(datetime(2026, 7, 1, 7, tzinfo=timezone.utc)) == date(2026, 7, 1)
    assert local_date(datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc)) == date(2026, 11, 1)
    assert local_date(date(2026, 11, 1)) == date(2026, 11, 1)
    with pytest.raises(InvalidSnapshot):
        validate_snapshot(Snapshot((LibraryItem('loan', 'X', 'out', due_date=datetime.now(timezone.utc)),)))
    with pytest.raises(InvalidSnapshot):
        validate_snapshot(Snapshot((LibraryItem('hold', 'X', 'waiting', due_date=date(2026, 1, 1)),)))


def test_oversized_chunked_body_rejected(store):
    with TestClient(create_app(Settings(worker_enabled=False, trusted_origins=('https://localhost',)), store=store), base_url='https://localhost') as client:
        response = client.post('/login', content=iter([b'x'*5000, b'x'*5000]), headers={'transfer-encoding':'chunked'})
        assert response.status_code == 413


def test_deployment_defaults_are_explicit():
    assert {'127.0.0.1','localhost','192.168.5.29','omv-minecraft-node.tail08de93.ts.net'} <= set(DEFAULT_HOSTS)
    assert {'https://192.168.5.29:9443', 'https://omv-minecraft-node.tail08de93.ts.net:9443'} == set(DEFAULT_ORIGINS)
    with pytest.raises(ValueError):
        Settings(allowed_hosts=('*',))
    with pytest.raises(ValueError):
        Settings(trusted_origins=('http://localhost',))


def test_missing_key_and_symlink_fail_closed(store, tmp_path):
    store.set_credentials('sjpl', Credentials('test', 'test'))
    key = store.directory / 'fernet.key'
    key.unlink()
    with pytest.raises(RuntimeError):
        Store(store.directory)
    target = tmp_path / 'other'
    target.mkdir()
    link = tmp_path / 'linked'
    link.symlink_to(target)
    with pytest.raises(PermissionError):
        Store(link)


def test_import_does_not_write_state(tmp_path):
    state = tmp_path / 'should-not-exist'
    env = {**os.environ, 'LIBRARY_HUB_DATA_DIR':str(state)}
    result = subprocess.run([sys.executable, '-c', 'from hub.app import app; assert app is not None'], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not state.exists()


def test_interrupted_sync_marks_previous_snapshot_stale(store):
    store.set_credentials('paloalto', Credentials('test', 'test'))
    SyncService(store, lambda *_: Snapshot((LibraryItem('loan', 'Old', 'out'),))).sync('paloalto')
    before = store.items()
    store.record_attempt('paloalto')
    status = store.status()[0]
    assert status['stale']
    assert status['error_code'] == 'SyncInProgress'
    assert store.items() == before


def test_lock_is_cross_process(store):
    from hub.sync import sync_lock
    code = '''
import sys
from pathlib import Path
from hub.store import Store
from hub.sync import SyncService, SyncBusy
try:
    SyncService(Store(Path(sys.argv[1]))).sync('paloalto')
except SyncBusy:
    print('busy')
    raise SystemExit(5)
raise SystemExit(1)
'''
    with sync_lock(store):
        result = subprocess.run([sys.executable, '-c', code, str(store.directory)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 5 and result.stdout.strip() == 'busy'
