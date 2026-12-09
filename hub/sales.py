"""Pure Library Sales view model over anonymous public listings."""

from calendar import monthrange
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
import re
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo


__all__ = ['add_months', 'build_sales', 'google_calendar_url']
LA = ZoneInfo('America/Los_Angeles')
# Match the weekly timer with a one-day grace period; an actual fetch failure
# still marks the retained data stale immediately.
STALE_AFTER = timedelta(days=8)
_ONE_DAY = timedelta(days=1)
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_TIME = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_STATUSES = ('ok', 'stale', 'manual', 'unavailable')
_DISCOVERY_STATUSES = ('checked', 'partial', 'unavailable')
_DISCOVERY_FIELDS = {'location': 'Location', 'prices': 'Prices', 'inventory': 'What’s sold',
                     'preview': 'Membership & access', 'notes': 'Other details'}
_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_GOOGLE_EVENT = 'https://calendar.google.com/calendar/r/eventedit'


def add_months(day: date, months: int = 2) -> date:
    """Shift by calendar months, clamping to the last day of the target month."""
    if type(day) is not date:
        raise TypeError('Expected a date')
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    month += 1
    return day.replace(year=year, month=month, day=min(day.day, monthrange(year, month)[1]))


def _day(value):
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _time(value):
    return value if isinstance(value, str) and _TIME.fullmatch(value) else None


def _text(value):
    return (value.strip() or None) if isinstance(value, str) else None


def _rows(value):
    return value if isinstance(value, (list, tuple)) else ()


def _dated_sessions(sale):
    return [(day, row) for row in _rows(sale.get('sessions'))
            if isinstance(row, Mapping) and (day := _day(row.get('date')))]


def _public_url(value):
    value = _text(value)
    if value:
        try:
            parsed = urlsplit(value)
            if parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None:
                return value
        except ValueError:
            pass
    return None


def _days_range_label(first, last):
    start = f'{_MONTHS[first.month - 1]} {first.day}'
    if first == last:
        return f'{start}, {first.year}'
    if first.year != last.year:
        start += f', {first.year}'
    return f'{start} – {_MONTHS[last.month - 1]} {last.day}, {last.year}'


def _time_label(value):
    hour = int(value[:2])
    return f'{hour % 12 or 12}:{value[3:]} {"AM" if hour < 12 else "PM"}'


def _has_hours(session):
    # Preserve the difference between no announced hours and malformed hours.
    return session.get('has_announced_hours') is True or any(
        session.get(key) not in (None, '') for key in ('start', 'end')
    )


def _hours_label(start, end):
    if start and end and start < end:
        return f'{_time_label(start)} – {_time_label(end)}'
    if start and not end:
        return f'Starts at {_time_label(start)}; end time unconfirmed'
    if end and not start:
        return f'Ends at {_time_label(end)}; start time unconfirmed'
    return 'Hours unconfirmed'


def _session_order(session):
    return (session['date'], _time(session.get('start')) or '99:99')


def _is_consecutive(days):
    return (days[-1] - days[0]).days + 1 == len(days)


def _all_day_span(first, last):
    if last == date.max:
        return None  # An exclusive end would be outside the supported date domain.
    return '/'.join(day.isoformat().replace('-', '') for day in (first, last + _ONE_DAY))


def _utc_instant(day, clock):
    wall_time = datetime.combine(day, time.fromisoformat(clock))
    local = wall_time.replace(tzinfo=LA)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return None  # The published wall time is skipped or occurs twice.
    try:
        utc = local.astimezone(timezone.utc)
    except OverflowError:
        return None
    return f'{utc.year:04d}{utc:%m%dT%H%M%SZ}'


def _session_span(session, day):
    start, end = _time(session.get('start')), _time(session.get('end'))
    if start and end and start < end:
        first, last = _utc_instant(day, start), _utc_instant(day, end)
        if first and last:
            return f'{first}/{last}', True
    if not _has_hours(session):
        return _all_day_span(day, day), False
    return None, False  # Don't invent a time for incomplete or inconsistent hours.


def google_calendar_url(sale: Mapping, session: Mapping | None = None) -> str | None:
    """Build a Google Calendar template URL from public sale/session fields only.

    Accepts a normalized listing event or a rendered sale. Rendered sales also
    restrict links to the view window. A gapped sale or several sessions on one
    day get individual links only. An unambiguously timed link requires both
    times; a date-only session gets an all-day link. The template must suppress
    the HTTP Referer separately (e.g. ``rel=\"noreferrer\"`` on the anchor).
    """
    if (not isinstance(sale, Mapping) or sale.get('cancelled') or sale.get('calendar_unverified')
            or not (title := _text(sale.get('title')))):
        return None
    window_start, window_end = _day(sale.get('window_start')), _day(sale.get('window_end'))

    def in_window(day):
        return (window_start is None or day >= window_start) and (window_end is None or day <= window_end)

    if session is None:
        dated = _dated_sessions(sale)
        days = sorted({day for day, _ in dated})
        if not days or sale.get('is_consecutive') is False or not _is_consecutive(days):
            return None
        upcoming = [(day, row) for day, row in dated if in_window(day)]
        if not upcoming:
            return None
        visible_days = sorted({day for day, _ in upcoming})
        if len(visible_days) > 1:
            if any(row.get('discovery_location') for _, row in upcoming):
                return None  # Do not assign a multi-venue sale one location.
            span, timed = _all_day_span(visible_days[0], visible_days[-1]), False
        elif len(upcoming) == 1:
            session = upcoming[0][1]
        else:
            return None

    if session is not None:
        if not isinstance(session, Mapping) or not (day := _day(session.get('date'))) or not in_window(day):
            return None
        span, timed = _session_span(session, day)
        if label := _text(session.get('label')):
            title = f'{title} — {label}'

    if not span:
        return None
    params = {'action': 'TEMPLATE', 'text': title, 'dates': span}
    if timed:
        params.update(stz=LA.key, etz=LA.key)
    session_location = _text(session.get('discovery_location')) if session is not None else None
    if location := session_location or _text(sale.get('calendar_location', sale.get('location'))):
        params['location'] = location
    return f'{_GOOGLE_EVENT}?{urlencode(params)}'


def _checked_at(value):
    if isinstance(value, str) and ('T' in value or ' ' in value):
        try:
            return _as_utc(datetime.fromisoformat(value))
        except (ValueError, OverflowError):
            pass
    return None


def _as_utc(moment):
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _discovery_url(value):
    url = _public_url(value)
    return url if url and url.startswith('https://') else None


def _discovery_coverage(raw, current):
    if not isinstance(raw, Mapping) or raw.get('status') not in _DISCOVERY_STATUSES:
        return None
    status, checked_at = raw['status'], raw.get('checked_at')
    checked = _checked_at(checked_at)
    stale = checked is not None and not timedelta(0) <= current - checked <= STALE_AFTER
    if status == 'checked' and (checked is None or stale):
        status = 'stale'
    return {'status': status, 'stale': stale, 'checked_at': checked_at if checked else None, 'sources': [
        {'url': url, 'status': _text(source.get('status'))}
        for source in _rows(raw.get('sources')) if isinstance(source, Mapping)
        and (url := _discovery_url(source.get('url')))
    ]}


def _discovery_source(row, network, current):
    if not isinstance(row, Mapping) or not (url := _discovery_url(row.get('source_url'))):
        return None
    kind = row.get('source_kind')
    if kind not in ('organizer', 'social'):
        return None
    observed_at = row.get('observed_at')
    observed = _checked_at(observed_at)
    if observed is None or observed > current:
        return None
    profile = _discovery_url(row.get('profile_url')) if kind == 'social' else None
    coverage = network.get('discovery') or {}
    checks = {entry['url']: entry['status'] for entry in coverage.get('sources', ())}
    unavailable = coverage.get('status') == 'unavailable' or checks.get(url, checks.get(profile)) == 'unavailable'
    stale = current - observed > STALE_AFTER or coverage.get('stale', False)
    return {
        'url': url, 'label': 'Official organizer' if kind == 'organizer' else 'Public social post',
        'profile_url': profile, 'unavailable': unavailable,
        'observed_at': observed_at, 'stale': stale, 'details': [], 'added': [],
    }


def _resolved_discovery_sessions(dated, raw, network, current):
    """Fill date-only slots or add an explicitly keyed adjacent official preview."""
    if (not dated or raw.get('discovery_primary')
            or (network.get('discovery') or {}).get('status') in ('stale', 'unavailable')):
        return dated
    by_day = {}
    for day, row in dated:
        by_day.setdefault(day, []).append(row)
    missing = {day for day, rows in by_day.items() if len(rows) == 1 and not (
        _has_hours(rows[0]) or rows[0].get('preview') or rows[0].get('label'))}
    first = min(by_day)
    previous_day = first - _ONE_DAY if first > date.min else None
    place = _text(raw.get('location'))

    confirmed = {}
    for row in _rows(raw.get('discovery_sources')):
        source = _discovery_source(row, network, current)
        if not source or source['stale'] or source['unavailable'] or row['source_kind'] != 'organizer':
            continue
        other_place = _text(row.get('location'))
        different_place = bool(place and other_place and place.casefold() != other_place.casefold())
        published = {}
        for day, session in _dated_sessions(row):
            is_keyed_preview = (row.get('exact_match') is True and day == previous_day
                                and session.get('preview') is True)
            if not (is_keyed_preview or (day in missing and not different_place)) or day in confirmed:
                continue
            enriched = {**session, 'discovery_hours': True}
            if is_keyed_preview and other_place and (different_place or not place):
                enriched['discovery_location'] = other_place
            published.setdefault(day, []).append(enriched)
        for day, slots in published.items():
            times = [(_time(slot.get('start')), _time(slot.get('end'))) for slot in slots]
            if all(start and end and start < end for start, end in times):
                confirmed[day] = slots
    resolved = [(day, slot) for day, original in dated for slot in confirmed.get(day, (original,))]
    if previous_day in confirmed:
        resolved += [(previous_day, slot) for slot in confirmed[previous_day]]
    return resolved


def _apply_discovery(event, raw, network, current):
    sources = _rows(raw.get('discovery_sources'))
    primary = bool(raw.get('discovery_primary'))
    seen = set()
    additional = []
    for index, row in enumerate(sources):
        source = _discovery_source(row, network, current)
        if not source:
            continue
        current_evidence = not (source['stale'] or source['unavailable'])
        if primary and index == 0:
            event['discovery_primary'] = source
            if not current_evidence and event['video']:
                event['video_label'] = 'Video previously reported'
        else:
            for field, label in _DISCOVERY_FIELDS.items():
                value = row.get(field)
                if not value or value == event.get(field):
                    continue
                if current_evidence and not event.get(field):
                    if field == 'location':
                        # Never change the outbound payload of an existing draft.
                        event['calendar_location'] = event['location']
                    event[field] = deepcopy(value)
                    source['added'].append(label)
                elif row['source_kind'] == 'organizer' or current_evidence:
                    source['details'].append({'label': label, 'value': deepcopy(value)})
            if current_evidence and row.get('video') is True:
                event.update(video=True, video_label='Video confirmed')
        if source['url'] not in seen or source['details'] or source['added']:
            additional.append(source)
            seen.add(source['url'])

    if primary:
        provenance = event.get('discovery_primary')
        if provenance is None:
            return False
        event['calendar_unverified'] = provenance['stale'] or provenance['unavailable']

    for row in _rows(raw.get('discovery_cancellations')):
        if (source := _discovery_source(row, network, current)) and row.get('source_kind') == 'organizer':
            event['cancelled'] = True
            event['cancellation_source'] = source
            break
    if additional:
        event['additional_sources'] = additional
    return True


def _build_event(raw, network, today, until, current):
    if not isinstance(raw, Mapping) or not (title := _text(raw.get('title'))):
        return None

    dated = _resolved_discovery_sessions(_dated_sessions(raw), raw, network, current)
    if not any(today <= day <= until for day, _ in dated):
        return None
    days = sorted({day for day, _ in dated})
    day_numbers = {day: i for i, day in enumerate(days, start=1)}

    sessions = []
    for day, row in dated:
        if day > until:
            continue
        start, end = _time(row.get('start')), _time(row.get('end'))
        # An invalid supplied endpoint is different from an omitted endpoint.
        malformed_hours = any(row.get(key) not in (None, '') and parsed is None
                              for key, parsed in (('start', start), ('end', end)))
        sessions.append({
            'date': day.isoformat(),
            'date_label': f'{_WEEKDAYS[day.weekday()]}, {_days_range_label(day, day)}',
            'start': start, 'end': end,
            'time_label': 'Hours unconfirmed' if malformed_hours else _hours_label(start, end),
            'has_announced_hours': _has_hours(row),
            'label': _text(row.get('label')), 'preview': row.get('preview') is True,
            'is_past': day < today, 'is_today': day == today,
            'day_number': day_numbers[day], 'day_count': len(days),
            **({'discovery_hours': True, 'discovery_location': _text(row.get('discovery_location'))}
               if row.get('discovery_hours') is True else {}),
        })
    sessions.sort(key=_session_order)
    upcoming = [row for row in sessions if not row['is_past']]
    video = raw.get('video') is True
    event = {
        'library_id': network['library_id'], 'network_name': network['name'],
        'title': title, 'location': _text(raw.get('location')),
        'source_url': _public_url(raw.get('source_url')) or network['source_url'],
        'video': video, 'video_label': 'Video confirmed' if video else 'Video unconfirmed',
        **{key: deepcopy(raw.get(key)) for key in ('inventory', 'prices', 'preview', 'notes')},
        'sessions': sessions, 'start_date': days[0].isoformat(), 'end_date': days[-1].isoformat(),
        'date_range_label': _days_range_label(days[0], days[-1]),
        'window_start': today.isoformat(), 'window_end': until.isoformat(),
        'duration_days': len(days), 'session_count': len(dated),
        'past_session_count': len(sessions) - len(upcoming), 'in_window_session_count': len(upcoming),
        'in_window_day_count': len({row['date'] for row in upcoming}),
        'is_ongoing': days[0] < today, 'is_consecutive': _is_consecutive(days),
    }
    if not _apply_discovery(event, raw, network, current):
        return None
    for row in sessions:
        row['calendar_url'] = google_calendar_url(event, row)
    event['calendar_url'] = google_calendar_url(event)
    return _session_order(upcoming[0]), event


def build_sales(libraries, listings, today: date, *, now: datetime | None = None) -> dict:
    """Return ``events``, ``networks``, inclusive ISO ``until``, and ``range_label``.

    A sale needs at least one announced date in the window. Its earlier
    sessions remain visible as context, but later ones are omitted. Duration
    counts unique announced dates, including dates outside the view window.
    Unknown optional fields remain None; false video means unconfirmed, not
    absent. Malformed event/session rows are ignored without losing good rows.

    Auto-staleness upgrades only ``ok`` listings over eight days old. If ``now``
    is omitted, use the start of ``today`` in LA to avoid reading the clock;
    naive injected/cache datetimes are interpreted as UTC.
    """
    until = add_months(today)
    if not isinstance(listings, Mapping):
        raise TypeError('Expected listings keyed by library ID')
    current = _as_utc(now if now is not None else datetime.combine(today, time.min, LA))
    ranked, networks = [], []
    for library in libraries:
        if not isinstance(library, Mapping) or library.get('enabled') is not True:
            continue
        library_id, name = library.get('library_id'), _text(library.get('name'))
        if not isinstance(library_id, str) or not library_id.strip() or not name:
            continue
        listing = listings.get(library_id)
        if not isinstance(listing, Mapping):
            listing = {}
        default_status = 'unavailable' if library_id in listings else 'unsupported'
        status = listing.get('status')
        if status not in _STATUSES:
            status = default_status
        checked = _checked_at(listing.get('checked_at'))
        if status == 'ok' and checked is not None and current - checked > STALE_AFTER:
            status = 'stale'
        network = {
            'library_id': library_id, 'name': name, 'status': status,
            'source_url': _public_url(listing.get('source_url')),
            'checked_at': listing.get('checked_at') if checked is not None else None,
            'note': _text(listing.get('note')), 'event_count': 0,
        }
        if discovery := _discovery_coverage(listing.get('discovery'), current):
            network['discovery'] = discovery
        for raw in _rows(listing.get('events')):
            if built := _build_event(raw, network, today, until, current):
                ranked.append(built)
                network['event_count'] += 1
        networks.append(network)
    ranked.sort(key=lambda pair: (*pair[0], pair[1]['title'].casefold()))
    return {
        'events': [event for _, event in ranked], 'networks': networks,
        'until': until.isoformat(), 'range_label': _days_range_label(today, until),
    }
