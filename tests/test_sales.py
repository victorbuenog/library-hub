from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from hub.sales import add_months, build_sales, google_calendar_url


TODAY = date(2026, 1, 31)
LIBRARIES = [
    {'library_id': 'a', 'name': 'Private registry display name', 'enabled': True},
    {'library_id': 'b', 'name': 'Other library', 'enabled': True},
    {'library_id': 'disabled', 'name': 'Disabled library', 'enabled': False},
]


def session(day, **fields):
    return {'date': day, **fields}


def sale(title, *sessions, **fields):
    return {'title': title, 'sessions': list(sessions), **fields}


def listing(*sales, **fields):
    return {
        'status': 'ok', 'checked_at': None, 'source_url': 'https://library.example/sales',
        'events': list(sales), **fields,
    }


def calendar_query(url):
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.netloc) == ('https', 'calendar.google.com')
    query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
    assert query.pop('action') == 'TEMPLATE'
    return query


@pytest.mark.parametrize(('today', 'months', 'expected'), [
    (date(2025, 12, 31), 2, date(2026, 2, 28)),
    (date(2023, 12, 31), 2, date(2024, 2, 29)),
    (date(2026, 7, 31), 2, date(2026, 9, 30)),
    (date(2026, 4, 30), -2, date(2026, 2, 28)),
])
def test_add_months_clamps_at_month_end(today, months, expected):
    assert add_months(today, months) == expected
    if months == 2:
        assert add_months(today) == expected


def test_build_sales_filters_to_announced_days_and_sorts_across_enabled_networks():
    result = build_sales(LIBRARIES, {
        'a': listing(
            sale('On last day', session('2026-03-31'), video=True),
            sale('Sale without confirmed video', session('2026-02-04'), video=False),
            sale('Before', session('2026-01-30')),
            sale('After', session('2026-04-01')),
            sale('Gap crosses the window', session('2026-01-30'), session('2026-04-01')),
            sale('No announced dates'),
        ),
        'b': listing(sale('On first day', session('2026-01-31'))),
        'disabled': listing(sale('Hidden', session('2026-02-01'))),
    }, TODAY)

    assert result['until'] == '2026-03-31'
    assert result['range_label'] == 'Jan 31 – Mar 31, 2026'
    assert [event['title'] for event in result['events']] == [
        'On first day', 'Sale without confirmed video', 'On last day',
    ]
    assert [event['video_label'] for event in result['events']] == [
        'Video unconfirmed', 'Video unconfirmed', 'Video confirmed',
    ]
    assert [(network['library_id'], network['event_count']) for network in result['networks']] == [
        ('a', 2), ('b', 1),
    ]


def test_ongoing_sale_keeps_earlier_sessions_but_omits_their_links():
    result = build_sales(LIBRARIES, {'a': listing(sale(
        'Winter sale', session('2026-02-01'),
        session('2026-01-30', start='17:00', end='19:00', label='Members only', preview=True),
        session('2026-01-31', start='09:00', end='16:00'),
        session('2026-01-31', start='17:00', end='19:00'),
    ))}, TODAY)
    event, = result['events']
    assert event['network_name'] == LIBRARIES[0]['name']
    assert (event['duration_days'], event['session_count']) == (3, 4)
    assert (event['past_session_count'], event['in_window_session_count']) == (1, 3)
    assert event['is_ongoing'] is True
    before, today, evening, tomorrow = event['sessions']
    assert before['is_past'] and not before['is_today']
    assert before['preview'] and before['label'] == 'Members only'
    assert before['calendar_url'] is None
    assert google_calendar_url(event, before) is None
    assert today['is_today'] and not today['is_past']
    assert today['date_label'] == 'Sat, Jan 31, 2026'
    assert today['time_label'] == '9:00 AM – 4:00 PM'
    assert [(s['day_number'], s['day_count']) for s in (before, today, evening, tomorrow)] == [
        (1, 3), (2, 3), (2, 3), (3, 3),
    ]
    assert calendar_query(event['calendar_url'])['dates'] == '20260131/20260202'
    assert calendar_query(today['calendar_url'])['dates'] == '20260131T170000Z/20260201T000000Z'
    assert calendar_query(tomorrow['calendar_url'])['dates'] == '20260201/20260202'


def test_ongoing_events_sort_by_first_in_window_session_not_prior_session():
    result = build_sales(LIBRARIES, {'a': listing(
        sale('Ongoing', session('2026-01-25'), session('2026-02-02')),
        sale('Today', session('2026-01-31')),
    )}, TODAY)
    assert [event['title'] for event in result['events']] == ['Today', 'Ongoing']


def test_sale_at_horizon_has_bounded_links_but_keeps_announced_duration():
    result = build_sales(LIBRARIES, {'a': listing(sale(
        'Spring sale', session('2026-03-30'), session('2026-03-31'), session('2026-04-01'),
    ))}, TODAY)
    event, = result['events']
    assert event['duration_days'] == event['session_count'] == 3
    assert event['in_window_session_count'] == 2
    assert [s['date'] for s in event['sessions']] == ['2026-03-30', '2026-03-31']
    assert calendar_query(event['calendar_url'])['dates'] == '20260330/20260401'
    assert calendar_query(event['sessions'][-1]['calendar_url'])['dates'] == '20260331/20260401'
    assert google_calendar_url(event, session('2026-04-01')) is None


def test_nonconsecutive_sale_only_gets_individual_links():
    raw = sale('Two Saturdays', session('2026-02-07'), session('2026-02-14'))
    event, = build_sales(LIBRARIES, {'a': listing(raw)}, TODAY)['events']
    assert event['duration_days'] == 2
    assert event['calendar_url'] is None
    assert google_calendar_url(raw) is None
    assert [calendar_query(s['calendar_url'])['dates'] for s in event['sessions']] == [
        '20260207/20260208', '20260214/20260215',
    ]


def test_clipping_nonconsecutive_sale_does_not_create_whole_sale_link():
    raw = sale('Sale', session('2026-03-30'), session('2026-03-31'), session('2026-04-04'))
    event, = build_sales(LIBRARIES, {'a': listing(raw)}, TODAY)['events']
    assert event['duration_days'] == 3
    assert event['calendar_url'] is None
    assert all(s['calendar_url'] for s in event['sessions'])


@pytest.mark.parametrize(('day', 'dates'), [
    ('2026-03-07', '20260307T170000Z/20260307T220000Z'),
    ('2026-03-08', '20260308T160000Z/20260308T210000Z'),
    ('2026-11-01', '20261101T170000Z/20261101T220000Z'),
])
def test_timed_links_preserve_la_wall_times_across_dst_and_allow_only_public_fields(day, dates):
    one = session(day, start='09:00', end='14:00', label='Preview & early access')
    raw = sale('Library sale & café', one, location='Hall #2, Los Angeles',
               source_url='https://library.example/event', referrer='https://private.example/dashboard',
               notes='Private notes', network_name='Private network alias', profile_name='Private profile')
    query = calendar_query(google_calendar_url(raw))
    assert query == {
        'text': 'Library sale & café — Preview & early access',
        'dates': dates, 'stz': 'America/Los_Angeles', 'etz': 'America/Los_Angeles',
        'location': 'Hall #2, Los Angeles',
    }
    assert google_calendar_url(raw, one) == google_calendar_url(raw)


def test_network_status_distinguishes_unsupported_unavailable_manual_and_stale():
    libraries = [
        {'library_id': identifier, 'name': identifier, 'enabled': True}
        for identifier in ('unsupported', 'offline', 'manual', 'old', 'boundary', 'week', 'explicit')
    ]
    old = '2026-01-23T10:59:59-08:00'
    now = datetime(2026, 1, 31, 19, tzinfo=timezone.utc)
    known = sale('Known even from an old cache', session('2026-02-02'))
    result = build_sales(libraries, {
        'offline': listing(status='unavailable', note='Check the source'),
        'manual': listing(status='manual', checked_at=old),
        'old': listing(known, checked_at=old),
        'boundary': listing(checked_at='2026-01-23T19:00:00Z'),
        'week': listing(checked_at='2026-01-24T19:00:00Z'),
        'explicit': listing(status='stale'),
    }, TODAY, now=now)
    assert [(n['status'], n['event_count']) for n in result['networks']] == [
        ('unsupported', 0), ('unavailable', 0), ('manual', 0),
        ('stale', 1), ('ok', 0), ('ok', 0), ('stale', 0),
    ]
    assert result['networks'][0]['source_url'] is None
    assert result['networks'][1]['note'] == 'Check the source'
    assert result['networks'][3]['checked_at'] == old


def test_metadata_and_incomplete_hours_stay_explicit_and_invalid_rows_do_not_break_the_view():
    inventory = ['Books', 'Possible Blu-rays']
    event = sale('Book sale',
                 session('2026-02-30'), session('20260201'), None,
                 session('2026-02-02', start='09:00'),
                 session('2026-02-03', start='17:00', end='09:00'),
                 session('2026-02-04', start='9:00', end='17:00'),
                 session('2026-02-05', end='17:00'),
                 source_url='javascript:alert(1)', inventory=inventory, prices=None,
                 preview='Preview is free', notes='Bring a tote')
    info = listing(event, sale('', session('2026-02-02')), 'broken', checked_at='not a timestamp')
    result = build_sales([None, *LIBRARIES], {'a': info, 'b': False}, TODAY)
    rendered, = result['events']
    assert rendered['source_url'] == 'https://library.example/sales'
    assert rendered['inventory'] == inventory and rendered['inventory'] is not inventory
    assert rendered['location'] is None and rendered['prices'] is None
    assert rendered['preview'] == 'Preview is free' and rendered['notes'] == 'Bring a tote'
    assert result['networks'][0]['checked_at'] is None
    assert result['networks'][1]['status'] == 'unavailable'
    assert [s['date'] for s in rendered['sessions']] == [
        '2026-02-02', '2026-02-03', '2026-02-04', '2026-02-05',
    ]
    assert [s['time_label'] for s in rendered['sessions']] == [
        'Starts at 9:00 AM; end time unconfirmed', 'Hours unconfirmed', 'Hours unconfirmed',
        'Ends at 5:00 PM; start time unconfirmed',
    ]
    assert all(s['calendar_url'] is None for s in rendered['sessions'])


def test_two_timed_sessions_on_one_day_do_not_get_an_all_day_sale_link():
    first = session('2026-02-01', start='10:00', end='12:00')
    second = session('2026-02-01', start='13:00', end='15:00')
    event, = build_sales(LIBRARIES, {'a': listing(sale('Sale', second, first))}, TODAY)['events']
    assert event['calendar_url'] is None
    assert event['duration_days'] == 1
    assert [s['start'] for s in event['sessions']] == ['10:00', '13:00']
    assert len({s['calendar_url'] for s in event['sessions']}) == 2


@pytest.mark.parametrize(('day', 'start'), [('2026-03-08', '02:30'), ('2026-11-01', '01:30')])
def test_ambiguous_or_nonexistent_wall_time_does_not_generate_a_misdated_calendar_event(day, start):
    raw = sale('Sale', session(day, start=start, end='04:00'))
    assert google_calendar_url(raw) is None


def test_timed_link_uses_each_endpoints_offset_when_crossing_the_dst_change():
    raw = sale('Sale', session('2026-03-08', start='01:30', end='03:30'))
    assert calendar_query(google_calendar_url(raw))['dates'] == '20260308T093000Z/20260308T103000Z'
