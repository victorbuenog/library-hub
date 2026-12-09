"""Household UI/security acceptance: temporary synthetic state, no real network."""
from datetime import date
from dataclasses import replace
from html import escape
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import Credentials, LibraryItem, Snapshot
from hub.store import Store
from hub.sync import SyncBusy, sync_lock

PASSWORD = 'synthetic-household-dashboard-password'
ORIGIN = {'origin': 'https://localhost'}
PRIMARY = Credentials('synthetic-primary-00112233', 'synthetic-primary-secret')
PARTNER = Credentials('synthetic-partner-44556677', 'synthetic-partner-secret')


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags, self.forms, self.details = [], [], []
        self.current = None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == 'details':
            self.details.append(attrs)
        if tag == 'form':
            self.current = {'attrs': attrs, 'fields': {}, 'closed_details': bool(self.details)}
            self.forms.append(self.current)
        if self.current is not None and tag in ('input', 'select'):
            self.current['fields'][attrs['name']] = attrs

    def handle_endtag(self, tag):
        if tag == 'form':
            self.current = None
        if tag == 'details':
            self.details.pop()


@pytest.fixture
def household(tmp_path):
    store = Store(tmp_path / 'synthetic')
    store.set_admin_password(PASSWORD)
    token, csrf = store.new_session(authenticated=True)
    calls = []

    def connector(library, credentials):
        calls.append((library, credentials.card_number))
        return snapshot()

    app = create_app(Settings(data_dir=store.directory, worker_enabled=False,
                              trusted_origins=('https://localhost',)),
                     store=store, connector=connector)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        yield client, store, csrf, calls


def snapshot():
    return Snapshot((LibraryItem('loan', 'Identical title', 'Checked out', format='DVD',
                                 due_date=date(2026, 11, 20), item_id='identical-provider-id'),
                     LibraryItem('hold', 'Shared hold', 'Ready for pickup', format='DVD',
                                 pickup_deadline=date(2026, 11, 21), item_id='identical-hold-id')))


def seed(household):
    _, store, _, _ = household
    store.set_credentials('paloalto', PRIMARY)
    partner = store.add_card('paloalto', 'Partner', PARTNER)
    store.save_snapshot('paloalto', snapshot())
    store.save_card_snapshot(partner, snapshot())
    return partner


def post(household, path, **fields):
    client, _, csrf, _ = household
    return client.post(path, data={'csrf_token': csrf, **fields}, headers=ORIGIN)


def assert_secret_free(response, *extra):
    for value in (PRIMARY.card_number, PRIMARY.pin, PARTNER.card_number, PARTNER.pin, *extra):
        assert value not in response.text
        assert escape(value) not in response.text


def test_settings_grouped_masks_blank_forms_and_closed_disclosures(household):
    client, store, _, calls = household
    partner = seed(household)
    store.add_card('sjpl', 'Short card', Credentials('123', 'short-secret'))
    page = client.get('/settings')
    assert page.status_code == 200
    assert_secret_free(page, 'short-secret')
    assert 'Card number: ***<' in page.text
    assert PRIMARY.card_number[-4:] in page.text and PARTNER.card_number[-4:] in page.text
    assert 'My card' in page.text and 'Partner' in page.text
    assert set(page.context['card_groups']) == set(page.context['states'])
    assert {c['card_id'] for c in page.context['card_groups']['paloalto']} == {'paloalto', partner}
    assert 'do not overwrite your primary card' in page.text
    assert 'archived and hidden until a successful sync' in page.text
    parsed = Markup(page.text)
    forms = {form['attrs']['action']: form for form in parsed.forms}
    assert forms['/refresh?return_to=settings']['fields'].keys() == {'csrf_token'}
    for action in ('/settings/paloalto', '/settings/cards/'+partner+'/credentials',
                   '/settings/cards/'+partner+'/reveal', '/settings/libraries/paloalto/cards'):
        form = forms[action]
        assert form['attrs']['method'] == 'post'
        assert form['attrs']['enctype'] == 'application/x-www-form-urlencoded'
        assert form['closed_details']
        assert all(not field.get('value') for key, field in form['fields'].items()
                   if key in ('card_number', 'pin', 'dashboard_password'))
    assert not any('open' in attrs for tag, attrs in parsed.tags if tag == 'details')
    assert calls == []


def test_add_partner_independent_and_duplicate_never_overwrites(household):
    client, store, _, calls = household
    store.set_credentials('paloalto', PRIMARY)
    store.save_snapshot('paloalto', snapshot())
    before = store.read_snapshot()
    result = post(household, '/settings/libraries/paloalto/cards', label='<Partner & family>',
                  card_number=PARTNER.card_number, pin=PARTNER.pin)
    assert result.status_code == 303
    assert_secret_free(result)
    cards = store.cards('paloalto')
    partner = next(c['card_id'] for c in cards if not c['is_default'])
    assert store.get_credentials('paloalto') == PRIMARY
    assert store.get_card_credentials(partner) == PARTNER
    assert store.read_snapshot()['items'] == before['items']
    state = next(c for c in cards if c['card_id'] == partner)
    assert state['last_attempt'] is None and state['last_success'] is None
    duplicate = post(household, '/settings/libraries/paloalto/cards', label='Duplicate',
                     card_number=PARTNER.card_number, pin='different-secret')
    assert duplicate.status_code == 400
    assert_secret_free(duplicate, 'different-secret')
    assert store.cards('paloalto') == cards
    assert store.get_card_credentials(partner) == PARTNER
    assert '<Partner & family>' not in client.get('/settings').text
    assert '&lt;Partner &amp; family&gt;' in client.get('/settings').text
    assert calls == []


@pytest.mark.parametrize('fields', [
    {'label': 'Partner', 'card_number': '', 'pin': ''},
    {'label': 'Partner', 'card_number': '', 'pin': 'private-input'},
    {'label': 'Partner', 'card_number': 'private-input', 'pin': ''},
    {'label': '', 'card_number': 'private-input', 'pin': 'private-pin'},
    {'label': 'x'*121, 'card_number': 'private-input', 'pin': 'private-pin'},
    {'label': 'Partner', 'card_number': 'x'*1025, 'pin': 'private-pin'},
    {'label': 'Partner', 'card_number': 'private-input', 'pin': 'x'*1025},
])
def test_new_card_requires_all_own_bounded_fields(household, fields):
    _, store, _, _ = household
    before = store.card_management()
    response = post(household, '/settings/libraries/paloalto/cards', **fields)
    assert response.status_code == 400
    assert_secret_free(response, 'private-input', 'private-pin')
    assert store.card_management() == before


def test_metadata_scope_pause_and_reactivate_preserve_credentials(household):
    client, store, _, _ = household
    partner = seed(household)
    credentials = store.get_card_credentials(partner)
    result = post(household, '/settings/cards/'+partner, label='<Partner & renamed>', enabled='false')
    assert result.status_code == 303
    assert store.get_card_credentials(partner) == credentials
    assert {i['card_id'] for i in store.items()} == {'paloalto'}
    assert len(store.read_snapshot(include_disabled=True)['items']) == 4
    for path in ('/', '/api/items', '/calendar'):
        assert client.get(path, params={'card': partner}).status_code == 400
    assert '&lt;Partner &amp; renamed&gt;' in client.get('/settings').text
    assert post(household, '/settings/cards/'+partner, label='Partner restored', enabled='true').status_code == 303
    assert len(store.items()) == 4
    assert {i['card_label'] for i in store.items() if i['card_id'] == partner} == {'Partner restored'}
    assert {i['card_label'] for i in store.items() if i['card_id'] != partner} == {'My card'}
    assert store.get_credentials('paloalto') == PRIMARY


@pytest.mark.parametrize('legacy', [False, True])
def test_partial_credentials_keep_only_configured_blank_fields_and_archive_target(household, legacy):
    client, store, _, _ = household
    partner = seed(household)
    card = 'paloalto' if legacy else partner
    path = '/settings/paloalto' if legacy else '/settings/cards/'+partner+'/credentials'
    old = store.get_card_credentials(card)
    before = store.read_snapshot()
    blank = post(household, path, card_number='', pin='')
    assert blank.status_code == 400 and store.read_snapshot() == before
    result = post(household, path, card_number='', pin='updated-private-pin')
    assert result.status_code == 303
    assert_secret_free(result, 'updated-private-pin')
    assert store.get_card_credentials(card) == Credentials(old.card_number, 'updated-private-pin')
    sibling = partner if legacy else 'paloalto'
    assert {i['card_id'] for i in store.items()} == {sibling}
    with store.connection() as con:
        assert con.execute('SELECT card_id FROM card_snapshot_archive').fetchone()[0] == card
    assert post(household, path, card_number='updated-private-number', pin='').status_code == 303
    assert store.get_card_credentials(card) == Credentials('updated-private-number', 'updated-private-pin')
    assert_secret_free(client.get('/settings'), 'updated-private-number', 'updated-private-pin')


@pytest.mark.parametrize('path', ['/settings/paloalto', '/settings/cards/paloalto/credentials'])
def test_initial_credentials_require_both_and_existing_routes_survive(household, path):
    _, store, _, _ = household
    for number, pin in (('', ''), ('number-input', ''), ('', 'pin-input')):
        response = post(household, path, card_number=number, pin=pin)
        assert response.status_code == 400
        assert 'number-input' not in response.text and 'pin-input' not in response.text
        assert not store.cards('paloalto')[0]['connected']
    assert post(household, path, card_number=PRIMARY.card_number, pin=PRIMARY.pin).status_code == 303
    assert store.get_credentials('paloalto') == PRIMARY


def test_collection_card_identity_filtering_owner_labels_and_no_calendar_item_owner(household):
    client, store, _, _ = household
    partner = seed(household)
    api = client.get('/api/items')
    assert api.status_code == 200 and len(api.json()['items']) == 4
    assert {i['item_id'] for i in api.json()['items']} == {'identical-provider-id', 'identical-hold-id'}
    for view in ('list', 'grid'):
        page = client.get('/', params={'view': view})
        assert page.text.count('Identical title') == 2
        assert '<span class="subline">Card: My card</span>' in page.text
        assert '<span class="subline">Card: Partner</span>' in page.text
        filtered = client.get('/', params={'view': view, 'card': partner, 'library': 'paloalto', 'media': 'video'})
        assert filtered.text.count('Identical title') == 1
        assert len(filtered.context['items']) == 1
        assert filtered.context['items'][0]['card_id'] == partner
        assert filtered.context['summary_counts'] == {'loan': 1, 'hold': 1}
    params = {'card': partner, 'library': 'paloalto', 'media': 'video'}
    assert len(client.get('/api/items', params=params).json()['items']) == 2
    assert client.get('/api/items', params={**params, 'media': 'books'}).json() == {'items': []}
    calendar = client.get('/calendar', params={**params, 'month': '2026-11'})
    assert calendar.status_code == 200 and len(calendar.context['items']) == 2
    assert '<span class="subline">Card:' not in calendar.text
    for path in ('/', '/settings', '/api/items', '/api/status', '/calendar'):
        assert_secret_free(client.get(path))
    status = client.get('/api/status').json()
    assert len(status['cards']) == len(store.cards())
    assert all(not {'masked_number', 'card_number', 'pin', 'credentials', 'account_key'} & c.keys()
               for c in status['cards'])


@pytest.mark.parametrize('path', ['/', '/calendar', '/api/items'])
@pytest.mark.parametrize('card', ['unknown', 'card_'+'A'*32, 'card_'+'a'*31, 'card_'+'f'*32, ' paloalto'])
def test_invalid_card_is_not_repaired(household, path, card):
    client, _, _, _ = household
    seed(household)
    assert client.get(path, params={'card': card}).status_code == 400


def test_card_library_mismatch_and_generated_navigation_preservation(household):
    client, _, _, _ = household
    partner = seed(household)
    for path in ('/', '/calendar', '/api/items'):
        assert client.get(path, params={'library': 'sjpl', 'card': partner}).status_code == 400
    page = client.get('/', params={'library': 'paloalto', 'card': partner, 'media': 'video',
                                   'tab': 'holds', 'view': 'grid'})
    url = page.context['collection_url']
    assert parse_qs(urlsplit(url('loans')).query) == {
        'library': ['paloalto'], 'card': [partner], 'media': ['video'], 'view': ['grid']}
    assert parse_qs(urlsplit(url(library='sjpl')).query) == {
        'library': ['sjpl'], 'media': ['video'], 'tab': ['holds'], 'view': ['grid']}
    assert parse_qs(urlsplit(url(library='')).query)['card'] == [partner]
    parsed = Markup(page.text)
    native = next(f for f in parsed.forms if f['attrs'].get('aria-label') == 'Card filter')
    assert native['attrs']['method'] == 'get'
    assert {k: v.get('value') for k, v in native['fields'].items() if k != 'card'} == {
        'library': 'paloalto', 'media': 'video', 'tab': 'holds', 'view': 'grid'}
    assert 'csrf_token' not in native['fields']
    calendar = client.get('/calendar', params={'card': partner, 'media': 'video', 'month': '2026-11'})
    filters = calendar.context['filter_url']
    assert parse_qs(urlsplit(filters(media='audio')).query) == {
        'card': [partner], 'media': ['audio'], 'month': ['2026-11']}
    native = next(f for f in Markup(calendar.text).forms if f['attrs'].get('aria-label') == 'Card filter')
    assert native['fields']['month']['value'] == '2026-11'
    plain = client.get('/')
    assert plain.context['collection_url']('loans') == '/'
    assert plain.context['collection_url']('holds') == '/?tab=holds'
    assert plain.context['collection_url']('calendar') == '/calendar'


def test_snapshot_card_filter_membership_and_options_use_same_read(household, monkeypatch):
    client, store, _, _ = household
    partner = seed(household)
    original = store.read_snapshot
    calls = []

    def read_then_pause():
        saved = original()
        calls.append(True)
        store.update_card(partner, 'Paused after read', False)
        return saved

    monkeypatch.setattr(store, 'read_snapshot', read_then_pause)
    monkeypatch.setattr(store, 'cards', lambda *a, **kw: pytest.fail('Do not reread cards'))
    page = client.get('/', params={'card': partner})
    assert page.status_code == 200 and len(page.context['items']) == 1
    assert partner in {c['card_id'] for c in page.context['cards']}
    assert page.context['selected_card'] == partner and calls == [True]


def test_healthy_sibling_remains_visible_when_partner_is_unverified(household):
    client, store, _, _ = household
    seed(household)
    partner = next(c['card_id'] for c in store.cards('paloalto') if not c['is_default'])
    store.set_card_credentials(partner, Credentials('replacement-private-number', 'replacement-private-pin'))
    page = client.get('/?library=paloalto')
    assert 'Identical title' in page.text
    assert page.context['has_snapshot'] and page.context['any_attention']
    assert 'authentication not verified' in page.text.lower()
    selected = client.get('/?library=paloalto&card=paloalto')
    assert selected.context['has_snapshot'] and not selected.context['any_attention']
    assert_secret_free(page, 'replacement-private-number', 'replacement-private-pin')


def test_selected_card_status_ignores_failed_sibling_but_all_cards_show_failure(household):
    client, store, _, _ = household
    partner = seed(household)
    store.record_card_attempt(partner)
    store.record_card_failure(partner, 'ConnectorUnavailable', 'Partner sync failed; snapshot retained.')
    overall = client.get('/?library=paloalto')
    assert overall.context['has_snapshot'] and overall.context['any_attention']
    assert overall.text.count('Identical title') == 2
    assert 'Partner sync failed; snapshot retained.' in overall.text
    selected = client.get('/?card=paloalto')
    assert selected.context['has_snapshot'] and not selected.context['any_attention']
    status = selected.text.split('id="library-status"', 1)[1]
    assert 'Partner sync failed' not in status and 'Stale · showing saved snapshot' not in status
    assert 'Snapshot up to date' in status
    assert {state['library_id'] for state in selected.context['states']} == {'paloalto'}
    failed = client.get('/?card=' + partner)
    assert failed.context['has_snapshot'] and failed.context['any_attention']
    assert 'Partner sync failed; snapshot retained.' in failed.text


def test_reveal_explicit_password_reauth_escaped_and_no_persisted_reveal(household, caplog):
    client, store, _, _ = household
    secret = Credentials('<card&number-123456>', '<pin&private>')
    store.set_credentials('paloalto', secret)
    result = post(household, '/settings/cards/paloalto/reveal', dashboard_password=PASSWORD)
    assert result.status_code == 200
    assert escape(secret.card_number) in result.text and escape(secret.pin) in result.text
    assert secret.card_number not in result.text and secret.pin not in result.text
    assert 'Back to Settings' in result.text and 'href="/settings"' in result.text
    assert result.headers['cache-control'] == 'no-store'
    assert result.headers['referrer-policy'] == 'same-origin'
    assert "script-src 'none'" in result.headers['content-security-policy']
    assert "form-action 'self'" in result.headers['content-security-policy']
    assert '<script' not in result.text
    for path in ('/settings', '/', '/api/status', '/api/items'):
        assert_secret_free(client.get(path), secret.card_number, secret.pin)
    assert secret.card_number not in caplog.text and secret.pin not in caplog.text
    assert PASSWORD not in caplog.text


def test_wrong_reveal_password_no_credential_access(household, monkeypatch):
    client, store, _, _ = household
    seed(household)
    monkeypatch.setattr(store, 'get_card_credentials', lambda *_: pytest.fail('No credential read before reauth'))
    response = post(household, '/settings/cards/paloalto/reveal', dashboard_password='wrong-private-password')
    assert response.status_code == 401
    assert 'Reauthentication failed' in response.text
    assert_secret_free(response, 'wrong-private-password')
    assert client.get('/settings/cards/paloalto/reveal').status_code in (404, 405)
    assert client.get('/settings/cards/paloalto/reveal?dashboard_password=not-a-post').status_code in (404, 405)


def test_reveal_csrf_origin_and_fields_checked_before_password(household, monkeypatch):
    client, store, csrf, _ = household
    seed(household)
    monkeypatch.setattr(store, 'verify_admin_password', lambda *_: pytest.fail('Must check CSRF before password'))
    path = '/settings/cards/paloalto/reveal'
    for origin in (None, 'null', 'https://attacker.invalid'):
        response = client.post(path, data={'csrf_token': csrf, 'dashboard_password': PASSWORD},
                               headers={'origin': origin} if origin else {})
        assert response.status_code == 403
        assert_secret_free(response, PASSWORD)
    assert client.post(path, data={'csrf_token': 'bad', 'dashboard_password': PASSWORD}, headers=ORIGIN).status_code == 403
    assert post(household, path, dashboard_password=PASSWORD, unexpected='private-input').status_code == 400
    assert post(household, path).status_code == 400
    assert post(household, path+'?dashboard_password=private-input', dashboard_password=PASSWORD).status_code == 400
    assert client.post(path, content=urlencode([('csrf_token', csrf), ('dashboard_password', PASSWORD),
                                                ('dashboard_password', PASSWORD)]),
                       headers={**ORIGIN, 'content-type': 'application/x-www-form-urlencoded'}).status_code == 400
    client.cookies.clear()
    assert post(household, path, dashboard_password=PASSWORD).status_code == 401


def test_reveal_ip_rate_limit_before_password(household, monkeypatch):
    _, store, _, _ = household
    calls = []
    monkeypatch.setattr(store, 'verify_admin_password', lambda *_: calls.append(True) or False)
    for _ in range(5):
        assert post(household, '/settings/cards/paloalto/reveal', dashboard_password='wrong').status_code == 401
    blocked = post(household, '/settings/cards/paloalto/reveal', dashboard_password=PASSWORD)
    assert blocked.status_code == 429 and len(calls) == 5
    assert_secret_free(blocked, PASSWORD)


def test_reveal_global_rate_limit_is_fixed_and_before_verification(household, monkeypatch):
    _, store, _, _ = household
    original = store.rate_limit
    seen = []

    def rate(key, limit, seconds):
        seen.append((key, limit, seconds))
        return False if key == 'reveal:global' else original(key, limit, seconds)

    monkeypatch.setattr(store, 'rate_limit', rate)
    monkeypatch.setattr(store, 'verify_admin_password', lambda *_: pytest.fail('Rate limit before verification'))
    assert post(household, '/settings/cards/paloalto/reveal', dashboard_password=PASSWORD).status_code == 429
    assert ('reveal:global', 20, 60) in seen


@pytest.mark.parametrize('password', ['', 'x'*1025])
def test_reveal_password_bounds(household, monkeypatch, password):
    _, store, _, _ = household
    monkeypatch.setattr(store, 'verify_admin_password', lambda *_: pytest.fail('Reject bounds before hashing'))
    response = post(household, '/settings/cards/paloalto/reveal', dashboard_password=password)
    assert response.status_code == 401
    assert 'x'*100 not in response.text


@pytest.mark.parametrize('path,fields', [
    ('/settings/libraries/paloalto/cards', {'label': 'Partner', 'card_number': 'private-number', 'pin': 'private-pin'}),
    ('/settings/cards/paloalto', {'label': 'My updated card', 'enabled': 'true'}),
    ('/settings/cards/paloalto/credentials', {'card_number': 'private-number', 'pin': 'private-pin'}),
])
def test_card_write_guards_auth_csrf_exact_origin_strict_fields(household, path, fields):
    client, store, csrf, _ = household
    before = store.card_management()
    assert client.post(path, data=fields, headers=ORIGIN).status_code == 403
    assert client.post(path, data={**fields, 'csrf_token': 'bad'}, headers=ORIGIN).status_code == 403
    for origin in (None, 'null', 'https://evil.invalid'):
        assert client.post(path, data={**fields, 'csrf_token': csrf},
                           headers={'origin': origin} if origin else {}).status_code == 403
    assert post(household, path, **fields, unexpected='private-input').status_code == 400
    missing = dict(fields)
    missing.pop(next(iter(fields)))
    assert post(household, path, **missing).status_code == 400
    assert client.post(path, json={**fields, 'csrf_token': csrf}, headers=ORIGIN).status_code == 415
    client.cookies.clear()
    assert post(household, path, **fields).status_code == 401
    assert store.card_management() == before


@pytest.mark.parametrize('card', ['missing', 'card_'+'A'*32, 'card_'+'a'*31, 'card_'+'f'*32])
def test_unknown_card_writes_fail_without_normalization(household, card):
    _, store, _, _ = household
    before = store.card_management()
    assert post(household, '/settings/cards/'+card, label='Updated', enabled='true').status_code == 400
    assert post(household, '/settings/cards/'+card+'/credentials', card_number='private-number', pin='private-pin').status_code == 400
    assert store.card_management() == before


@pytest.mark.parametrize('method,path,fields', [
    ('add_card', '/settings/libraries/paloalto/cards', {'label': 'Partner', 'card_number': 'number', 'pin': 'pin'}),
    ('update_card', '/settings/cards/paloalto', {'label': 'Renamed', 'enabled': 'false'}),
    ('set_card_credentials', '/settings/cards/paloalto/credentials', {'card_number': 'number', 'pin': 'pin'}),
])
def test_card_write_busy_is_safe_conflict(household, monkeypatch, method, path, fields):
    _, store, _, _ = household
    seed(household)
    before_cards = store.card_management()
    before_items = store.items('paloalto')
    before_credentials = store.get_card_credentials('paloalto')

    def busy(*_, **__):
        raise SyncBusy('sensitive upstream input')

    with monkeypatch.context() as mocked:
        mocked.setattr(store, method, busy)
        response = post(household, path, **fields)
    assert response.status_code == 409
    assert 'sensitive upstream input' not in response.text
    with sync_lock(store):
        response = post(household, path, **fields)
    assert response.status_code == 409
    assert store.card_management() == before_cards
    assert store.items('paloalto') == before_items
    assert store.get_card_credentials('paloalto') == before_credentials


def test_settings_refresh_returns_to_settings_and_retains_per_card_uncertainty(household):
    client, store, _, calls = household
    partner = seed(household)
    response = post(household, '/refresh?return_to=settings')
    assert response.status_code == 303 and response.headers['location'] == '/settings?refreshed=1'
    assert sorted(calls) == sorted([('paloalto', PRIMARY.card_number), ('paloalto', PARTNER.card_number)])
    assert all(c['last_success'] for c in store.cards('paloalto') if c['card_id'] in ('paloalto', partner))
    page = client.get(response.headers['location'])
    assert 'Check each card' in page.text and 'some cards may need attention' in page.text
    assert_secret_free(page)
    assert post(household, '/refresh').headers['location'] == '/?refreshed=1'


@pytest.mark.parametrize('query', ['return_to=', 'return_to=https%3A%2F%2Fevil.invalid',
                                  'return_to=%2Fsettings', 'return_to=%2F%2Fevil.invalid',
                                  'return_to=settings&return_to=settings', 'return_to=Settings',
                                  'return_to=settings%0d%0aLocation%3Aevil'])
def test_refresh_return_selector_rejected_before_sync(household, monkeypatch, query):
    client, _, _, calls = household
    response = post(household, '/refresh?'+query)
    assert response.status_code == 400
    assert calls == []
    assert 'location' not in response.headers
    assert 'evil.invalid' not in response.text


def test_settings_refresh_security_rate_limit_and_invalid_fields(household, monkeypatch):
    client, _, csrf, _ = household
    sync_calls = []
    monkeypatch.setattr(client.app.state.sync_service, 'sync', lambda: sync_calls.append(True))
    path = '/refresh?return_to=settings'
    assert client.post(path, data={'csrf_token': 'bad'}, headers=ORIGIN).status_code == 403
    assert client.post(path, data={'csrf_token': csrf}, headers={'origin': 'null'}).status_code == 403
    assert post(household, path, return_to='settings').status_code == 400
    assert sync_calls == []
    for _ in range(5):
        assert post(household, path).status_code == 303
    assert post(household, path).status_code == 429
    assert len(sync_calls) == 5


def test_unclassified_other_warning_scoped_to_filters_and_no_calendar_metadata(household):
    client, store, _, _ = household
    partner = seed(household)
    # Exercise the real DTO -> persistence -> UI path. Even a recognized format
    # label must not override an explicitly unclassified material scope.
    store.save_card_snapshot(partner, Snapshot(tuple(
        replace(item, material_scope='unclassified') for item in snapshot().items)))
    for view in ('list', 'grid'):
        page = client.get('/', params={'view': view, 'media': 'other', 'card': partner})
        assert page.status_code == 200
        assert page.context['has_unclassified']
        assert 'Some items have an unverified material format' in page.text
        assert 'Format not verified' in page.text and 'Identical title' in page.text
        assert 'Library activity · Your libraries, together' in page.text
        assert 'Physical media ·' not in page.text
    api = client.get('/api/items', params={'card': partner, 'media': 'other'})
    assert len(api.json()['items']) == 2
    assert all(i['material_scope'] == 'unclassified' for i in api.json()['items'])
    assert not client.get('/?card=paloalto').context['has_unclassified']
    assert not client.get('/?media=video').context['has_unclassified']
    calendar = client.get('/calendar', params={'card': partner, 'media': 'other', 'month': '2026-11'})
    assert calendar.status_code == 200 and calendar.context['has_unclassified']
    assert 'Some items have an unverified material format' in calendar.text
    assert '<span class="badge warn">Format not verified</span>' not in calendar.text
    assert '<span class="subline">Card:' not in calendar.text
    assert_secret_free(calendar)


def test_unclassified_warning_follows_selected_collection_tab(household):
    client, store, _, _ = household
    partner = seed(household)
    loan, hold = snapshot().items
    store.save_card_snapshot(partner, Snapshot((loan, replace(hold, material_scope='unclassified'))))
    loans = client.get('/', params={'card': partner})
    holds = client.get('/', params={'card': partner, 'tab': 'holds'})
    assert not loans.context['has_unclassified']
    assert 'Some items have an unverified material format' not in loans.text
    assert holds.context['has_unclassified']
    assert 'Some items have an unverified material format' in holds.text


def test_settings_groups_from_one_management_snapshot(household, monkeypatch):
    client, store, _, _ = household
    partner = seed(household)
    original = store.card_management
    calls = []

    def read_then_register():
        result = original()
        calls.append(True)
        store.add_library('Concurrent library', 'https://seattle.bibliocommons.com')
        return result

    monkeypatch.setattr(store, 'card_management', read_then_register)
    monkeypatch.setattr(store, 'cards', lambda *args, **kwargs: pytest.fail('Unexpected card reread'))
    response = client.get('/settings')
    assert response.status_code == 200 and calls == [True]
    assert 'Concurrent library' not in response.text
    assert partner in {card['card_id'] for card in response.context['card_groups']['paloalto']}


def test_owner_label_escaped_in_list_grid_filter_and_status(household):
    client, store, _, _ = household
    partner = seed(household)
    label = '<script>alert(&danger)</script>'
    assert post(household, '/settings/cards/'+partner, label=label, enabled='true').status_code == 303
    for view in ('list', 'grid'):
        page = client.get('/', params={'view': view})
        assert label not in page.text
        assert 'Card: &lt;script&gt;alert(&amp;danger)&lt;/script&gt;' in page.text
        assert '&lt;script&gt;alert(&amp;danger)&lt;/script&gt;</option>' in page.text
    assert store.get_card_credentials(partner) == PARTNER


def test_reveal_only_requested_paused_card_not_siblings(household):
    client, store, _, _ = household
    partner = seed(household)
    store.update_card(partner, 'Partner paused', False)
    result = post(household, '/settings/cards/'+partner+'/reveal', dashboard_password=PASSWORD)
    assert result.status_code == 200
    assert PARTNER.card_number in result.text and PARTNER.pin in result.text
    assert PRIMARY.card_number not in result.text and PRIMARY.pin not in result.text
    assert PASSWORD not in result.text
    assert_secret_free(client.get('/settings'))


def test_reveal_missing_credentials_and_unknown_cards_are_safe(household):
    _, store, _, _ = household
    before = store.card_management()
    result = post(household, '/settings/cards/paloalto/reveal', dashboard_password=PASSWORD)
    assert result.status_code == 400 and 'Saved credentials are not available' in result.text
    result = post(household, '/settings/cards/card_'+('f'*32)+'/reveal', dashboard_password=PASSWORD)
    assert result.status_code == 400 and 'Unsupported card' in result.text
    assert_secret_free(result, PASSWORD)
    assert store.card_management() == before


@pytest.mark.parametrize('enabled', ['True', 'yes', '1', 'false ', ''])
def test_card_metadata_enabled_literal_and_no_credential_field(household, enabled):
    _, store, _, _ = household
    seed(household)
    before = store.card_management()
    result = post(household, '/settings/cards/paloalto', label='Renamed', enabled=enabled)
    assert result.status_code == 400
    assert store.card_management() == before


def test_credential_reads_require_auth_and_csrf_first(household, monkeypatch):
    client, store, _, _ = household
    seed(household)
    monkeypatch.setattr(store, 'get_card_credentials', lambda *_: pytest.fail('CSRF before saved credential access'))
    for path in ('/settings/paloalto', '/settings/cards/paloalto/credentials'):
        response = client.post(path, data={'csrf_token': 'bad', 'card_number': '', 'pin': 'private-update'}, headers=ORIGIN)
        assert response.status_code == 403 and 'private-update' not in response.text
        response = post(household, path, card_number='', pin='')
        assert response.status_code == 400


def test_mountain_view_banner_removed_but_real_warnings_remain(household, monkeypatch):
    import httpx
    from hub import vega
    from hub.sync import SyncService
    from test_vega import SyntheticFlow

    client, store, _, _ = household
    store.add_library('Mountain View', vega.CATALOG)
    store.set_credentials('mountainview', Credentials('synthetic-card', 'synthetic-pin'))

    def check_no_banner():
        page = client.get('/settings')
        assert page.status_code == 200
        assert 'Experimental Mountain View support.' not in page.text
        assert 'Experimental support · live account compatibility' not in page.text
        assert 'A successful authenticated snapshot is available; compatibility may change with the catalog.' not in page.text
        assert 'Live account access is unverified; no successful authenticated sync yet.' not in page.text
        return page

    assert 'Credentials saved · Authentication not verified' in check_no_banner().text
    real_fetch = vega.fetch
    flow = SyntheticFlow()
    monkeypatch.setattr(vega, 'fetch', lambda card, pin, **kwargs:
                        real_fetch(card, pin, transport=httpx.MockTransport(flow), **kwargs))
    assert SyncService(store).sync('mountainview')['mountainview']['ok']
    assert next(s for s in store.status() if s['library_id'] == 'mountainview')['last_success']
    assert 'Snapshot up to date' in check_no_banner().text

    flow = SyntheticFlow('holds-fail')
    result = SyncService(store).sync('mountainview')['mountainview']
    assert not result['ok']
    assert 'Stale · Showing this card’s saved snapshot' in check_no_banner().text
    dashboard = client.get('/')
    assert 'Account information may be incomplete or out of date' in dashboard.text
    assert 'Stale · showing saved snapshot' in dashboard.text

    store.save_snapshot('mountainview', Snapshot((LibraryItem(
        'loan', 'Synthetic unknown format', 'Checked out', item_id='unknown',
        material_scope='unclassified'),)))
    dashboard = client.get('/')
    assert 'Some items have an unverified material format' in dashboard.text
    client.cookies.clear()
    assert client.get('/settings').status_code in (302, 303, 307)

