"""Reproducible Sales overlay and private-route tests; no public requests."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html import unescape
import re
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

from hub import sale_discovery
from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.sale_sources import read_listings
from hub.sales import build_sales, google_calendar_url
from hub.store import Store

NOW = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)
DAY = '2026-12-12'
ORGANIZER = 'https://www.fopal.org/book-sale-info'
ORGANIZER_ANNOUNCEMENT = 'https://www.fopal.org/december-book-sale'
SOCIAL_PROFILE = 'https://www.facebook.com/fopal.org'
SOCIAL_POST = SOCIAL_PROFILE + '/posts/123'
FEED = 'https://sjpl.bibliocommons.com/events/' + 'a' * 24
SJPL_ORGANIZER = 'https://www.sjpl.org/friends/'
SJPL_ANNOUNCEMENT = 'https://www.sjpl.org/friends/december-book-sale'
SJPL_SOCIAL_PROFILE = 'https://www.facebook.com/sanjoselibrary/'
SJPL_SOCIAL_POST = SJPL_SOCIAL_PROFILE + 'posts/123'


def event(title='Neighborhood Book Sale', day=DAY, source_url=FEED, **fields):
    return {'title': title, 'sessions': [{'date': day}], 'source_url': source_url, **fields}


def record(title='Neighborhood Book Sale', library_id='sjpl', kind='organizer',
           source_url=None, **fields):
    if library_id == 'sjpl':
        profile, default = SJPL_SOCIAL_PROFILE, SJPL_ANNOUNCEMENT
    elif library_id == 'mountainview':
        profile, default = 'https://www.instagram.com/mv_library_friends/', 'https://mvlibraryfriends.org/book-sales/'
    else:
        profile, default = SOCIAL_PROFILE, ORGANIZER_ANNOUNCEMENT
    return {
        **event(title, source_url=source_url or default, **fields), 'library_id': library_id,
        'source_kind': kind, 'observed_at': NOW.isoformat(),
        **({'profile_url': profile} if kind == 'social' else {}),
    }


def patch_discovery(monkeypatch, records, *, status='checked', checked_at=NOW, library='sjpl'):
    snapshot = {'version': 1, 'checked_at': checked_at.isoformat(), 'records': records,
                'coverage': {library: {'status': status,
                                       'sources': [{'url': SJPL_ORGANIZER if library == 'sjpl' else ORGANIZER,
                                                    'status': status}]}}}
    monkeypatch.setattr(sale_discovery, 'read_discovery', lambda _directory: snapshot)
    return sale_discovery, snapshot


def patch_feed(monkeypatch, *events, checked_at=None, library='sjpl'):
    cache = {library: {'status': 'ok', 'checked_at': (checked_at or NOW).isoformat(),
                       'events': list(events)}}
    monkeypatch.setattr('hub.sale_sources.read_cache', lambda _directory: cache)
    return cache


def model(listings, *libraries, now=NOW):
    return build_sales([{'library_id': lib, 'name': 'Private alias', 'enabled': True}
                        for lib in libraries], listings, now.date(), now=now)


def test_exact_title_overlap_enriches_without_replacing_feed_or_mutating_inputs(monkeypatch, tmp_path):
    base = event(prices='Official $1', sessions=[{'date': DAY, 'start': '10:00', 'end': '14:00'}])
    bases = patch_feed(monkeypatch, base)
    overlay = record('  Neighborhood   BOOK sale ', prices='Organizer $2', inventory=['DVDs'],
                     preview='Members enter at 9', video=True, location='Newly listed hall',
                     sessions=[{'date': DAY, 'start': '09:00', 'end': '13:00'}])
    _, discovery = patch_discovery(monkeypatch, [overlay])
    baseline, input_before = read_listings(tmp_path, include_discovery=False), deepcopy((bases, discovery))

    listings = read_listings(tmp_path)
    assert (bases, discovery) == input_before
    assert read_listings(tmp_path, include_discovery=False) == baseline
    assert 'discovery' not in baseline['sjpl']
    assert baseline['sjpl']['events'] == [base]
    [matched] = model(listings, 'sjpl')['events']
    assert matched['title'] == base['title']
    assert matched['prices'] == 'Official $1'
    assert matched['inventory'] == ['DVDs'] and matched['video'] is True
    assert matched['preview'] == 'Members enter at 9'
    assert matched['source_url'] == FEED
    assert matched['sessions'][0]['start'] == '10:00'
    assert matched['location'] == 'Newly listed hall'
    assert list(parse_qs(urlsplit(matched['calendar_url']).query)) == ['action', 'text', 'dates', 'stz', 'etz']


def test_title_match_is_scoped_strict_and_discovery_dedup_prefers_organizer(monkeypatch, tmp_path):
    patch_feed(monkeypatch, event())
    records = [
        record('Neighborhood Book Sale - annex', kind='social', source_url=SJPL_SOCIAL_POST),
        record('Neighborhood Book Sale', day='2026-12-20'),
        record('Neighborhood Book Sale', library_id='paloalto'),
        record('Independent Sale', prices='Social $4', kind='social', source_url=SJPL_SOCIAL_POST),
        record('Independent Sale', prices='Organizer $1'),
    ]
    outcomes = []
    for rows in (records, list(reversed(records))):
        patch_discovery(monkeypatch, rows)
        result = model(read_listings(tmp_path), 'sjpl', 'paloalto')
        outcomes.append(result)
    assert outcomes[0] == outcomes[1]
    events = outcomes[0]['events']
    independent, = [sale for sale in events if sale['title'] == 'Independent Sale']
    assert independent['prices'] == 'Organizer $1'
    assert independent['source_url'] == SJPL_ANNOUNCEMENT
    assert [(sale['library_id'], sale['start_date']) for sale in events
            if sale['title'] == 'Neighborhood Book Sale'] == [
                ('sjpl', DAY), ('paloalto', DAY), ('sjpl', '2026-12-20')]
    assert any(sale['title'] == 'Neighborhood Book Sale - annex' for sale in events)


def test_only_unambiguous_recent_exact_organizer_cancellation_applies(monkeypatch, tmp_path):
    base = event()
    patch_feed(monkeypatch, base)
    producer, snapshot = patch_discovery(monkeypatch, [])
    key = producer.match_key('sjpl', base)
    official = record('Organizers renamed the sale', match_key=key, cancelled=True)
    for cancellation in (
        record(cancelled=True),
        record(match_key=key, cancelled=True, kind='social', source_url=SJPL_SOCIAL_POST),
        record(match_key='wrong-key', cancelled=True),
    ):
        snapshot['records'] = [cancellation]
        active, = model(read_listings(tmp_path), 'sjpl')['events']
        assert not active.get('cancelled') and active['calendar_url']
    snapshot['records'] = [official]
    cancelled, = model(read_listings(tmp_path), 'sjpl')['events']
    assert cancelled['cancelled'] is True
    assert cancelled['calendar_url'] is None and all(s['calendar_url'] is None for s in cancelled['sessions'])
    assert google_calendar_url(cancelled) is None
    patch_feed(monkeypatch, base, checked_at=NOW + timedelta(minutes=1))
    active, = model(read_listings(tmp_path), 'sjpl', now=NOW + timedelta(minutes=1))['events']
    assert not active.get('cancelled') and active['calendar_url']


def test_exact_key_can_join_a_renamed_notice_but_ambiguous_overlap_is_not_enriched(monkeypatch, tmp_path):
    first = event(location='First room')
    second = event(location='Second room', source_url=FEED[:-1] + 'b')
    patch_feed(monkeypatch, first, second)
    producer, snapshot = patch_discovery(monkeypatch, [record(prices='$3')])
    assert all(sale['prices'] is None for sale in model(read_listings(tmp_path), 'sjpl')['events'])
    snapshot['records'] = [record('Different event title in notice', prices='$5',
                                  match_key=producer.match_key('sjpl', first))]
    assert [(sale['location'], sale['prices']) for sale in model(read_listings(tmp_path), 'sjpl')['events']] == [
        ('First room', '$5'), ('Second room', None)]


def test_organizer_hours_fill_only_existing_date_only_slots_and_only_while_current(monkeypatch, tmp_path):
    patch_feed(monkeypatch, event(location='Library hall'))
    notice = record(location='Library hall', sessions=[
        {'date': DAY, 'start': '09:00', 'end': '10:00', 'preview': True, 'label': 'Member preview'},
        {'date': DAY, 'start': '10:00', 'end': '14:00'},
        {'date': '2026-12-13', 'start': '12:00', 'end': '16:00'},
    ])
    producer, snapshot = patch_discovery(monkeypatch, [notice])
    [sale] = model(read_listings(tmp_path), 'sjpl')['events']
    assert [(session['date'], session['start'], session['preview']) for session in sale['sessions']] == [
        (DAY, '09:00', True), (DAY, '10:00', False)]
    assert sale['sessions'][0]['discovery_hours']
    assert 'Member+preview' in sale['sessions'][0]['calendar_url']

    notice['observed_at'] = (NOW - timedelta(days=9)).isoformat()
    notice['prices'] = 'Old price'
    notice['video'] = True
    [old] = model(read_listings(tmp_path), 'sjpl')['events']
    assert old['prices'] is None and old['video'] is False
    assert old['sessions'][0]['start'] is None
    assert old['additional_sources'][0]['stale']

    def deny_read(_directory):
        raise AssertionError('Base-only listings must not read the discovery snapshot')

    monkeypatch.setattr(producer, 'read_discovery', deny_read)
    assert read_listings(tmp_path, include_discovery=False)['sjpl']['events'][0]['sessions'] == [{'date': DAY}]


def test_real_snapshot_adds_only_keyed_adjacent_organizer_preview_and_retains_base_notes(monkeypatch, tmp_path):
    saturday = {'date': DAY, 'start': '10:00', 'end': '14:00'}
    sunday = {'date': '2026-12-13', 'start': '11:00', 'end': '15:00'}
    base = event(notes='Base payment details', location='Public sale hall', prices='Base $2', sessions=[saturday, sunday])
    patch_feed(monkeypatch, base)
    key = sale_discovery.match_key('sjpl', base)
    friday = {'date': '2026-12-11', 'start': '17:00', 'end': '19:00', 'preview': True, 'label': 'Members only'}
    unconfirmed = {'date': '2026-12-10', 'start': '17:00', 'end': '19:00', 'preview': True}
    notice = record(match_key=key, notes='Membership is $10 and shoppers can use book bucks.', location='Preview hall',
                    prices='Other $5', sessions=[unconfirmed, friday, {**saturday, 'start': '11:00'}])
    coverage = {library: {'status': 'unavailable', 'sources': []} for library in sale_discovery.LIBRARY_IDS}
    coverage['sjpl'] = {'status': 'partial', 'sources': [{'url': SJPL_ANNOUNCEMENT, 'status': 'checked'}]}
    sale_discovery.publish(tmp_path, {'version': 1, 'coverage': coverage,
                                    'records': [{k: v for k, v in notice.items() if k != 'observed_at'}]}, now=NOW)
    [sale] = model(read_listings(tmp_path), 'sjpl')['events']
    assert [(slot['date'], slot['start'], slot['preview']) for slot in sale['sessions']] == [
        ('2026-12-11', '17:00', True), (DAY, '10:00', False), ('2026-12-13', '11:00', False)]
    assert sale['prices'] == 'Base $2' and sale['notes'] == 'Base payment details'
    assert sale['location'] == 'Public sale hall' and sale['calendar_url'] is None
    assert {'label': 'Other details', 'value': notice['notes']} in sale['additional_sources'][0]['details']
    preview_calendar = parse_qs(urlsplit(sale['sessions'][0]['calendar_url']).query)
    assert preview_calendar['text'][0].endswith(' — Members only') and preview_calendar['location'] == ['Preview hall']

    cancellation = {'library_id': 'sjpl', 'title': 'Neighborhood Book Sale', 'source_kind': 'organizer',
                    'source_url': SJPL_ANNOUNCEMENT, 'match_key': key, 'cancelled': True}
    cancelled_at = NOW + timedelta(minutes=1)
    sale_discovery.publish(tmp_path, {'version': 1, 'coverage': coverage, 'records': [cancellation]}, now=cancelled_at)
    [cancelled] = model(read_listings(tmp_path), 'sjpl', now=cancelled_at)['events']
    assert cancelled['cancelled'] is True and cancelled['calendar_url'] is None


def test_keyed_detailless_stale_target_is_not_promoted_and_unkeyed_preview_does_not_extend_dates(monkeypatch, tmp_path):
    base = event(sessions=[{'date': DAY, 'start': '10:00', 'end': '14:00'}])
    patch_feed(monkeypatch, base)
    friday = {'date': '2026-12-11', 'start': '17:00', 'end': '19:00', 'preview': True}
    unattached = record('Different Book Sale', match_key='a' * 20, sessions=[friday])
    patch_only = record(match_key=sale_discovery.match_key('sjpl', base), prices='No sessions required')
    del patch_only['sessions']
    patch_discovery(monkeypatch, [unattached, patch_only, record(sessions=[friday, {'date': DAY}])])
    [sale] = model(read_listings(tmp_path), 'sjpl')['events']
    assert sale['prices'] == 'No sessions required'
    assert [slot['date'] for slot in sale['sessions']] == [DAY]


@pytest.mark.parametrize(('status', 'age', 'display'), [
    ('checked', timedelta(days=8), 'checked'),
    ('checked', timedelta(days=8, seconds=1), 'stale'),
    ('partial', timedelta(days=1), 'partial'),
    ('unavailable', timedelta(days=1), 'unavailable'),
])
def test_coverage_does_not_override_feed_or_curated_status(monkeypatch, tmp_path, status, age, display):
    patch_feed(monkeypatch, event())
    patch_discovery(monkeypatch, [], status=status, checked_at=NOW - age)
    result = model(read_listings(tmp_path), 'sjpl', 'paloalto')
    feed, manual = result['networks']
    assert feed['status'] == 'ok' and feed['discovery']['status'] == display
    assert manual['status'] == 'manual' and manual.get('discovery') is None


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def test_private_route_renders_sources_and_escapes_notes_without_discovery_leak(monkeypatch, tmp_path):
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-sales-test-password')
    store.update_library('paloalto', 'Private account nickname', True)
    token, _ = store.new_session(authenticated=True)
    monkeypatch.setattr('hub.app.datetime', Clock)
    patch_feed(monkeypatch, event('Local Friends Book Sale', notes='Cash accepted.',
                                  location='Public library hall'), library='paloalto')
    main = record('Local Friends Book Sale', library_id='paloalto', notes='<b>Source note</b>', prices='Discs $1')
    social = record('Local Friends Book Sale', library_id='paloalto', kind='social', source_url=SOCIAL_POST)
    stale = record('Previously seen book sale', library_id='paloalto', source_url=ORGANIZER,
                   location='Older announcement location')
    stale['observed_at'] = (NOW - timedelta(days=9)).isoformat()
    hidden = record('Disabled network book sale', library_id='mountainview')
    patch_discovery(monkeypatch, [main, social, stale, hidden], library='paloalto')

    def no_network(*_args, **_kwargs):
        raise AssertionError('The private request must not contact public sources')

    monkeypatch.setattr(httpx.Client, 'stream', no_network)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', no_network)
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False), store=store)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        denied = client.get('/sales')
        client.cookies.set(COOKIE, token)
        response = client.get('/sales')
    assert (denied.status_code, denied.headers['location']) == (303, '/login')
    assert 'Local Friends Book Sale' not in denied.text
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    html = response.text
    assert 'Disabled network book sale' not in html
    assert '&lt;b&gt;Source note&lt;/b&gt;' in html and '<b>Source note</b>' not in html
    assert 'Cash accepted.' in html and 'Discs $1' in html
    assert 'Official organizer' in html and 'Public social' in html
    assert 'Organizer discovery checked' in html and 'Previously seen book sale' in html
    links = [unescape(link) for link in re.findall(
        r'<a class="sales-action" href="([^"]+)" target="_blank" rel="noopener noreferrer">', html)]
    assert all(url in links for url in (FEED, ORGANIZER, ORGANIZER_ANNOUNCEMENT, SOCIAL_POST, SOCIAL_PROFILE))
    calendar = [parse_qs(urlsplit(link).query) for link in links if 'calendar.google.com' in link]
    local, = [query for query in calendar if query['text'] == ['Local Friends Book Sale']]
    assert local == {'action': ['TEMPLATE'], 'text': ['Local Friends Book Sale'], 'dates': ['20261212/20261213'],
                     'location': ['Public library hall']}
    assert all(not any(value in link for value in (token, 'Private+account+nickname', 'fopal.org',
                                                  'facebook.com', 'Previously+seen'))
               for link in links if 'calendar.google.com' in link)
