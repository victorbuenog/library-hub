"""Private UI acceptance using synthetic snapshots and temporary state only."""
from datetime import date, datetime, timezone
from html.parser import HTMLParser
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import Credentials, LibraryItem, Snapshot, LA
from hub.store import Store
from hub.sync import SyncService


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


@pytest.fixture
def portal(tmp_path):
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-private-test-password')
    token, csrf = store.new_session(authenticated=True)
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False,
                              trusted_origins=('https://localhost',)),
                     store=store, connector=lambda *_: Snapshot(()))
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        yield client, store, csrf


def seed(store):
    data = {'paloalto': Snapshot((
        LibraryItem('loan', 'Repeated <title>', 'Checked out', author='Author <one>',
                    format='UNRECOGNIZED', due_date=date(2028, 2, 29), item_id='copy1'),
        LibraryItem('loan', 'Repeated <title>', 'Renewed', author='Author <one>',
                    format='UNRECOGNIZED', due_date=date(2028, 2, 29), item_id='copy2'),
        LibraryItem('hold', 'Pickup movie', 'Ready for pickup', format='DVD',
                    pickup_deadline=date(2028, 2, 2), pickup_location='Desk <west>', queue_position=0),
        LibraryItem('hold', 'Undated music', 'In queue', format='MUSIC_CD', queue_position=4),
        LibraryItem('loan', 'Outside month', 'Checked out', due_date=date(2028, 3, 1)),
    )), 'sjpl': Snapshot((LibraryItem('loan', 'SJ book', 'Checked out', format='BK',
                                     due_date=date(2028, 2, 1)),))}
    for key in data:
        store.set_credentials(key, Credentials('synthetic-card-' + key, 'synthetic-pin'))
        assert SyncService(store, lambda library, _: data[library]).sync(key)[key]['ok']


def links(response):
    return [attrs for tag, attrs in Markup(response.text).tags if tag == 'a']


def test_loans_default_holds_separate_and_filtered_badges(portal):
    client, store, _ = portal
    seed(store)
    loans = client.get('/?library=paloalto')
    holds = client.get('/?library=paloalto&tab=holds')
    assert loans.context['tab'] == 'loans'
    assert 'Repeated &lt;title&gt;' in loans.text and 'Pickup movie' not in loans.text
    assert 'Pickup movie' in holds.text and 'Repeated &lt;title&gt;' not in holds.text
    assert loans.context['summary_counts'] == holds.context['summary_counts'] == {'loan': 3, 'hold': 2}
    assert client.get('/?tab=loans').context['tab'] == 'loans'
    assert all('tab=loans' not in link['href'] for link in links(holds))
    assert 'role="tab"' not in loans.text and 'role="tablist"' not in loans.text


@pytest.mark.parametrize('query', ['tab=both', 'tab=LOANS', 'tab=%3Csecret%3E',
                                  'view=covers', 'view=GRID', 'view=%3Csecret%3E'])
def test_invalid_selectors_safe(portal, query):
    response = portal[0].get('/?' + query)
    assert response.status_code == 400 and '<secret>' not in response.text


def test_empty_selectors_defaults_and_single_kind_empty_copy(portal):
    client, store, _ = portal
    store.set_credentials('paloalto', Credentials('synthetic', 'synthetic'))
    SyncService(store, lambda *_: Snapshot(())).sync('paloalto')
    loans = client.get('/?library=paloalto&tab=&view=')
    holds = client.get('/?library=paloalto&tab=holds&view=list')
    assert loans.context['tab'] == 'loans' and loans.context['view'] == 'list'
    assert 'No loans in the available snapshots.' in loans.text
    assert 'No holds in the available snapshots.' in holds.text
    assert all('view=list' not in link['href'] for link in links(holds))


def test_nav_filters_and_grid_controls_preserve_dimensions(portal):
    client, store, _ = portal
    seed(store)
    page = client.get('/?library=paloalto&media=video&tab=holds&view=grid')
    hrefs = {link['href'] for link in links(page)}
    assert '/?library=paloalto&media=video&view=grid' in hrefs
    assert '/calendar?library=paloalto&media=video' in hrefs
    assert '/?library=sjpl&media=video&tab=holds&view=grid' in hrefs
    assert '/?library=paloalto&tab=holds&view=grid' in hrefs
    assert '/?library=paloalto&media=video&tab=holds' in hrefs
    assert '/settings' in hrefs
    header_hrefs = {attrs['href'] for tag, attrs in Markup(page.text.split('</header>')[0]).tags
                    if tag == 'a' and attrs['href'] != '/settings'}
    assert header_hrefs == {'/?library=paloalto&media=video&view=grid',
                            '/?library=paloalto&media=video&tab=holds&view=grid',
                            '/calendar?library=paloalto&media=video', '/sales'}


@pytest.mark.parametrize('tab', ['loans', 'holds'])
def test_grid_preserves_list_metadata_and_local_fallback(portal, tab):
    client, store, _ = portal
    seed(store)
    listed = client.get('/?library=paloalto&tab=' + tab)
    grid = client.get('/?library=paloalto&tab=' + tab + '&view=grid')
    assert grid.context['items'] == listed.context['items']
    expected = (['Repeated &lt;title&gt;', 'Author &lt;one&gt;', 'UNRECOGNIZED',
                 'Renewed', 'Checked out', '2028-02-29', 'Loan'] if tab == 'loans' else
                ['Pickup movie', 'DVD', 'Desk &lt;west&gt;', 'Queue position: 0',
                 'Ready for pickup', '2028-02-02', 'Pick up by', 'MUSIC_CD',
                 'Queue position: 4', 'In queue', 'Hold', 'No deadline reported'])
    for text in expected + ['Palo Alto City Library']:
        assert text in listed.text and text in grid.text
    tags = Markup(grid.text).tags
    assert not any(tag == 'img' for tag, _ in tags)  # No eligible books in this fixture.
    assert [attrs for tag, attrs in tags if tag == 'script'] == [
        {'src': '/assets/covers.js', 'defer': None}]
    assert 'media-icon' in grid.text and 'Open Library' in grid.text
    assert grid.text.count('Repeated &lt;title&gt;') == (2 if tab == 'loans' else 0)
    if tab == 'loans':
        assert 'Other' in grid.text
    assert "img-src 'self'" in grid.headers['content-security-policy']


def test_grid_cover_handles_are_private_and_other_views_remain_script_free(portal):
    client, store, _ = portal
    store.set_credentials('paloalto', Credentials('synthetic-card', 'synthetic-pin'))
    snapshot = Snapshot((
        LibraryItem('loan', 'Synthetic private title', 'Checked out',
                    item_id='synthetic-book-transaction', author='Synthetic private author', format='BK'),
        LibraryItem('loan', 'No author fallback', 'Checked out', format='BK'),
        LibraryItem('loan', 'Film fallback', 'Checked out', format='DVD'),
    ))
    assert SyncService(store, lambda *_: snapshot).sync('paloalto')['paloalto']['ok']
    grid = client.get('/?view=grid')
    tags = Markup(grid.text).tags
    images = [attrs for tag, attrs in tags if tag == 'img']
    assert len(images) == 1
    image = images[0]
    route = image['data-cover-url']
    assert re.fullmatch(r'/covers/[A-Za-z0-9_-]{32}', route)
    assert 'src' not in image and image['loading'] == 'lazy' and image['alt'] == ''
    assert 'Synthetic' not in route and 'synthetic-card' not in route
    assert [attrs for tag, attrs in tags if tag == 'script'] == [
        {'src': '/assets/covers.js', 'defer': None}]
    assert grid.text.count('media-icon') == 3
    assert 'No author fallback' in grid.text and 'Film fallback' in grid.text
    assert "script-src 'self'" in grid.headers['content-security-policy']
    assert "img-src 'self'" in grid.headers['content-security-policy']
    for path in ('/', '/?tab=holds', '/calendar?month=2028-02'):
        page = client.get(path)
        assert not any(tag in ('img', 'script') for tag, _ in Markup(page.text).tags)
        assert "script-src 'none'" in page.headers['content-security-policy']
        assert "img-src 'self'" in page.headers['content-security-policy']
    client.cookies.clear()
    assert client.get(route).status_code == 401


def test_calendar_requires_authentication(portal):
    client, _, _ = portal
    client.cookies.clear()
    assert client.get('/calendar').status_code == 303


@pytest.mark.parametrize('month', ['2028-2', '2028-00', '0000-01', '10000-01',
                                   '２０２８-02', '<private-month>'])
def test_calendar_invalid_month_fixed_error(portal, month):
    response = portal[0].get('/calendar', params={'month': month})
    assert response.status_code == 400
    assert response.json() == {'detail': 'Invalid calendar month'}


def test_calendar_leap_month_deadlines_undated_and_filtered_navigation(portal):
    client, store, _ = portal
    seed(store)
    page = client.get('/calendar?month=2028-02&library=paloalto')
    calendar = page.context['calendar']
    assert calendar['dated_count'] == 3 and calendar['weeks'][-1][2]['day'] == 29
    assert [item['title'] for item in calendar['undated']] == ['Undated music']
    assert 'Outside month' not in page.text and 'SJ book' not in page.text
    assert 'Pick up by' not in page.text and 'Queue position:' not in page.text
    assert 'Author &lt;one&gt;' not in page.text and 'UNRECOGNIZED' not in page.text
    assert 'No deadline reported' in page.text and 'Undated music' in page.text
    assert 'class="calendar-grid"' in page.text and 'class="calendar-agenda"' in page.text
    hrefs = {link['href'] for link in links(page)}
    assert '/calendar?library=paloalto&month=2028-01' in hrefs
    assert '/calendar?library=paloalto&month=2028-03' in hrefs
    assert '/calendar?library=paloalto' in hrefs
    assert '/?library=paloalto&tab=holds' in hrefs
    audio = client.get('/calendar?month=2028-02&library=paloalto&media=audio')
    assert audio.context['calendar']['dated_count'] == 0
    assert [item['title'] for item in audio.context['calendar']['undated']] == ['Undated music']
    assert '/calendar?library=paloalto&media=audio&month=2028-03' in {x['href'] for x in links(audio)}
    header_hrefs = {attrs['href'] for tag, attrs in Markup(audio.text.split('</header>')[0]).tags
                    if tag == 'a' and attrs['href'] != '/settings'}
    assert header_hrefs == {'/?library=paloalto&media=audio',
                            '/?library=paloalto&media=audio&tab=holds',
                            '/calendar?library=paloalto&media=audio', '/sales'}
    assert '/calendar?library=paloalto&media=video&month=2028-02' in {x['href'] for x in links(audio)}


@pytest.mark.parametrize(('month', 'field'), [('0001-01', 'previous_month'), ('9999-12', 'next_month')])
def test_calendar_boundary_navigation_disabled(portal, month, field):
    page = portal[0].get('/calendar?month=' + month)
    assert page.status_code == 200 and page.context['calendar'][field] is None
    assert 'aria-disabled="true"' in page.text


def test_calendar_uses_la_date_and_overdue_not_today(portal, monkeypatch):
    from hub import app as app_module
    class Clock:
        @staticmethod
        def now(tz):
            assert tz == LA
            return datetime(2028, 2, 3, 1, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(app_module, 'datetime', Clock)
    client, store, _ = portal
    seed(store)
    page = client.get('/calendar?month=2028-02')
    assert page.context['today'] == '2028-02-02'
    events = [item for cell in page.context['calendar']['agenda'] for item in cell['items']]
    assert next(item for item in events if item['title'] == 'SJ book')['is_overdue']
    assert not next(item for item in events if item['title'] == 'Pickup movie')['is_overdue']
    assert client.get('/calendar').context['calendar']['month'] == '2028-02'


@pytest.mark.parametrize('path', ['/', '/?view=grid', '/?tab=holds', '/calendar?month=2028-02'])
def test_hidden_libraries_and_snapshot_race_use_coherent_names(portal, monkeypatch, path):
    client, store, _ = portal
    seed(store)
    store.update_library('sjpl', 'Hidden name', False)
    original = store.read_snapshot
    calls = []
    def snapshot_then_add():
        calls.append(True)
        snapshot = original()
        if len(calls) == 1:
            store.add_library('Concurrent library', 'https://seattle.bibliocommons.com')
        return snapshot
    monkeypatch.setattr(store, 'read_snapshot', snapshot_then_add)
    monkeypatch.setattr(store, 'libraries', lambda *_: pytest.fail('Use snapshot names'))
    page = client.get(path)
    assert page.status_code == 200 and len(calls) == 1
    assert 'Hidden name' not in page.text and 'Concurrent library' not in page.text
    assert 'sjpl' not in page.context['libraries']
    assert client.get('/calendar?library=sjpl').status_code == 400


def test_calendar_empty_states_and_closed_status_with_warning(portal):
    client, store, _ = portal
    unknown = client.get('/calendar?library=paloalto')
    assert 'no account totals are available' in unknown.text.lower()
    store.set_credentials('paloalto', Credentials('synthetic', 'synthetic'))
    SyncService(store, lambda *_: Snapshot(())).sync('paloalto')
    empty = client.get('/calendar?library=paloalto')
    assert 'No deadlines in this month' in empty.text
    assert empty.context['has_snapshot'] is True
    store.record_failure('paloalto', 'ConnectorUnavailable', 'Saved snapshot retained.')
    warned = client.get('/calendar?library=paloalto')
    assert 'incomplete or out of date' in warned.text
    assert warned.text.index('class="panel collection"') < warned.text.index('id="library-status"')
    details = [attrs for tag, attrs in Markup(warned.text).tags if tag == 'details']
    assert len(details) == 1 and 'open' not in details[0]


def test_calendar_undated_loans_and_holds_are_not_lost_or_invented(portal):
    client, store, _ = portal
    store.set_credentials('paloalto', Credentials('synthetic', 'synthetic'))
    snapshot = Snapshot((LibraryItem('loan', 'Unknown loan date', 'Checked out', format='UNKNOWN'),
                         LibraryItem('hold', 'Unknown pickup date', 'In transit', format='BK')))
    assert SyncService(store, lambda *_: snapshot).sync('paloalto')['paloalto']['ok']
    page = client.get('/calendar?month=2028-02&library=paloalto')
    assert page.context['calendar']['dated_count'] == 0
    assert {item['kind'] for item in page.context['calendar']['undated']} == {'loan', 'hold'}
    undated = page.text.split('id="calendar-undated"')[1].split('<details')[0]
    assert 'Unknown loan date' in undated and 'Unknown pickup date' in undated
    assert 'Checked out' not in undated and 'In transit' not in undated and 'UNKNOWN' not in undated
    assert 'calendar-visible-titles' in undated
    assert '<time' not in undated


@pytest.mark.parametrize('query', ['media=invalid', 'library=unknown'])
def test_calendar_invalid_filters_fail_closed(portal, query):
    assert portal[0].get('/calendar?' + query).status_code == 400


def test_mountainview_native_preset_and_private_security(portal, monkeypatch):
    client, store, csrf = portal
    assert 'mountainview' not in store.libraries()
    page = client.get('/settings')
    assert 'Add Mountain View Public Library' in page.text
    assert 'name="name" value="Mountain View Public Library"' in page.text
    assert 'name="catalog_url" value="https://librarycatalog.mountainview.gov/"' in page.text
    assert 'experimental' not in page.text.lower()
    fields = {'name': 'Mountain View Public Library',
              'catalog_url': 'https://librarycatalog.mountainview.gov/', 'csrf_token': csrf}
    before = store.library_definitions()
    for origin in (None, 'null', 'https://foreign.example'):
        result = client.post('/settings/libraries/add', data=fields,
                             headers={'origin': origin} if origin else {})
        assert result.status_code == 403
    assert client.post('/settings/libraries/add', data={**fields, 'csrf_token': 'bad'},
                       headers={'origin': 'https://localhost'}).status_code == 403
    assert store.library_definitions() == before
    monkeypatch.setattr(store, 'set_credentials', lambda *_: pytest.fail('Preset must not reuse credentials'))
    result = client.post('/settings/libraries/add', data=fields, headers={'origin': 'https://localhost'})
    assert result.status_code == 303
    page = client.get('/settings')
    state = page.context['states']['mountainview']
    assert not state['connected'] and not state['last_success'] and not state['last_attempt']
    definition = next(x for x in page.context['definitions'] if x['library_id'] == 'mountainview')
    assert definition['catalog_url'] == 'https://librarycatalog.mountainview.gov'
    assert 'mountainview.bibliocommons.com' not in page.text
    assert 'Library card number' in page.text and 'PIN or password' in page.text
    mountainview = page.text.split('aria-labelledby="library-mountainview"', 1)[1].split('</section>', 1)[0]
    assert 'Credentials not configured · Authentication not verified' in mountainview
    assert 'experimental' not in mountainview.lower()
