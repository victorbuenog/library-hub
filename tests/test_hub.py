from datetime import date, datetime, timezone
import json
import os
import re
import stat
import threading

import pytest
from fastapi.testclient import TestClient

from hub.config import Settings
from hub.providers import (Credentials, LibraryItem, Snapshot, ConnectorUnavailable,
                           NotConfigured, UnknownLibrary, fetch_snapshot, local_date)
from hub.store import Store
from hub.sync import SyncService, SyncBusy
from hub.app import create_app


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / 'private')


def configured(store):
    store.set_credentials('paloalto', Credentials('123secret', 'pinsecret'))


def good_items():
    return Snapshot((
        LibraryItem('loan', '<script>alert(1)</script>', 'Checked out', due_date=date(2026, 12, 2)),
        LibraryItem('loan', 'Earlier', 'Checked out', due_date=date(2026, 11, 20)),
        LibraryItem('hold', 'Ready', 'Ready for pickup', pickup_deadline=date(2026, 11, 15)),
        LibraryItem('hold', 'Waiting', 'In queue'),
    ))


def test_unconfigured_and_unknown_are_explicit(store, monkeypatch):
    from hub import bibliocommons
    def unavailable(*_):
        raise bibliocommons.ConnectorError('network_error')
    monkeypatch.setattr(bibliocommons, 'fetch', unavailable)
    service = SyncService(store)
    report = service.sync('paloalto')
    assert report['paloalto']['error_code'] == 'NotConfigured'
    assert store.status()[0]['last_success'] is None
    configured(store)
    assert service.sync('paloalto')['paloalto']['error_code'] == 'ConnectorUnavailable'
    with pytest.raises(UnknownLibrary):
        service.sync('madeup')
    with pytest.raises(ConnectorUnavailable):
        fetch_snapshot('paloalto', Credentials('x', 'y'))
    with pytest.raises(UnknownLibrary):
        fetch_snapshot('madeup', Credentials('x', 'y'))
    assert store.items() == []


def test_failed_partial_and_invalid_sync_retain_success(store):
    configured(store)
    service = SyncService(store, lambda library, credentials: good_items())
    assert service.sync('paloalto')['paloalto']['ok']
    before = store.items()
    success = store.status()[0]['last_success']
    def fail(library, credentials):
        raise RuntimeError('pinsecret must NEVER appear')
    service.connector = fail
    assert not service.sync('paloalto')['paloalto']['ok']
    assert store.items() == before
    state = store.status()[0]
    assert state['stale'] and state['last_success'] == success
    assert 'pinsecret' not in json.dumps(state)
    service.connector = lambda *_: Snapshot((), complete=False)
    assert service.sync('paloalto')['paloalto']['error_code'] == 'IncompleteSnapshot'
    assert store.items() == before
    service.connector = lambda *_: Snapshot((LibraryItem('ebook', 'Bad', 'x'),))
    assert service.sync('paloalto')['paloalto']['error_code'] == 'InvalidSnapshot'
    assert store.items() == before
    service.connector = lambda *_: Snapshot(())
    assert service.sync('paloalto')['paloalto']['ok']
    assert store.items() == []
    assert not store.status()[0]['stale']


def test_credentials_encrypted_and_permissions(store):
    configured(store)
    assert store.get_credentials('paloalto') == Credentials('123secret', 'pinsecret')
    assert 'pinsecret' not in repr(store.get_credentials('paloalto'))
    store.set_admin_password('long dashboard password')
    assert store.verify_admin_password('long dashboard password')
    assert not store.verify_admin_password('wrong')
    raw = b''.join(p.read_bytes() for p in store.directory.iterdir() if p.is_file())
    assert b'123secret' not in raw and b'pinsecret' not in raw
    assert b'long dashboard password' not in raw
    assert stat.S_IMODE(store.directory.stat().st_mode) == 0o700
    for path in store.directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    other = Store(store.directory)
    assert other.get_credentials('paloalto').pin == 'pinsecret'


def test_sync_lock_between_service_instances(store):
    configured(store)
    started, finish = threading.Event(), threading.Event()
    def slow(*_):
        started.set()
        assert finish.wait(3)
        return Snapshot(())
    service = SyncService(store, slow)
    thread = threading.Thread(target=service.sync, args=('paloalto',))
    thread.start()
    assert started.wait(2)
    try:
        with pytest.raises(SyncBusy):
            SyncService(store).sync('paloalto')
    finally:
        finish.set()
        thread.join(3)
    assert not thread.is_alive()


def test_library_filter_sort_and_la_calendar_dates(store):
    configured(store)
    store.set_credentials('sjpl', Credentials('a', 'b'))
    SyncService(store, lambda *_: good_items()).sync('paloalto')
    SyncService(store, lambda *_: Snapshot((LibraryItem('loan', 'SJ title', 'out', due_date=date(2026, 11, 10)),))).sync('sjpl')
    items = store.items('paloalto')
    assert [i['title'] for i in items] == ['Ready', 'Earlier', '<script>alert(1)</script>', 'Waiting']
    assert store.items()[0]['library_id'] == 'sjpl'
    with pytest.raises(UnknownLibrary):
        store.items('bad')
    assert local_date('2026-11-12') == date(2026, 11, 12)
    assert local_date(datetime(2026, 11, 12, 1, tzinfo=timezone.utc)) == date(2026, 11, 11)
    with pytest.raises(ValueError):
        local_date(datetime(2026, 11, 12, 1))


@pytest.fixture
def client(store, monkeypatch):
    from hub import bibliocommons
    def unavailable(*_):
        raise bibliocommons.ConnectorError('network_error')
    monkeypatch.setattr(bibliocommons, 'fetch', unavailable)
    settings = Settings(data_dir=store.directory, worker_enabled=False, trusted_origins=('https://localhost',))
    app = create_app(settings, store=store)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        yield client


def token(response):
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)


def login(client, store):
    store.set_admin_password('long dashboard password')
    page = client.get('/login')
    return client.post('/login', data={'password': 'long dashboard password', 'csrf_token': token(page)}, headers={'origin': 'https://localhost'})


def test_setup_private_before_admin(client):
    assert client.get('/api/items').status_code == 401
    assert client.get('/').status_code == 303
    page = client.get('/setup')
    assert page.status_code == 200 and 'name="password"' in page.text
    assert '123secret' not in page.text
    assert client.post('/refresh').status_code in (401, 403)
    assert client.get('/docs').status_code == 404


def test_login_csrf_secure_cookie_auth_xss_filter_and_logout(client, store):
    configured(store)
    SyncService(store, lambda *_: good_items()).sync('paloalto')
    assert login(client, store).status_code == 303
    cookie = client.cookies.get('library_hub_session')
    assert cookie
    page = client.get('/')
    assert page.status_code == 200
    assert '<script>alert(1)</script>' not in page.text
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in page.text
    assert len(client.get('/api/items?library=paloalto').json()['items']) == 4
    assert client.get('/api/items?library=sjpl').json()['items'] == []
    assert client.get('/api/items?library=evil').status_code == 400
    assert client.get('/api/status').status_code == 200
    csrf = token(page)
    assert client.post('/refresh', data={'csrf_token': csrf}, headers={'origin':'https://evil.example'}).status_code == 403
    assert client.post('/refresh', data={'csrf_token':'wrong'}, headers={'origin':'https://localhost'}).status_code == 403
    assert client.post('/refresh', data={'csrf_token':csrf}).status_code == 403
    assert client.post('/refresh', data={'csrf_token':csrf}, headers={'origin':'https://localhost'}).status_code == 303
    response = client.post('/logout', data={'csrf_token':csrf}, headers={'origin':'https://localhost'})
    assert response.status_code == 303
    client.cookies.set('library_hub_session', cookie)
    assert client.get('/api/items').status_code == 401


def test_login_protection_headers_and_body_bounds(client, store):
    store.set_admin_password('long dashboard password')
    page = client.get('/login')
    cookie = page.headers['set-cookie'].lower()
    assert 'secure' in cookie and 'httponly' in cookie and 'samesite=strict' in cookie
    assert page.headers['cache-control'] == 'no-store'
    assert "default-src 'self'" in page.headers['content-security-policy']
    assert client.post('/login', data={'password':'long dashboard password'}, headers={'origin':'https://localhost'}).status_code == 403
    assert client.post('/login', data={'csrf_token':token(page),'password':'wrong'}, headers={'origin':'https://localhost'}).status_code == 401
    assert client.get('/', headers={'host':'evil.example'}).status_code == 400
    assert client.post('/login', content=b'x'*9000).status_code == 413
    for _ in range(12):
        response = client.post('/login', data={'csrf_token':token(page),'password':'wrong'}, headers={'origin':'https://localhost'})
    assert response.status_code == 429


def test_reconnect_invalidates_old_snapshot(store):
    configured(store)
    SyncService(store, lambda *_: good_items()).sync('paloalto')
    store.set_credentials('paloalto', Credentials('different card', 'different pin'))
    assert store.items('paloalto') == []
    assert store.status()[0]['last_success'] is None
    assert store.status()[0]['connected']


def test_setup_rate_limit_precedes_password_hashing_and_preserves_one_time_setup(client, store, monkeypatch):
    page = client.get('/setup')
    csrf = token(page)
    calls = []
    monkeypatch.setattr(store, 'create_first_admin', lambda password: calls.append(password))
    for _ in range(8):
        response = client.post('/setup', data={'csrf_token':csrf,'password':'candidate-password-123','confirm_password':'different-password-123'}, headers={'origin':'https://localhost'})
        assert response.status_code == 400
    limited = client.post('/setup', data={'csrf_token':csrf,'password':'candidate-password-123','confirm_password':'different-password-123'}, headers={'origin':'https://localhost'})
    assert limited.status_code == 429
    assert calls == []


def test_form_referrer_policy_preserves_origin_and_csrf_guards(client, store):
    setup = client.get('/setup')
    # no-referrer makes a native browser form POST send Origin: null.
    assert setup.headers['referrer-policy'] == 'same-origin'
    csrf = token(setup)
    fields = {'csrf_token':csrf, 'password':'test-password-long-enough',
              'confirm_password':'test-password-long-enough'}
    for origin in ('null', 'https://evil.example'):
        assert client.post('/setup', data=fields, headers={'origin':origin}).status_code == 403
    assert client.post('/setup', data=fields).status_code == 403
    assert client.post('/setup', data={**fields, 'csrf_token':'wrong'},
                       headers={'origin':'https://localhost'}).status_code == 403
    assert not store.has_admin()


def test_portal_first_admin_and_account_configuration(client, store):
    setup = client.get('/setup')
    assert 'name="password"' in setup.text
    assert client.cookies.get('library_hub_session')
    csrf = token(setup)
    assert client.post('/setup', data={'csrf_token':csrf,'password':'too short','confirm_password':'too short'}, headers={'origin':'https://localhost'}).status_code == 400
    secret='portal-only-test-card'; pin='portal-only-test-pin'; password='portal-only-long-password'
    response=client.post('/setup', data={'csrf_token':csrf,'password':password,'confirm_password':password}, headers={'origin':'https://localhost'})
    assert response.status_code == 303 and response.headers['location']=='/'
    assert client.get('/setup').headers['location']=='/login'
    page=client.get('/settings')
    assert page.status_code==200 and secret not in page.text and pin not in page.text
    csrf=token(page)
    response=client.post('/settings/paloalto', data={'csrf_token':csrf,'card_number':secret,'pin':pin}, headers={'origin':'https://localhost'})
    assert response.status_code==303
    assert store.get_credentials('paloalto')==Credentials(secret,pin)
    assert secret not in client.get('/settings').text and pin not in client.get('/settings').text
    assert client.post('/settings/invalid', data={'csrf_token':csrf,'card_number':'x','pin':'y'}, headers={'origin':'https://localhost'}).status_code==400


def test_portal_wording_and_credentials_do_not_claim_authentication(client, store):
    setup = client.get('/setup')
    assert 'terminal' not in setup.text.lower()
    password = 'portal-only-status-password'
    csrf = token(setup)
    client.post('/setup', data={'csrf_token':csrf,'password':password,'confirm_password':password}, headers={'origin':'https://localhost'})
    settings = client.get('/settings')
    csrf = token(settings)
    card, pin = 'synthetic-card-secret', 'synthetic-pin-secret'
    client.post('/settings/paloalto', data={'csrf_token':csrf,'card_number':card,'pin':pin}, headers={'origin':'https://localhost'})
    settings = client.get('/settings').text
    dashboard = client.get('/').text
    assert 'credentials saved' in settings.lower() or 'account details saved' in settings.lower()
    assert 'authentication not verified' in settings.lower()
    assert 'credentials saved' in dashboard.lower()
    assert 'authentication not verified' in dashboard.lower()
    for response in (settings, dashboard):
        assert card not in response and pin not in response and password not in response
        assert './hubctl' not in response
