"""Isolated UI/HTTP acceptance; temporary state and synthetic providers only."""
from html.parser import HTMLParser
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import Credentials, LibraryItem, Snapshot
from hub.store import Store
from hub.sync import SyncBusy, SyncService, sync_lock

ORIGIN = {'origin': 'https://localhost'}


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags = []
        self.forms = []
        self.current = None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == 'form':
            self.current = {'attrs': attrs, 'fields': set()}
            self.forms.append(self.current)
        if self.current is not None and tag in ('input', 'select'):
            self.current['fields'].add(attrs.get('name'))

    def handle_endtag(self, tag):
        if tag == 'form':
            self.current = None


@pytest.fixture
def portal(tmp_path):
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-private-test-password')
    token, csrf = store.new_session(authenticated=True)
    settings = Settings(data_dir=store.directory, worker_enabled=False,
                        trusted_origins=('https://localhost',))
    # No provider network calls, even when refresh is exercised.
    app = create_app(settings, store=store, connector=lambda *_: Snapshot(()))
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        yield client, store, csrf


def post(portal, path, **fields):
    client, _, csrf = portal
    return client.post(path, data={'csrf_token': csrf, **fields}, headers=ORIGIN)


def seed(store):
    data = {
        'paloalto': Snapshot((LibraryItem('loan', 'Paper volume', 'Checked out', format='BK'),
                              LibraryItem('hold', 'Jazz disc', 'In queue', format='MUSIC_CD'),
                              LibraryItem('loan', 'Mystery object', 'Checked out', format='UNRECOGNIZED'))),
        'sjpl': Snapshot((LibraryItem('loan', 'Movie disc', 'Checked out', format='BLURAY'),
                         LibraryItem('hold', 'Concert video', 'In queue', format='NONSTANDARD_VIDEO'))),
    }
    for key in data:
        store.set_credentials(key, Credentials('synthetic-card-' + key, 'synthetic-pin'))
        SyncService(store, lambda library, _: data[library]).sync(key)


@pytest.mark.parametrize(('raw', 'category'), [
    ('BK', 'books'), ('MUSIC_CD', 'audio'), ('BLURAY', 'video'),
    ('NONSTANDARD_VIDEO', 'video'), ('Book', 'books'), ('paperback', 'books'),
    ('Large Print', 'books'), ('Audio CD', 'audio'), ('music cd', 'audio'),
    ('Audiobook', 'audio'), ('AB', 'audio'), ('DVD', 'video'), ('Blu-ray', 'video'),
    ('unknown', 'other'), ('A DVD book title', 'other'), ('EBOOK', 'other'),
    (None, 'other'), ('', 'other'), (123, 'other'),
])
def test_media_classifier(raw, category):
    from hub.media import MEDIA_TYPES, media_category
    assert list(MEDIA_TYPES) == ['books', 'audio', 'video', 'other']
    assert media_category(raw) == category


@pytest.mark.parametrize(('query', 'titles'), [
    ('', ['Paper volume', 'Jazz disc', 'Mystery object', 'Movie disc', 'Concert video']),
    ('?media=', ['Paper volume', 'Jazz disc', 'Mystery object', 'Movie disc', 'Concert video']),
    ('?media=books', ['Paper volume']), ('?media=audio', ['Jazz disc']),
    ('?media=video', ['Movie disc', 'Concert video']), ('?media=other', ['Mystery object']),
    ('?library=paloalto&media=audio', ['Jazz disc']),
    ('?library=paloalto&media=video', []), ('?library=sjpl&media=video', ['Movie disc', 'Concert video']),
])
def test_separate_dashboard_tabs_and_combined_api_filters(portal, query, titles):
    client, store, _ = portal
    seed(store)
    response = client.get('/' + query)
    holds = client.get('/' + query + ('&' if query else '?') + 'tab=holds')
    assert response.status_code == holds.status_code == 200
    api = client.get('/api/items' + query)
    assert api.status_code == 200
    assert sorted(item['title'] for item in api.json()['items']) == sorted(titles)
    loan_titles = {item['title'] for item in api.json()['items'] if item['kind'] == 'loan'}
    hold_titles = {item['title'] for item in api.json()['items'] if item['kind'] == 'hold'}
    for title in ['Paper volume', 'Jazz disc', 'Mystery object', 'Movie disc', 'Concert video']:
        assert (title in response.text) == (title in loan_titles)
        assert (title in holds.text) == (title in hold_titles)
    assert response.context['summary_counts'] == holds.context['summary_counts'] == {
        'loan': sum(item['kind'] == 'loan' for item in api.json()['items']),
        'hold': sum(item['kind'] == 'hold' for item in api.json()['items']),
    }


@pytest.mark.parametrize('media', ['all', 'Books', 'dvd', ' video', '<script>', 'video,audio'])
def test_invalid_media_rejected_consistently(portal, media):
    client, _, _ = portal
    for path in ('/', '/api/items'):
        assert client.get(path, params={'media': media}).status_code == 400


def test_filter_links_preserve_other_dimension_and_raw_formats(portal):
    client, store, _ = portal
    seed(store)
    page = client.get('/?library=paloalto&media=audio')
    links = [attrs['href'] for tag, attrs in Markup(page.text).tags
             if tag == 'a' and attrs.get('href', '').startswith('/?')]
    queries = [parse_qs(urlsplit(href).query) for href in links]
    assert {'media': ['audio']} in queries  # All libraries retains media.
    assert {'library': ['sjpl'], 'media': ['audio']} in queries
    assert {'library': ['paloalto']} in queries  # All media retains library.
    assert {'library': ['paloalto'], 'media': ['video']} in queries
    # Audio belongs to a hold: default Loans stays separate, raw format survives
    # on the matching Holds tab rather than disappearing from the UI entirely.
    assert 'MUSIC_CD' not in page.text
    assert 'MUSIC_CD' in client.get('/?library=paloalto&media=audio&tab=holds').text
    assert page.context['filter_url'](library='a&b', media='video') == '/?library=a%26b&media=video'


def test_collection_before_closed_details_with_visible_incomplete_warning(portal):
    client, store, _ = portal
    seed(store)
    store.record_failure('paloalto', 'ConnectorUnavailable', 'Saved snapshot retained.')
    page = client.get('/')
    assert page.context['any_attention'] is True
    assert page.text.index('class="panel collection"') < page.text.index('id="library-status"')
    details = [attrs for tag, attrs in Markup(page.text).tags if tag == 'details']
    assert len(details) == 1 and details[0]['id'] == 'library-status' and 'open' not in details[0]
    before = page.text.split('<details')[0]
    assert 'role="status"' in before
    assert 'incomplete' in before.lower() and 'saved' in before.lower()
    assert 'Saved snapshot retained.' in page.text
    assert 'reading list' not in page.text.lower() and 'next read' not in page.text.lower()
    assert 'Library activity' in page.text


def test_unverified_and_verified_empty_are_distinct(portal):
    client, store, _ = portal
    empty = client.get('/?library=paloalto')
    assert 'no account totals are available' in empty.text.lower()
    assert '0 loans' not in empty.text
    store.set_credentials('paloalto', Credentials('synthetic-card', 'synthetic-pin'))
    saved = client.get('/?library=paloalto')
    assert 'authentication not verified' in saved.text.lower()
    SyncService(store, lambda *_: Snapshot(())).sync('paloalto')
    synced = client.get('/?library=paloalto')
    assert synced.context['any_attention'] is False
    assert '0 loans' in synced.text and '0 holds' in synced.text
    assert 'No loans in the available snapshots.' in synced.text
    assert 'No holds in the available snapshots.' in client.get('/?library=paloalto&tab=holds').text


def test_settings_forms_are_separate_and_defaults_retained(portal):
    client, store, _ = portal
    page = client.get('/settings')
    assert page.status_code == 200
    definitions = store.library_definitions()
    assert {'paloalto', 'sjpl', 'sunnyvale'} <= {row['library_id'] for row in definitions}
    forms = Markup(page.text).forms
    by_action = {form['attrs']['action']: form for form in forms}
    assert by_action['/settings/libraries/add']['fields'] == {'csrf_token', 'name', 'catalog_url'}
    for key in ('paloalto', 'sjpl', 'sunnyvale'):
        assert by_action['/settings/libraries/' + key]['fields'] == {'csrf_token', 'name', 'enabled'}
        assert by_action['/settings/' + key]['fields'] == {'csrf_token', 'card_number', 'pin'}
    assert all(form['attrs']['method'] == 'post' for form in forms)
    assert all(form['attrs']['enctype'] == 'application/x-www-form-urlencoded' for form in forms)
    assert 'other catalog systems are not supported yet' in page.text.lower()
    assert 'Hidden &amp; paused' in page.text and 'Shown &amp; synced' in page.text


def test_settings_concurrent_add_uses_one_coherent_registry_view(portal, monkeypatch):
    client, store, csrf = portal
    store.set_credentials('paloalto', Credentials('synthetic-card', 'synthetic-pin'))
    store.update_library('paloalto', 'Renamed hidden library', False)
    before = store.library_definitions(include_disabled=True)
    original_management = store.card_management
    management_calls = []
    added = None

    def management_then_add():
        nonlocal added
        management_calls.append(())
        management = original_management()
        if added is None:
            # Commit an add after the coherent read, before rendering starts.
            added = store.add_library('Concurrent synthetic library',
                                      'https://seattle.bibliocommons.com/')
        return management

    monkeypatch.setattr(store, 'card_management', management_then_add)
    monkeypatch.setattr(store, 'status', lambda **_: pytest.fail('Settings must not reread library status'))
    first = client.get('/settings')
    assert first.status_code == 200
    assert first.context['definitions'] == before
    assert 'Concurrent synthetic library' not in first.text
    second = client.get('/settings')
    assert second.status_code == 200
    assert second.context['definitions'] == store.library_definitions(include_disabled=True)
    assert 'Concurrent synthetic library' in second.text
    assert 'https://seattle.bibliocommons.com' in second.text
    assert management_calls == [(), ()]

    for page in (first, second):
        definitions = page.context['definitions']
        states = page.context['states']
        assert set(states) == {row['library_id'] for row in definitions}
        assert page.context['libraries'] == {row['library_id']: row['name'] for row in definitions}
        assert page.context['csrf_token'] == csrf
        assert states['paloalto']['connected'] is True
        assert states['paloalto']['enabled'] is False
        assert 'Renamed hidden library' in page.text
        forms = {form['attrs']['action']: form for form in Markup(page.text).forms}
        for row in definitions:
            key = row['library_id']
            assert row['name'] == states[key]['name']
            assert row['enabled'] == states[key]['enabled']
            assert row['catalog_url'] == f'https://{key}.bibliocommons.com'
            assert forms['/settings/libraries/' + key]['fields'] == {'csrf_token', 'name', 'enabled'}
            assert forms['/settings/' + key]['fields'] == {'csrf_token', 'card_number', 'pin'}


def test_add_is_unverified_escaped_and_never_contacts_provider(portal):
    client, store, _ = portal
    before = store.library_definitions()
    result = post(portal, '/settings/libraries/add', name='<img src=x onerror=alert(1)>',
                  catalog_url='https://seattle.bibliocommons.com/')
    assert result.status_code == 303
    assert len(store.library_definitions()) == len(before) + 1
    added = next(row for row in store.library_definitions() if row['library_id'] not in {r['library_id'] for r in before})
    page = client.get('/settings')
    assert '<img src=x' not in page.text and '&lt;img src=x' in page.text
    state = next(row for row in store.status() if row['library_id'] == added['library_id'])
    assert state['last_attempt'] is None and state['last_success'] is None and not state['connected']
    assert added['catalog_url'] in page.text
    response = post(portal, '/settings/' + added['library_id'], card_number='new-synthetic-card', pin='new-synthetic-pin')
    assert response.status_code == 303
    assert store.get_credentials(added['library_id']) == Credentials('new-synthetic-card', 'new-synthetic-pin')
    assert 'new-synthetic-pin' not in client.get('/settings').text


def test_duplicate_catalog_keeps_existing_data_and_friendly_error(portal):
    client, store, _ = portal
    seed(store)
    before = store.read_snapshot()
    catalog = next(row['catalog_url'] for row in store.library_definitions() if row['library_id'] == 'paloalto')
    result = post(portal, '/settings/libraries/add', name='Duplicate', catalog_url=catalog)
    assert result.status_code == 400
    assert 'existing' in result.text.lower() and 'settings' in result.text.lower()
    assert store.read_snapshot() == before


@pytest.mark.parametrize('url', ['http://seattle.bibliocommons.com', 'https://example.com',
                                'https://seattle.bibliocommons.com/v2', 'https://seattle.bibliocommons.com?x=1',
                                'https://name:secret@seattle.bibliocommons.com',
                                'https://seattle.bibliocommons.com:443', 'https://Seattle.bibliocommons.com'])
def test_invalid_catalog_adds_nothing_and_does_not_echo_input(portal, url):
    _, store, _ = portal
    before = store.library_definitions()
    response = post(portal, '/settings/libraries/add', name='Synthetic', catalog_url=url)
    assert response.status_code == 400
    assert store.library_definitions() == before
    assert 'name:secret' not in response.text


@pytest.mark.parametrize('name', ['', '   ', 'x' * 121, 'bad\nname', 'bad\x00name'])
def test_invalid_names(portal, name):
    _, store, _ = portal
    before = store.library_definitions()
    assert post(portal, '/settings/libraries/add', name=name,
                catalog_url='https://seattle.bibliocommons.com').status_code == 400
    assert post(portal, '/settings/libraries/paloalto', name=name, enabled='true').status_code == 400
    assert store.library_definitions() == before


@pytest.mark.parametrize('enabled', ['', 'on', '1', 'True', 'FALSE', 'yes'])
def test_metadata_requires_exact_enabled_values(portal, enabled):
    _, store, _ = portal
    before = store.library_definitions()
    assert post(portal, '/settings/libraries/paloalto', name='New name', enabled=enabled).status_code == 400
    assert store.library_definitions() == before


def test_metadata_rename_hide_reenable_retains_ciphertext_and_snapshots(portal, monkeypatch):
    client, store, _ = portal
    seed(store)
    credentials = store.get_credentials('paloalto')
    items = store.items('paloalto')
    with store.connection() as con:
        ciphertext = con.execute('SELECT credentials FROM accounts WHERE library_id=?', ('paloalto',)).fetchone()[0]
    monkeypatch.setattr(store, 'set_credentials', lambda *_: pytest.fail('Metadata must not touch credentials'))
    assert post(portal, '/settings/libraries/paloalto', name='Renamed <library>', enabled='true').status_code == 303
    assert store.items('paloalto')[0]['library_name'] == 'Renamed <library>'
    assert post(portal, '/settings/libraries/paloalto', name='Renamed <library>', enabled='false').status_code == 303
    for path in ('/', '/api/items', '/api/status'):
        response = client.get(path)
        assert 'Paper volume' not in response.text and 'Renamed' not in response.text
    for path in ('/?library=paloalto', '/api/items?library=paloalto'):
        assert client.get(path).status_code == 400
    assert 'Renamed &lt;library&gt;' in client.get('/settings').text
    assert len(store.items('paloalto', include_disabled=True)) == len(items)
    assert post(portal, '/settings/libraries/paloalto', name='Restored library', enabled='true').status_code == 303
    assert [row['title'] for row in store.items('paloalto')] == [row['title'] for row in items]
    assert store.get_credentials('paloalto') == credentials
    with store.connection() as con:
        assert con.execute('SELECT credentials FROM accounts WHERE library_id=?', ('paloalto',)).fetchone()[0] == ciphertext


def test_all_disabled_guides_to_settings(portal):
    client, store, _ = portal
    for row in store.library_definitions():
        store.update_library(row['library_id'], row['name'], False)
    response = client.get('/')
    assert response.status_code == 200
    assert 'No libraries are enabled' in response.text
    assert 'Settings' in response.text and '0 loans' not in response.text
    assert client.get('/api/items').json() == {'items': []}
    assert len(client.get('/settings').context['definitions']) == 3


@pytest.mark.parametrize('path,fields', [
    ('/settings/libraries/add', {'name': 'Seattle', 'catalog_url': 'https://seattle.bibliocommons.com'}),
    ('/settings/libraries/paloalto', {'name': 'Edited', 'enabled': 'true'}),
])
def test_metadata_auth_origin_csrf_and_content_type_guards(portal, path, fields):
    client, store, csrf = portal
    before = store.library_definitions()
    assert client.post(path, data=fields, headers=ORIGIN).status_code == 403
    assert client.post(path, data={**fields, 'csrf_token': 'wrong'}, headers=ORIGIN).status_code == 403
    for origin in (None, 'null', 'https://evil.example'):
        assert client.post(path, data={**fields, 'csrf_token': csrf},
                           headers={'origin': origin} if origin else {}).status_code == 403
    assert client.post(path, json={**fields, 'csrf_token': csrf}, headers=ORIGIN).status_code == 415
    client.cookies.clear()
    assert client.post(path, data={**fields, 'csrf_token': csrf}, headers=ORIGIN).status_code == 401
    assert store.library_definitions() == before


@pytest.mark.parametrize('path,fields', [
    ('/settings/libraries/add', {'name': 'Seattle', 'catalog_url': 'https://seattle.bibliocommons.com'}),
    ('/settings/libraries/paloalto', {'name': 'Edited', 'enabled': 'true'}),
])
def test_metadata_rejects_extra_or_missing_fields(portal, path, fields):
    assert post(portal, path, **fields, pin='never-echo-this').status_code == 400
    missing = dict(fields)
    missing.pop('name')
    assert post(portal, path, **missing).status_code == 400


@pytest.mark.parametrize('method,path,fields', [
    ('add_library', '/settings/libraries/add', {'name': 'Seattle', 'catalog_url': 'https://seattle.bibliocommons.com'}),
    ('update_library', '/settings/libraries/paloalto', {'name': 'Edited', 'enabled': 'true'}),
    ('set_card_credentials', '/settings/paloalto', {'card_number': 'x', 'pin': 'y'}),
])
def test_busy_writes_are_friendly_conflicts(portal, monkeypatch, method, path, fields):
    _, store, _ = portal
    seed(store)
    before_definitions = store.library_definitions()
    before_cards = store.card_management()
    before_items = store.items('paloalto')
    before_credentials = store.get_card_credentials('paloalto')
    def busy(*_, **__):
        raise SyncBusy('private provider internals')
    with monkeypatch.context() as mocked:
        mocked.setattr(store, method, busy)
        response = post(portal, path, **fields)
    assert response.status_code == 409
    assert 'try again' in response.text.lower() and 'private provider internals' not in response.text
    with sync_lock(store):
        response = post(portal, path, **fields)
    assert response.status_code == 409
    assert 'try again' in response.text.lower()
    assert store.library_definitions() == before_definitions
    assert store.card_management() == before_cards
    assert store.items('paloalto') == before_items
    assert store.get_card_credentials('paloalto') == before_credentials
