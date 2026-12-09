"""Synthetic calendar-only dates: no providers, state, I/O, or wall clock."""
from copy import deepcopy
from datetime import date, datetime, timezone

import pytest

from hub.calendar_view import build_calendar


TODAY = date(2028, 2, 15)
ERROR = 'Invalid calendar input'


def loan(deadline='2028-02-15', item_id='copy-a', **metadata):
    item = {
        'kind': 'loan', 'title': 'Repeated title', 'status': 'checked_out',
        'library_id': 'synthetic', 'library_name': 'Synthetic Library',
        'item_id': item_id, 'format': 'Book', 'due_date': deadline,
        'pickup_deadline': None, 'author': 'Synthetic Author',
        'pickup_location': None,
    }
    item.update(metadata)
    return item


def hold(deadline='2028-02-15', item_id='hold-a', **metadata):
    item = loan(None, item_id, kind='hold', status='ready',
                pickup_deadline=deadline, pickup_location='Synthetic Main')
    item.update(metadata)
    return item


def cells(result):
    return [cell for week in result['weeks'] for cell in week if cell is not None]


def test_empty_calendar_has_exact_schema_and_leap_february():
    result = build_calendar([], '2028-02', TODAY)
    assert set(result) == {
        'month', 'month_label', 'previous_month', 'next_month', 'weeks',
        'agenda', 'undated', 'dated_count',
    }
    assert result['month'] == '2028-02'
    assert result['month_label'] == 'February 2028'
    assert result['previous_month'] == '2028-01'
    assert result['next_month'] == '2028-03'
    assert result['agenda'] == result['undated'] == []
    assert result['dated_count'] == 0
    assert all(len(week) == 7 for week in result['weeks'])
    assert [cell['day'] for cell in cells(result)] == list(range(1, 30))
    assert result['weeks'][0][:2] == [None, None]
    assert result['weeks'][-1][3:] == [None] * 4
    assert all(set(cell) == {'day', 'date', 'is_today', 'items'}
               for cell in cells(result))
    assert [cell['date'] for cell in cells(result) if cell['is_today']] == ['2028-02-15']
    assert all(cell['items'] == [] for cell in cells(result))


@pytest.mark.parametrize('month', [None, ''])
def test_default_month_uses_only_injected_today(month):
    assert build_calendar([], month, TODAY) == build_calendar([], '2028-02', TODAY)


@pytest.mark.parametrize(('month', 'leading', 'days', 'trailing'), [
    ('2026-11', 0, 30, 5),  # Sunday start.
    ('2026-06', 1, 30, 4),  # Monday start; never Monday-first rendering.
    ('2027-02', 1, 28, 6),
    ('2028-02', 2, 29, 4),
    ('2028-04', 6, 30, 6),  # Six-week grid, no artificial truncation.
])
def test_sunday_first_grid_and_padding(month, leading, days, trailing):
    result = build_calendar([], month, TODAY)
    flat = [cell for week in result['weeks'] for cell in week]
    assert all(len(week) == 7 for week in result['weeks'])
    assert flat[:leading] == [None] * leading
    assert flat[-trailing:] == [None] * trailing
    assert [cell['day'] for cell in cells(result)] == list(range(1, days + 1))
    assert [cell['date'] for cell in cells(result)] == [
        f'{month}-{day:02d}' for day in range(1, days + 1)]


@pytest.mark.parametrize(('month', 'previous', 'following', 'label'), [
    ('2027-12', '2027-11', '2028-01', 'December 2027'),
    ('2028-01', '2027-12', '2028-02', 'January 2028'),
    ('0001-01', None, '0001-02', 'January 1'),
    ('0001-12', '0001-11', '0002-01', 'December 1'),
    ('9999-01', '9998-12', '9999-02', 'January 9999'),
    ('9999-12', '9999-11', None, 'December 9999'),
])
def test_navigation_and_calendar_are_safe_at_year_bounds(month, previous, following, label):
    result = build_calendar([], month, TODAY)
    assert result['previous_month'] == previous
    assert result['next_month'] == following
    assert result['month_label'] == label
    assert len(cells(result)) == 31
    assert not any(cell['is_today'] for cell in cells(result))


def test_due_labels_overdue_and_today_are_calendar_dates_only():
    items = [loan('2028-02-14'), loan(), loan('2028-02-16'),
             hold('2028-02-14'), hold(), hold('2028-02-16')]
    result = build_calendar(items, '2028-02', TODAY)
    assert [cell['date'] for cell in result['agenda']] == [
        '2028-02-14', '2028-02-15', '2028-02-16']
    assert [cell['is_today'] for cell in result['agenda']] == [False, True, False]
    for cell, overdue in zip(result['agenda'], [True, False, False]):
        assert [item['deadline_label'] for item in cell['items']] == ['Due', 'Pick up by']
        assert all(item['deadline'] == cell['date'] for item in cell['items'])
        assert all(item['is_overdue'] is overdue for item in cell['items'])
    assert result['dated_count'] == 6
    assert result['undated'] == []
    assert result['agenda'] == [cell for cell in cells(result) if cell['items']]


def test_unknown_deadlines_never_use_expiry_or_status_and_outside_month_is_not_undated():
    missing_loan = loan(None, expiry='2028-02-16')
    missing_hold = hold(None, status='ready', expiry='2028-02-17', pickup_by='2028-02-18')
    missing_key = {'kind': 'hold', 'title': 'Not ready', 'status': 'pending',
                   'expiry': '2028-02-19'}
    items = [loan('2028-01-31'), missing_loan, hold('2028-03-01'),
             missing_hold, missing_key, loan('2028-02-29')]
    result = build_calendar(items, '2028-02', TODAY)
    assert result['undated'] == [missing_loan, missing_hold, missing_key]
    assert all('deadline' not in item for item in result['undated'])
    assert [cell['date'] for cell in result['agenda']] == ['2028-02-29']
    assert result['dated_count'] == 1


def test_same_title_copies_and_exact_repeats_keep_input_order_and_metadata():
    items = [loan(item_id='b'), hold(item_id='h'), loan(item_id='a'),
             loan(item_id='a'), loan(item_id='b', library_id='second')]
    result = build_calendar(items, '2028-02', TODAY)
    output = result['agenda'][0]['items']
    assert result['dated_count'] == len(items)
    assert [item['item_id'] for item in output] == ['b', 'h', 'a', 'a', 'b']
    for source, copied in zip(items, output):
        assert {key: copied[key] for key in source} == source
        assert copied is not source
    assert output[2] is not output[3]


def test_input_is_not_mutated_and_output_metadata_is_detached():
    items = [loan(extra={'tags': ['dated']}), hold(None, extra={'tags': ['undated']})]
    original = deepcopy(items)
    result = build_calendar(items, None, TODAY)
    assert items == original
    assert result == build_calendar(items, None, TODAY)
    result['agenda'][0]['items'][0]['extra']['tags'].append('changed')
    result['undated'][0]['extra']['tags'].append('changed')
    assert items == original


@pytest.mark.parametrize(('month', 'today', 'deadline'), [
    ('0001-01', date.min, '0001-01-01'),
    ('9999-12', date.max, '9999-12-31'),
])
def test_items_on_minimum_and_maximum_dates(month, today, deadline):
    result = build_calendar([loan(deadline)], month, today)
    assert result['dated_count'] == 1
    assert result['agenda'][0]['date'] == deadline
    assert result['agenda'][0]['is_today'] is True
    assert result['agenda'][0]['items'][0]['is_overdue'] is False


@pytest.mark.parametrize('month', [
    '2028-2', '028-02', '02028-02', '202802', '2028-02-01',
    ' 2028-02', '2028-02 ', '2028-02\n', '２０２８-０２', '2028-٠٢',
    '0000-01', '10000-01', '2028-00', '2028-13', 'private-month-secret',
    202802, False, [], {},
])
def test_invalid_month_is_rejected_without_echo(month):
    with pytest.raises(ValueError) as error:
        build_calendar([], month, TODAY)
    assert str(error.value) == ERROR
    assert error.value.__cause__ is None


@pytest.mark.parametrize('today', [
    None, '2028-02-15', datetime(2028, 2, 15),
    datetime(2028, 2, 15, tzinfo=timezone.utc), 0, False,
])
def test_today_must_be_exact_date_not_datetime(today):
    with pytest.raises(ValueError) as error:
        build_calendar([], None, today)
    assert str(error.value) == ERROR


@pytest.mark.parametrize('deadline', [
    '', '2028-2-15', '2028-02-5', '20280215', '2028-W07-2',
    '2028-02-15T00:00:00', '2028-02-15Z', '2028-02-15\n', ' 2028-02-15',
    '２０２８-０２-１５', '2027-02-29', '2028-02-30', '2028-13-01',
    '0000-01-01', '10000-01-01', 'private-deadline-secret',
    date(2028, 2, 15), datetime(2028, 2, 15), 0, False, [], {},
])
@pytest.mark.parametrize('factory', [loan, hold])
def test_noncanonical_or_invalid_deadline_is_rejected(deadline, factory):
    with pytest.raises(ValueError) as error:
        build_calendar([factory(deadline)], '2028-02', TODAY)
    assert str(error.value) == ERROR
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


@pytest.mark.parametrize('item', [
    {}, {'kind': None}, {'kind': 'ebook'}, {'kind': 'Loan'},
    {'kind': 'private-kind-secret'}, {'kind': []}, None, 'private-item-secret',
    loan(pickup_deadline='2028-02-16'), hold(due_date='2028-02-16'),
    loan(pickup_deadline=''), hold(due_date=''),
])
def test_bad_items_and_cross_kind_deadlines_are_rejected(item):
    with pytest.raises(ValueError) as error:
        build_calendar([item], '2028-02', TODAY)
    assert str(error.value) == ERROR


def test_invalid_dates_are_validated_even_when_outside_selected_month():
    with pytest.raises(ValueError, match=f'^{ERROR}$'):
        build_calendar([loan('2027-02-29')], '2028-02', TODAY)
