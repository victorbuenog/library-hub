"""Pure calendar model over normalized loan/hold dictionaries.

Only canonical calendar dates are accepted; deadlines never acquire a timezone
or time of day. The caller supplies today's date, so this module needs no clock,
provider, application state, or I/O.
"""
import calendar
from copy import deepcopy
from datetime import date
import re


__all__ = ['build_calendar']
_MONTH = re.compile(r'[0-9]{4}-[0-9]{2}\Z')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')
_MONTH_NAMES = (
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
)


def _invalid():
    # Never echo private item metadata, malformed dates, or provider values.
    raise ValueError('Invalid calendar input') from None


def _deadline(value):
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        _invalid()
    try:
        return date.fromisoformat(value)
    except ValueError:
        _invalid()


def _selected_month(month, today):
    if month is None or month == '':
        return today.year, today.month
    if not isinstance(month, str) or not _MONTH.fullmatch(month):
        _invalid()
    year, number = int(month[:4]), int(month[5:])
    if not (1 <= year <= 9999 and 1 <= number <= 12):
        _invalid()
    return year, number


def build_calendar(items, month, today) -> dict:
    """Return Sunday-first weeks, chronological agenda, and unknown deadlines.

    Items are normalized JSON dictionaries: loans use only ``due_date`` and
    holds only ``pickup_deadline``. Missing/None deadlines stay undated; any
    non-None deadline on the opposite kind is invalid. Dated items outside the
    selected month are omitted, not reclassified as undated. Repeated copies
    retain input order and all metadata; output item dictionaries are detached
    copies. Invalid inputs always raise a fixed, non-disclosing ValueError.
    """
    if type(today) is not date:
        _invalid()
    year, number = _selected_month(month, today)
    try:
        iterator = iter(items)
    except TypeError:
        _invalid()

    by_day = {}
    undated = []
    dated_count = 0
    for item in iterator:
        if not isinstance(item, dict) or item.get('kind') not in ('loan', 'hold'):
            _invalid()
        is_loan = item['kind'] == 'loan'
        field = 'due_date' if is_loan else 'pickup_deadline'
        wrong_field = 'pickup_deadline' if is_loan else 'due_date'
        if item.get(wrong_field) is not None:
            _invalid()
        deadline = _deadline(item.get(field))
        if deadline is None:
            undated.append(deepcopy(item))
        elif (deadline.year, deadline.month) == (year, number):
            copied = deepcopy(item)
            copied.update(
                deadline=deadline.isoformat(),
                deadline_label='Due' if is_loan else 'Pick up by',
                is_overdue=deadline < today,
            )
            by_day.setdefault(deadline.day, []).append(copied)
            dated_count += 1

    weeks = []
    agenda = []
    # Integer padding avoids adjacent-date overflow at date.min/date.max.
    grid = calendar.Calendar(firstweekday=calendar.SUNDAY).monthdayscalendar(year, number)
    for days in grid:
        week = []
        for day in days:
            if day == 0:
                week.append(None)
                continue
            cell_date = date(year, number, day)
            cell = {
                'day': day, 'date': cell_date.isoformat(),
                'is_today': cell_date == today, 'items': by_day.get(day, []),
            }
            week.append(cell)
            if cell['items']:
                agenda.append(cell)
        weeks.append(week)

    previous = (year - 1, 12) if number == 1 else (year, number - 1)
    following = (year + 1, 1) if number == 12 else (year, number + 1)
    return {
        'month': f'{year:04d}-{number:02d}',
        'month_label': f'{_MONTH_NAMES[number - 1]} {year}',
        'previous_month': f'{previous[0]:04d}-{previous[1]:02d}' if previous[0] >= 1 else None,
        'next_month': f'{following[0]:04d}-{following[1]:02d}' if following[0] <= 9999 else None,
        'weeks': weeks,
        'agenda': agenda,
        'undated': undated,
        'dated_count': dated_count,
    }
