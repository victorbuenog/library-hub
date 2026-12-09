"""Public sales ingestion regression tests; these never use the loan database."""
from datetime import date, datetime
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from hub import sale_sources as sources

START = date(2026, 12, 3)
END = date(2027, 2, 3)
EID = '1' * 24
CONFIG = {'source_url': 'https://fotsvl.org/book-sales/',
          'defaults': {'video': True, 'prices': 'Disc prices not posted.'}}


def bc_response(url, *, cancelled=False, corrupt=False):
    query = {k: values[0] for k, values in parse_qs(urlsplit(url).query).items()}
    query['page'] = int(query['page'])
    raw = {'app': {'libraryDomain': urlsplit(url).hostname.split('.')[0]},
           'events': {'eventsSearch': {'isFetching': False, 'query': query,
                                      'pagination': {'count': 2 if corrupt else 1, 'page': query['page'], 'pages': 1, 'limit': 20},
                                      'results': [EID]}},
           'entities': {'locations': {'01': {'name': 'Test branch', 'address': {'number': '5', 'street': 'Main St'}}},
                        'events': {EID: {'id': EID,
                                         'indexStart': '2026-12-12T18:00:00Z', 'indexEnd': '2026-12-12T23:00:00Z',
                                         'definition': {'title': 'Neighborhood Book & Film Sale', 'branchLocationId': '01',
                                                        'isCancelled': cancelled,
                                                        'description': '&lt;p&gt;Browse books and Blu-rays.&lt;/p&gt;&lt;p&gt;Discs $1 each.&lt;/p&gt;'}}}}}
    return f'<script type="application/json" data-iso-key="_0">{json.dumps(raw)}</script>'


def ics(status='CONFIRMED'):
    return '\r\n'.join(('BEGIN:VCALENDAR', 'BEGIN:VEVENT', 'DTSTART:20261212T180000Z',
                       'DTEND:20261212T230000Z', 'SUMMARY:One-Day Holiday Book Sale',
                       'LOCATION:Sunnyvale Public Library\\, CA', 'STATUS:' + status,
                       'END:VEVENT', 'END:VCALENDAR', ''))


def test_bc_real_shape_and_safety_checks():
    [event] = sources.load_bc('sjpl', START, END, bc_response)
    assert event['inventory'] == 'Browse books and Blu-rays.'
    assert event['prices'] == 'Discs $1 each.'
    assert event['video'] is True
    assert event['sessions'] == [{'date': '2026-12-12', 'start': '10:00', 'end': '15:00', 'label': None}]
    assert event['location'] == 'Test branch, 5 Main St'
    assert event['source_url'] == 'https://sjpl.bibliocommons.com/events/' + EID
    assert not sources.load_bc('sjpl', START, END, lambda url: bc_response(url, cancelled=True))
    with pytest.raises(ValueError, match='Incomplete'):
        sources.load_bc('sjpl', START, END, lambda url: bc_response(url, corrupt=True))
    with pytest.raises(ValueError, match='Missing event data'):
        sources.load_bc('sjpl', START, END, lambda _: '<p>Please log in</p>')


def test_sunnyvale_public_holiday_has_preview_and_exact_local_time():
    [event] = sources.load_sunnyvale(ics(), START, END, CONFIG)
    assert event['location'] == 'Sunnyvale Public Library, CA'
    assert [(s['start'], s['end'], bool(s.get('preview'))) for s in event['sessions']] == [
        ('09:00', '10:00', True), ('10:00', '15:00', False),
    ]
    assert sources.load_sunnyvale(ics('CANCELLED'), START, END, CONFIG) == []
    with pytest.raises(ValueError, match='Invalid Sunnyvale'):
        sources.load_sunnyvale('challenge', START, END, CONFIG)


def test_last_good_data_survives_public_failure(tmp_path):
    def fetch(url):
        return ics() if 'calendar.google.com' in url else bc_response(url)

    now = datetime(2026, 12, 3, 21, tzinfo=sources.LA)
    assert sources.refresh(tmp_path, now=now, fetch=fetch) == {
        'sjpl': ('ok', 1), 'sccl': ('ok', 1), 'sunnyvale': ('ok', 1)}
    old = sources.read_cache(tmp_path)
    def unavailable(_):
        raise OSError('example connectivity error')
    result = sources.refresh(tmp_path, now=now, fetch=unavailable)
    assert set(result.values()) == {('stale', 1)}
    assert all(row['events'] == old[key]['events'] and row['checked_at'] == old[key]['checked_at']
               for key, row in sources.read_cache(tmp_path).items())
    assert not (tmp_path/'hub.sqlite3').exists()


@pytest.mark.parametrize(('check', 'expected_end'), [
    ((2026, 12, 3), '2027-02-12'),
    ((2026, 2, 23), '2026-05-04'),  # grace crosses a short month
])
def test_weekly_prefetch_keeps_rolling_window_covered(tmp_path, check, expected_end):
    def fetch(url):
        if 'calendar.google.com' in url:
            return ics()
        query = parse_qs(urlsplit(url).query)
        assert query['endDate'] == [expected_end]
        return bc_response(url)

    now = datetime(*check, 21, tzinfo=sources.LA)
    assert all(status == 'ok' for status, _ in sources.refresh(tmp_path, now=now, fetch=fetch).values())


def test_manual_details_without_live_cache(tmp_path):
    results = sources.read_listings(tmp_path)
    paloalto = results['paloalto']
    assert paloalto['status'] == 'manual'
    assert len(paloalto['events']) == 13
    assert paloalto['events'][6]['preview']
    assert results['mountainview']['status'] in ('unavailable', 'manual')
    assert not results['sjpl']['events']
    assert len(results['sccl']['events']) >= 3
