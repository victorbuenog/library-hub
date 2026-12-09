from pathlib import Path
import json
import threading
import time
import re

import pytest

import httpx
from fastapi.testclient import TestClient

from hub import covers
from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import Credentials, LibraryItem, Snapshot
from hub.store import Store
from hub.sync import SyncService

JPEG = (Path(__file__).parent / 'fixtures/cover.jpg').read_bytes()


def test_jpeg_validation():
    assert covers.jpeg_valid(JPEG)
    assert not covers.jpeg_valid(JPEG[:-2])
    assert not covers.jpeg_valid(b'<svg></svg>')
    assert not covers.jpeg_valid(JPEG[:4] + b'\xff\xff' + JPEG[6:])
    assert not covers.jpeg_valid(JPEG + b'x' * covers.MAX_IMAGE)


def test_lookup_success_and_ambiguity_and_redirect(monkeypatch):
    real_client = httpx.Client
    docs = [{'key': '/works/OL123W', 'title': 'Title', 'author_name': ['Author'], 'cover_i': 42}]
    requests = []
    redirect = False
    def respond(request):
        requests.append(request)
        if request.url.host == 'openlibrary.org':
            return httpx.Response(200, json={'numFound': len(docs), 'docs': docs})
        if redirect:
            return httpx.Response(302, headers={'location': 'https://evil.example/x'})
        return httpx.Response(200, content=JPEG, headers={'content-type': 'image/jpeg'})
    monkeypatch.setattr(covers, '_PinnedClient', lambda deadline: real_client(transport=httpx.MockTransport(respond)))
    assert covers.lookup('Title', 'Author') == JPEG
    assert [r.url.host for r in requests] == ['openlibrary.org', 'covers.openlibrary.org']
    assert requests[1].url.path == '/b/id/42-S.jpg'
    docs.append({'key': '/works/OL456W', 'title': 'Title', 'author_name': ['Author'], 'cover_i': 4})
    assert covers.lookup('Title', 'Author') is None
    docs.pop()
    assert covers.lookup('Title', 'Wrong') is None
    redirect = True
    assert covers.lookup('Title', 'Author') is None
    assert all(r.url.host != 'evil.example' for r in requests)


def test_bounded_and_untrusted_response():
    def respond(request):
        return httpx.Response(200, headers={'content-length': '999999999'}, content=b'{}')
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert covers.read_bounded(client, 'https://openlibrary.org/search.json', limit=100) == (None, None)
    assert not covers.eligible({'title': 'Title', 'author': 'Unknown'})
    assert not covers.eligible({'title': 'Title', 'author': None})


def test_grid_lazy_auth_and_background_cache(tmp_path, monkeypatch):
    called = threading.Event()
    def fake_lookup(title, author):
        assert (title, author) == ('Synthetic title', 'Synthetic author')
        called.set()
        return JPEG
    monkeypatch.setattr(covers, 'lookup', fake_lookup)
    store = Store(tmp_path)
    store.set_admin_password('synthetic-private-test-password')
    store.set_credentials('paloalto', Credentials('synthetic', 'synthetic'))
    snapshot = Snapshot((LibraryItem('loan', 'Synthetic title', 'Checked out', item_id='item-id', author='Synthetic author', format='BK'),))
    assert SyncService(store, lambda *_: snapshot).sync('paloalto')['paloalto']['ok']
    token, _ = store.new_session(authenticated=True)
    app = create_app(Settings(data_dir=tmp_path, worker_enabled=False, trusted_origins=('https://localhost',)), store=store)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        page = client.get('/?view=grid')
        assert page.status_code == 200 and 'loading="lazy"' in page.text
        import re
        route = re.search(r'data-cover-url="(/covers/[^\"]+)"', page.text).group(1)
        assert 'Synthetic' not in route and not called.is_set()
        client.cookies.clear()
        assert client.get(route).status_code == 401
        client.cookies.set(COOKIE, token)
        assert client.get(route).status_code == 204
        assert called.wait(2)
        end = time.monotonic() + 2
        while time.monotonic() < end:
            response = client.get(route)
            if response.status_code == 200:
                break
            time.sleep(.01)
        assert response.content == JPEG and response.headers['content-type'] == 'image/jpeg'
        assert 'no-store' in response.headers['cache-control']
        assert response.headers['x-content-type-options'] == 'nosniff'


def test_redirects_are_exact_and_bounded(monkeypatch):
    real_client = httpx.Client
    archive = 'https://archive.org/download/s_covers_0010/s_covers_0010_61.zip/0010618463-S.jpg'
    target = 'https://ia903209.us.archive.org/view_archive.php?archive=/23/items/s_covers_0010/s_covers_0010_61.zip&file=0010618463-S.jpg'
    calls = []
    def respond(request):
        calls.append(str(request.url))
        if request.url.host == 'covers.openlibrary.org': return httpx.Response(302, headers={'location': archive})
        if request.url.host == 'archive.org': return httpx.Response(302, headers={'location': target})
        return httpx.Response(200, content=JPEG, headers={'content-type': 'image/jpeg'})
    with real_client(transport=httpx.MockTransport(respond)) as client:
        assert covers.read_bounded(client, 'https://covers.openlibrary.org/b/id/10618463-S.jpg?default=false', limit=covers.MAX_IMAGE, cover=10618463)[0] == JPEG
    assert len(calls) == 3
    for bad in [archive.replace('archive.org', 'archive.org:443'), archive + '?x=1', archive + '#x', archive.replace('0010618463', '0010618464'), archive.replace('https:', 'http:'), archive.replace('archive.org', 'evil@archive.org')]:
        assert covers.archive_redirect(bad, 10618463) is None
    path = covers.archive_redirect(archive, 10618463)
    for bad in [target + '&x=1', target.replace('0010618463', '0010618464'), target.replace('ia903209.us.archive.org', 'evil.us.archive.org'), target + '#x']:
        assert covers.archive_redirect(bad, 10618463, path) is None


def test_private_http_logs_are_context_local(caplog, monkeypatch):
    import logging
    real_client = httpx.Client
    private = 'synthetic-secret-title'
    def respond(request):
        logging.getLogger('httpcore.http11').debug('request target %s', request.url)
        return httpx.Response(200, json={'numFound': 0, 'docs': []})
    monkeypatch.setattr(covers, '_PinnedClient', lambda deadline: real_client(transport=httpx.MockTransport(respond)))
    with caplog.at_level(logging.DEBUG):
        assert covers.lookup(private, 'Synthetic Author') is None
        logging.getLogger('httpcore.http11').debug('unrelated debug')
        logging.getLogger('httpx').info('unrelated info')
    assert private not in caplog.text
    assert 'unrelated debug' in caplog.text and 'unrelated info' in caplog.text


def test_page_capacity_session_scope_and_expiry(monkeypatch):
    service = covers.CoverService()
    try:
        page = service.new_page()
        handles = [service.register({'title': f'Title {i}', 'author': 'Author'}, page,
                                    'session-one', lambda: True) for i in range(1001)]
        assert all(handles[:1000]) and handles[1000] is None
        assert service.get(handles[0], 'other-session') == ('unavailable', None)
        assert handles[0] in service.handles
        with service.lock:
            service.pages[page] = time.monotonic() - 1
            service._purge()
        assert not service.handles
        assert service.get(handles[0], 'session-one') == ('unavailable', None)
    finally:
        service.stop()


def test_queued_handle_revalidated_before_lookup(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(covers, 'lookup', lambda *_: called.set())
    service = covers.CoverService()
    try:
        page = service.new_page()
        validity = [True]
        token = service.register({'title': 'Title', 'author': 'Author'}, page,
                                 'session', lambda: validity[0])
        # Holding the lock prevents the worker from validating before revocation.
        with service.lock:
            service.queue.put_nowait(token)
            service.pending.add(token)
            validity[0] = False
        end = time.monotonic() + 2
        while token in service.pending and time.monotonic() < end:
            time.sleep(.01)
        assert token not in service.pending
        assert not called.is_set()
        assert token not in service.handles
    finally:
        service.stop()


@pytest.fixture
def cover_portal(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(covers, 'lookup', lambda title, author: calls.append((title, author)) or JPEG)
    store = Store(tmp_path)
    store.set_admin_password('synthetic-private-test-password')
    store.set_credentials('paloalto', Credentials('synthetic-secret-card', 'synthetic-secret-pin'))
    item = LibraryItem('loan', 'synthetic-private-title', 'Checked out', item_id='item-id', author='synthetic-private-author', format='BK')
    store.save_snapshot('paloalto', Snapshot((item,)))
    token, csrf = store.new_session(authenticated=True)
    app = create_app(Settings(data_dir=tmp_path, worker_enabled=False, trusted_origins=('https://localhost',)), store=store)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        yield client, store, app, token, csrf, calls


def cover_route(client):
    page = client.get('/?view=grid')
    assert page.status_code == 200
    return re.search(r'data-cover-url="(/covers/[^"]+)"', page.text).group(1)


def assert_private_response(response):
    for private in ('synthetic-private-title', 'synthetic-private-author', 'synthetic-secret-card', 'synthetic-secret-pin'):
        assert private not in response.text


@pytest.mark.parametrize('revocation', ['removed', 'card-paused', 'library-disabled'])
def test_http_snapshot_revocation_even_with_cached_image(cover_portal, revocation):
    client, store, app, _, _, calls = cover_portal
    route = cover_route(client)
    service = app.state.covers
    with service.lock:
        key = service.handles[route.rsplit('/', 1)[-1]][2]
        service.cache[key] = (time.monotonic(), JPEG)
    assert client.get(route).content == JPEG
    if revocation == 'removed':
        store.save_snapshot('paloalto', Snapshot(()))
    elif revocation == 'card-paused':
        store.update_card('paloalto', 'Paused card', False)
    else:
        store.update_library('paloalto', 'Palo Alto', False)
    response = client.get(route)
    assert response.status_code == 404
    assert_private_response(response)
    assert not calls


def test_http_logout_and_new_login_reject_old_handle(cover_portal):
    client, store, _, old_token, csrf, calls = cover_portal
    route = cover_route(client)
    response = client.post('/logout', data={'csrf_token': csrf}, headers={'origin': 'https://localhost'})
    assert response.status_code == 303
    client.cookies.set(COOKIE, old_token)
    response = client.get(route)
    assert response.status_code == 401
    assert_private_response(response)
    client.cookies.clear()
    login = client.get('/login')
    login_csrf = re.search(r'name="csrf_token" value="([^"]+)"', login.text).group(1)
    response = client.post('/login', data={'csrf_token': login_csrf, 'password': 'synthetic-private-test-password'}, headers={'origin': 'https://localhost'})
    assert response.status_code == 303
    assert client.cookies.get(COOKIE) != old_token
    response = client.get(route)
    assert response.status_code == 404
    assert_private_response(response)
    assert not calls


@pytest.mark.parametrize('invalidation', ['deleted', 'expired', 'unauthenticated'])
def test_http_invalidated_session_rejects_handle(cover_portal, invalidation):
    client, store, _, token, _, calls = cover_portal
    route = cover_route(client)
    if invalidation == 'deleted':
        store.delete_session(token)
    else:
        with store.connection() as con:
            if invalidation == 'expired':
                con.execute('UPDATE sessions SET expires=? WHERE token_hash=?', (time.time() - 1, store.session_hash(token)))
            else:
                con.execute('UPDATE sessions SET authenticated=0 WHERE token_hash=?', (store.session_hash(token),))
    response = client.get(route)
    assert response.status_code == 401
    assert_private_response(response)
    assert not calls


def test_http_other_live_session_cannot_use_handle(cover_portal):
    client, store, _, _, _, calls = cover_portal
    route = cover_route(client)
    second, _ = store.new_session(authenticated=True)
    client.cookies.set(COOKIE, second)
    response = client.get(route)
    assert response.status_code == 404
    assert_private_response(response)
    assert not calls


def test_http_queued_request_revoked_before_network(cover_portal, monkeypatch):
    client, store, app, _, _, calls = cover_portal
    started, release = threading.Event(), threading.Event()
    def lookup(title, author):
        calls.append((title, author))
        started.set()
        assert release.wait(2), 'synthetic lookup must honor its deadline'
        return JPEG
    monkeypatch.setattr(covers, 'lookup', lookup)
    other = LibraryItem('loan', 'synthetic-other', 'Checked out', item_id='other-id', author='synthetic-other-author', format='BK')
    original = LibraryItem('loan', 'synthetic-private-title', 'Checked out', item_id='item-id', author='synthetic-private-author', format='BK')
    store.save_snapshot('paloalto', Snapshot((other, original)))
    page = client.get('/?view=grid')
    routes = re.findall(r'data-cover-url="(/covers/[^"]+)"', page.text)
    assert len(routes) == 2
    try:
        assert client.get(routes[0]).status_code == 204
        assert started.wait(2)
        assert client.get(routes[1]).status_code == 204
        store.save_snapshot('paloalto', Snapshot((other,)))
        release.set()
        token = routes[1].rsplit('/', 1)[-1]
        deadline = time.monotonic() + 8
        pending = True
        while time.monotonic() < deadline:
            with app.state.covers.lock:
                pending = token in app.state.covers.pending
            if not pending:
                break
            time.sleep(.02)
        assert not pending
        response = client.get(routes[1])
        assert response.status_code == 404
        assert_private_response(response)
        assert calls == [('synthetic-other', 'synthetic-other-author')]
    finally:
        release.set()


def test_http_capacity_preserves_first_and_overflow_icon(cover_portal):
    client, store, _, _, _, _ = cover_portal
    items = tuple(LibraryItem('loan', f'Synthetic title {i}', 'Checked out', item_id=f'id-{i}', author='Synthetic author', format='BK') for i in range(1001))
    store.save_snapshot('paloalto', Snapshot(items))
    page = client.get('/?view=grid')
    routes = re.findall(r'data-cover-url="(/covers/[^"]+)"', page.text)
    assert len(routes) == 1000
    assert page.text.count('class="media-icon"') == 1001
    last_card = page.text.split('<article class="item-card">')[-1].split('</article>')[0]
    assert 'Synthetic title 1000' in last_card
    assert 'class="media-icon"' in last_card and 'data-cover-url=' not in last_card
    assert client.get(routes[0]).status_code == 204
    assert 'Synthetic' not in routes[0]


def test_real_busy_worker_stops_within_deadline(monkeypatch):
    started = threading.Event()
    monkeypatch.setattr(covers, 'LOOKUP_TIMEOUT', .3)
    def bounded_lookup(*_):
        started.set()
        time.sleep(.2)
        return None
    monkeypatch.setattr(covers, 'lookup', bounded_lookup)
    service = covers.CoverService()
    page = service.new_page()
    token = service.register({'title': 'Title', 'author': 'Author'}, page, 'session', lambda: True)
    assert service.get(token, 'session')[0] == 'pending'
    assert started.wait(1)
    start = time.monotonic()
    service.stop()
    assert time.monotonic() - start < covers.LOOKUP_TIMEOUT + 2
    assert not service.thread.is_alive()


def test_grid_reloads_and_empty_grids_do_not_exhaust_capacity(cover_portal):
    client, store, app, first, _, _ = cover_portal
    service = app.state.covers
    original = LibraryItem('loan', 'synthetic-private-title', 'Checked out', item_id='item-id', author='synthetic-private-author', format='BK')
    store.save_snapshot('paloalto', Snapshot(()))
    for _ in range(20):
        assert client.get('/?view=grid').status_code == 200
    assert not service.pages
    ineligible = LibraryItem('loan', 'No author', 'Checked out', item_id='item-id', author=None, format='BK')
    store.save_snapshot('paloalto', Snapshot((ineligible,)))
    for _ in range(10):
        assert client.get('/?view=grid').status_code == 200
        assert client.get('/?view=grid&tab=holds').status_code == 200
    assert not service.pages
    store.save_snapshot('paloalto', Snapshot((original,)))
    first_routes = [cover_route(client) for _ in range(20)]
    second, _ = store.new_session(authenticated=True)
    client.cookies.set(COOKIE, second)
    second_routes = [cover_route(client) for _ in range(20)]
    assert client.get(second_routes[-1]).status_code == 204
    client.cookies.set(COOKIE, first)
    assert client.get(first_routes[0]).status_code in (200, 204)
    assert client.get(first_routes[-1]).status_code in (200, 204)
    assert client.get(second_routes[-1]).status_code == 404


def test_worker_validator_exception_does_not_kill_worker(monkeypatch, caplog):
    called = threading.Event()
    monkeypatch.setattr(covers, 'lookup', lambda *_: called.set() or JPEG)
    service = covers.CoverService()
    try:
        page = service.new_page()
        def broken():
            raise RuntimeError('synthetic-secret')
        bad = service.register({'title': 'Bad title', 'author': 'Author'}, page, 'session', broken)
        with service.lock:
            service.pending.add(bad)
            service.queue.put_nowait(bad)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with service.lock:
                pending = bad in service.pending
            if not pending:
                break
            time.sleep(.01)
        assert not pending
        assert bad not in service.handles
        assert service.thread.is_alive()
        assert 'synthetic-secret' not in caplog.text
        good = service.register({'title': 'Good title', 'author': 'Author'}, page, 'session', lambda: True)
        assert service.get(good, 'session')[0] == 'pending'
        assert called.wait(2)
    finally:
        service.stop()


def test_distinct_tabs_and_session_page_limits(monkeypatch):
    monkeypatch.setattr(covers, 'lookup', lambda *_: None)
    service = covers.CoverService()
    try:
        item = {'title': 'Title', 'author': 'Author'}
        first_page = service.new_page('one', b'first')
        first = service.register(item, first_page, 'one', lambda: True, 0)
        second_page = service.new_page('one', b'second')
        second = service.register(item, second_page, 'one', lambda: True, 0)
        other_page = service.new_page('two', b'first')
        other = service.register(item, other_page, 'two', lambda: True, 0)
        assert service.get(first, 'one')[0] == 'pending'
        assert service.get(second, 'one')[0] == 'pending'
        for n in range(20):
            page = service.new_page('one', str(n).encode())
            assert service.register(item, page, 'one', lambda: True, 0)
        assert len(service.pages) <= service.SESSION_PAGE_LIMIT + 1
        assert service.get(other, 'two')[0] == 'pending'
    finally:
        service.stop()


def test_decode_error_report_is_session_csrf_and_content_bound(cover_portal):
    import hashlib
    client, store, app, _, csrf, _ = cover_portal
    route = cover_route(client)
    service = app.state.covers
    token = route.rsplit('/', 1)[-1]
    entry = service.handles[token]
    key, plan = entry[2], entry[6]
    # A framed stream with no valid entropy data passes framing validation.
    pos = JPEG.index(b"\xff\xda")
    size = int.from_bytes(JPEG[pos+2:pos+4], 'big')
    broken = JPEG[:pos+2+size] + b"\x00\xff\xd9"
    assert covers.jpeg_valid(broken)
    service.disk.put(plan, broken)
    with service.lock:
        service.cache[key] = (time.monotonic(), broken)
    response = client.get(route)
    digest = hashlib.sha256(broken).hexdigest()
    assert response.content == broken and response.headers['x-cover-digest'] == digest
    data = {'csrf_token': csrf, 'digest': digest}
    assert client.get(route + '/decode-error').status_code == 405
    assert client.post(route + '/decode-error', data=data, headers={'origin': 'https://evil.example'}).status_code == 403
    assert client.post(route + '/decode-error', data={**data, 'csrf_token': 'wrong'}, headers={'origin': 'https://localhost'}).status_code == 403
    assert service.disk.get(plan) == broken
    # A different authenticated session cannot invalidate another session's handle.
    other, other_csrf = store.new_session(authenticated=True)
    old = client.cookies.get(COOKIE)
    client.cookies.set(COOKIE, other)
    assert client.post(route + '/decode-error', data={'csrf_token': other_csrf, 'digest': digest}, headers={'origin': 'https://localhost'}).status_code == 204
    assert service.disk.get(plan) == broken
    client.cookies.set(COOKIE, old)
    # A stale report must not delete a replacement.
    service.disk.put(plan, JPEG)
    with service.lock:
        service.cache[key] = (time.monotonic(), JPEG)
    assert client.post(route + '/decode-error', data=data, headers={'origin': 'https://localhost'}).status_code == 204
    assert service.disk.get(plan) == JPEG and service.cache[key][1] == JPEG
    service.disk.put(plan, broken)
    with service.lock:
        service.cache[key] = (time.monotonic(), broken)
    assert client.post(route + '/decode-error', data=data, headers={'origin': 'https://localhost'}).status_code == 204
    assert service.disk.get(plan) == JPEG and key not in service.cache
    service.disk.put(plan, JPEG)
    assert service.disk.get(plan) == JPEG


def test_decode_report_disabled_disk_returns_503(cover_portal):
    import hashlib
    client, _, app, _, csrf, _ = cover_portal
    route = cover_route(client)
    disk = app.state.covers.disk
    disk.close()
    assert disk.fd is None
    response = client.post(route + '/decode-error',
                           data={'csrf_token': csrf, 'digest': hashlib.sha256(JPEG).hexdigest()},
                           headers={'origin': 'https://localhost'})
    assert response.status_code == 503


def test_decode_report_contention_retry_and_restart(cover_portal, monkeypatch):
    import fcntl
    import hashlib
    import os
    client, _, app, _, csrf, _ = cover_portal
    route = cover_route(client)
    service = app.state.covers
    key, plan = service.handles[route.rsplit('/', 1)[-1]][2::4]
    broken = JPEG[:JPEG.index(b"\xff\xda") + 2 + int.from_bytes(JPEG[JPEG.index(b"\xff\xda")+2:JPEG.index(b"\xff\xda")+4], 'big')] + b"\x00\xff\xd9"
    digest = hashlib.sha256(broken).hexdigest()
    service.disk.put(plan, broken)
    lockfd = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=service.disk.fd)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        response = client.post(route + '/decode-error', data={'csrf_token': csrf, 'digest': digest}, headers={'origin': 'https://localhost'})
        assert response.status_code == 503
    finally:
        os.close(lockfd)
    assert service.disk.get(plan) == broken
    assert client.post(route + '/decode-error', data={'csrf_token': csrf, 'digest': digest}, headers={'origin': 'https://localhost'}).status_code == 204
    assert service.disk.get(plan) is None
    # Simulate an in-flight worker completing after the report.
    service.disk.put(plan, broken)
    with service.lock:
        service.cache[key] = (time.monotonic(), broken)
    # Pause the queued lookup so it cannot contend with the restart checks.
    entered, release = threading.Event(), threading.Event()
    def paused_lookup(*args):
        entered.set()
        release.wait(10)
        return JPEG
    monkeypatch.setattr(covers, 'lookup', paused_lookup)
    try:
        assert client.get(route).content != broken
        assert entered.wait(2)
        service.disk.put(plan, JPEG)
        assert service.disk.get(plan) == JPEG
        # A new process-equivalent cache instance observes the durable tombstone.
        other = covers.PrivateCoverCache(os.path.dirname(os.readlink('/proc/self/fd/' + str(service.disk.fd))))
        try:
            other.put(plan, broken)
            assert other.get(plan) == JPEG
        finally:
            other.close()
    finally:
        release.set()
