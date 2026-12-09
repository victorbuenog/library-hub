from datetime import datetime, timezone
from html import unescape
import re
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.store import Store


class DemoClock(datetime):
    @classmethod
    def now(cls, tz=None):
        # Already February in UTC, still January in Los Angeles.
        moment = datetime(2026, 2, 1, 4, tzinfo=timezone.utc)
        return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)


def listings_fixture():
    return {
        'paloalto': {
            'status': 'ok',
            'checked_at': '2026-01-31T17:00:00-08:00',
            'source_url': 'https://public.example/paloalto',
            'note': 'Official calendar does not cover independent sales.',
            'events': [{
                'title': 'Library sale <em>& video</em>',
                'source_url': 'https://public.example/event?room=2&open=1',
                'location': 'Example Hall, 123 Test St',
                'video': True,
                'inventory': ['DVDs', 'Blu-rays', 'Books'],
                'preview': 'Members enter early; memberships $10 at the door.',
                'prices': 'DVDs $1\nBlu-rays $2',
                'notes': 'Bring a bag.',
                'sessions': [
                    {'date': '2026-01-30', 'start': '17:00', 'end': '19:00', 'preview': True,
                     'label': 'Members only'},
                    {'date': '2026-01-31', 'start': '09:00', 'end': '14:00', 'label': 'Public sale'},
                    {'date': '2026-02-01'},
                    {'date': '2026-02-02', 'start': '09:00'},
                ],
            }],
        },
        'mountainview': {
            'status': 'manual',
            'source_url': 'https://public.example/mountainview',
            'events': [{
                'title': 'Sale with unconfirmed inventory',
                'source_url': 'javascript:alert(1)',
                'sessions': [{'date': '2026-02-14', 'start': '10:00', 'end': '14:00'}],
            }],
        },
        'sccl': {
            'status': 'ok',
            'checked_at': '2026-01-23T19:59:00-08:00',
            'source_url': 'https://public.example/sccl',
            'events': [],
        },
        'sjpl': {
            'status': 'ok',
            'checked_at': '2026-01-31T19:00:00-08:00',
            'source_url': 'https://public.example/sjpl',
            'events': [],
        },
        'sunnyvale': {
            'status': 'unavailable',
            'source_url': 'https://public.example/sunnyvale',
            'note': 'The last source check failed.',
        },
        'hidden': {
            'status': 'ok',
            'events': [{'title': 'Do not show this sale', 'sessions': [{'date': '2026-02-14'}]}],
        },
    }


def test_anonymous_sales_redirect_without_reading_listings(monkeypatch, tmp_path):
    def deny_read(_directory):
        raise AssertionError('Anonymous request read sale listings')

    monkeypatch.setattr('hub.app.read_listings', deny_read)
    store = Store(tmp_path / 'private')
    settings = Settings(data_dir=store.directory, worker_enabled=False)
    with TestClient(create_app(settings, store=store), base_url='https://localhost', follow_redirects=False) as client:
        setup = client.get('/sales')
        assert (setup.status_code, setup.headers['location']) == (303, '/setup')
        assert setup.headers['cache-control'] == 'no-store'
        store.set_admin_password('synthetic-sales-test-password')
        login = client.get('/sales')
        assert (login.status_code, login.headers['location']) == (303, '/login')
        assert login.headers['cache-control'] == 'no-store'


def test_sales_render_public_event_details_and_conservative_source_status(monkeypatch, tmp_path):
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-sales-test-password')
    store.update_library('paloalto', 'Synthetic private library alias', True)
    store.add_library('Synthetic Mountain View', 'https://librarycatalog.mountainview.gov')
    store.add_library('Synthetic Santa Clara County', 'https://sccl.bibliocommons.com')
    hidden = store.add_library('Synthetic hidden library', 'https://hidden.bibliocommons.com')
    assert hidden == 'hidden'
    store.update_library(hidden, 'Synthetic hidden library', False)
    store.add_library('Synthetic unmapped library', 'https://unmapped.bibliocommons.com')
    token, _ = store.new_session(authenticated=True)
    calls = []

    def read(directory):
        calls.append(directory)
        return listings_fixture()

    monkeypatch.setattr('hub.app.datetime', DemoClock)
    monkeypatch.setattr('hub.app.read_listings', read)
    settings = Settings(data_dir=store.directory, worker_enabled=False)
    with TestClient(create_app(settings, store=store), base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        response = client.get('/sales')
        collection = client.get('/?library=paloalto&tab=holds&media=video&view=grid')
    assert calls == [store.directory]
    assert response.status_code == collection.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert "script-src 'none'" in response.headers['content-security-policy']
    html = response.text
    assert '<a href="/sales" aria-current="page">Sales</a>' in html
    assert re.search(r'Calendar</a> · <a href="/sales">Sales</a>', collection.text)
    assert 'href="/calendar?library=paloalto&amp;media=video"' in collection.text
    assert 'Jan 31 – Mar 31, 2026' in html
    assert 'Library sale &lt;em&gt;&amp; video&lt;/em&gt;' in html
    assert 'Library sale <em>' not in html
    for text in (
        'Synthetic private library alias', 'Example Hall, 123 Test St', 'Video confirmed', 'Video unconfirmed',
        'Sale with unconfirmed inventory', 'Location not published', '<li>DVDs</li>', '<li>Blu-rays</li>',
    ):
        assert text in html
    assert 'class="sales-video sales-video-confirmed"' in html
    for text in ('Members enter early; memberships $10 at the door.', 'DVDs $1\nBlu-rays $2', 'Bring a bag.',
                 'Fri, Jan 30, 2026', 'Past session', 'Sat, Jan 31, 2026', '9:00 AM – 2:00 PM',
                 'Hours unconfirmed', 'Starts at 9:00 AM; end time unconfirmed', 'Not published',
                 'Nothing is added until you save it in Google Calendar.', 'Add to Google Calendar (date only)',
                 'Source checked', 'No dated sales in this window in the checked source.', 'Source unavailable',
                 'The last source check failed.', 'Stale source — verify dates', 'Manual verification',
                 'Synthetic unmapped library', 'No supported sale source', 'Check date unavailable.',
                 'Official calendar does not cover independent sales.', 'Listings may be incomplete.'):
        assert text in html
    assert '<time datetime="2026-01-31T17:00:00-08:00">2026-01-31</time>' in html
    assert 'https://public.example/event?room=2&amp;open=1' in html
    assert 'javascript:alert' not in html
    assert 'Do not show this sale' not in html
    assert 'Synthetic hidden library' not in html
    assert '0 listed' not in html

    links = re.findall(r'<a class="sales-action" href="([^"]+)" target="_blank" rel="noopener noreferrer">', html)
    calendar_links = [urlsplit(unescape(link)) for link in links if 'calendar.google.com' in link]
    assert 'Jan 30 – Feb 2, 2026 · 4 days' in html
    assert len(calendar_links) == 4  # two sessions, one whole-sale link, one other sale
    timed, date_only, whole_sale, _unconfirmed = [parse_qs(link.query) for link in calendar_links]
    assert timed == {
        'action': ['TEMPLATE'], 'text': ['Library sale <em>& video</em> — Public sale'],
        'dates': ['20260131T170000Z/20260131T220000Z'], 'stz': ['America/Los_Angeles'],
        'etz': ['America/Los_Angeles'], 'location': ['Example Hall, 123 Test St'],
    }
    assert date_only['dates'] == ['20260201/20260202']
    assert whole_sale['dates'] == ['20260131/20260203']
    assert 'stz' not in date_only
    assert any('https://public.example/event?' in link for link in links)
    assert all(token not in link and 'private+library' not in link for link in links)


def test_missing_sales_cache_does_not_contact_sources_or_imply_no_sales(monkeypatch, tmp_path):
    def no_network(*_args, **_kwargs):
        raise AssertionError('Rendering sales must not call network sources')

    monkeypatch.setattr('hub.sale_sources.httpx.Client.stream', no_network)
    monkeypatch.setattr('hub.app.datetime', DemoClock)
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-sales-test-password')
    token, _ = store.new_session(authenticated=True)
    settings = Settings(data_dir=store.directory, worker_enabled=False)
    with TestClient(create_app(settings, store=store), base_url='https://localhost') as client:
        client.cookies.set(COOKIE, token)
        response = client.get('/sales')
    assert response.status_code == 200
    assert 'No dated sales are listed for this window in the available sources.' in response.text
    assert 'some dates may be unpublished or not covered.' in response.text
    assert 'Source unavailable' in response.text
    assert '0 listed' not in response.text
