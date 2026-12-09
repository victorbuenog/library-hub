"""Anonymous public listings; `python -m hub.sale_sources DIR` refreshes separately.

No patron database, cookies, authentication or user-supplied fetch URLs. The
request path reads a small atomically replaced public-data cache only.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unicodedata
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

LA = ZoneInfo('America/Los_Angeles')
ROOT = Path(__file__).with_name('library_sales.json')
CACHE = Path('public-sales') / 'snapshot.json'
LIMIT = 2_000_000
BC = {'sjpl': {'types': '5d65e9ae2f3a81f8aeaabb9f'}, 'sccl': {'q': 'book sale'}}
SUNNYVALE_ICS = ('https://calendar.google.com/calendar/ical/'
                 '18769vfstbaoluiqjfc5m7tnk8%40group.calendar.google.com/public/basic.ics')
VIDEO = re.compile(r'\b(?:dvd\w*|vhs|vcd\w*|blu[-\s]?ray\w*|movies|films)\b', re.I)
PRICE = re.compile(r'\$\s*\d|\d\s*\$|\d[¢]|\b\d+\s+cents\b|\b\d+%\s+off\b', re.I)
PREVIEW = re.compile(r'\b(?:members?[- ’\']+only|preview evening|early access)\b', re.I)
CANCELLED = re.compile(r'\b(?:canceled|cancelled|postponed)\b', re.I)


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.skip += 1
        if tag in {'br', 'p', 'li', 'div'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.skip = max(0, self.skip - 1)
        if tag in {'li', 'p', 'div'}:
            self.parts.append('\n')

    def handle_data(self, text):
        if not self.skip:
            self.parts.append(text)


def plain_lines(raw):
    parser = PlainHTML()
    parser.feed(unescape(raw))
    return [line for raw_line in ''.join(parser.parts).splitlines()
            if (line := ' '.join(raw_line.split()))]


def download(url):
    # All URLs come from reviewed constants; reject redirects and bound bytes.
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=9,
                      headers={'User-Agent': 'LibraryHub public sale calendar',
                               'Accept-Encoding': 'identity'}) as client:
        with client.stream('GET', url) as response:
            response.raise_for_status()
            chunks, count = [], 0
            for chunk in response.iter_bytes(chunk_size=16384):
                count += len(chunk)
                if count > LIMIT:
                    raise ValueError('Public listing exceeds size limit')
                chunks.append(chunk)
        return b''.join(chunks).decode('utf-8')


def sale_fields(title, raw):
    lines = [line[:600] for line in plain_lines(raw)
             if not line.startswith(('ADA Accommodation', 'For accessibility'))]
    # Prefer lines describing goods and keep the source linked for full terms.
    stock = [line for line in lines if VIDEO.search(line) and not PRICE.search(line)]
    if not stock:
        stock = [line for line in lines if re.search(
            r'\b(?:choose from|browse|items for sale|we sell|large selection|feature a large|magazines are from)\b',
            line, re.I)]
    prices = [line for line in lines if PRICE.search(line)][:10]
    preview = next((line for line in lines if PREVIEW.search(line)), None)
    notes = [line for line in lines if re.search(r'\b(?:cash|checks?|credit cards?|payment|bring a bag)\b', line, re.I)
             and line not in prices and line not in stock][:4]
    return {'title': title, 'video': bool(VIDEO.search(' '.join([title, *lines]))),
            'inventory': ' '.join(stock[:3]) or None, 'prices': '\n'.join(prices) or None,
            'preview': preview, 'notes': ' '.join(notes) or None}


def bc_page(body, library, query, page):
    script = re.search(r'<script type="application/json" data-iso-key="_0">(.*?)</script>', body, re.S)
    if not script:
        raise ValueError('Missing event data')
    state = json.loads(script[1])
    if state['app']['libraryDomain'] != library:
        raise ValueError('Incorrect library listing')
    search = state['events']['eventsSearch']
    results, paging = search['results'], search['pagination']
    if (search['isFetching'] is not False or search['query'] != {**query, 'page': page}
            or paging['page'] != page or type(paging['count']) is not int
            or type(paging['pages']) is not int or type(paging['limit']) is not int
            or not 1 <= paging['limit'] <= 100 or not 0 <= paging['pages'] <= 8
            or paging['count'] < 0 or not isinstance(results, list)
            or len(set(results)) != len(results)
            or len(results) != max(0, min(paging['limit'], paging['count'] - (page-1)*paging['limit']))
            or paging['pages'] not in ({0, 1} if paging['count'] == 0 else
                                      {(paging['count'] + paging['limit'] - 1)//paging['limit']})):
        raise ValueError('Incomplete event data')
    entities = state['entities']
    rows = [(key, entities['events'][key], entities['locations']) for key in results]
    return paging, rows


def bc_event(library, event_id, raw, locations):
    details = raw['definition']
    title = details['title'].strip()
    if not title or raw['id'] != event_id or not re.fullmatch('[0-9a-f]{24}', event_id):
        raise ValueError('Invalid event identity')
    if not isinstance(details['isCancelled'], bool):
        raise ValueError('Invalid cancellation state')
    if details['isCancelled'] or CANCELLED.search(title):
        return None
    # The county uses a general event category. Filter actual sale titles.
    if library == 'sccl' and not re.search(r'\bsales?\b|\bbooksale\b', title, re.I):
        return None
    start, end = [datetime.fromisoformat(raw[key]).astimezone(LA)
                  for key in ('indexStart', 'indexEnd')]
    if (not raw['indexStart'].endswith('Z') or not raw['indexEnd'].endswith('Z')
            or start >= end or start.date() != end.date()):
        raise ValueError('Unexpected sale time interval')
    branch = locations.get(details.get('branchLocationId')) or locations.get(details.get('nonBranchLocationId')) or {}
    address = branch.get('address') or {}
    street = ' '.join(address[key] for key in ('number', 'street') if address.get(key))
    city = ' '.join(address[key] for key in ('state', 'zip') if address.get(key))
    location = ', '.join(filter(None, (branch.get('name'), street, address.get('city'), city))) or None
    description = details.get('description') or ''
    event = sale_fields(title, description)
    label = details.get('locationDetails') or None
    source_url = f'https://{library}.bibliocommons.com/events/{event_id}'
    event.update(location=location, source_url=source_url, sessions=[{
        'date': start.date().isoformat(), 'start': start.strftime('%H:%M'),
        'end': end.strftime('%H:%M'), 'label': label}])
    return event


def group_sales(events):
    """Combine adjacent dates for the same named sale at the same venue."""
    groups = {}
    for event in sorted(events, key=lambda row: (row['sessions'][0]['date'], row['sessions'][0].get('start', ''))):
        key = (event['title'].casefold(), event['location'])
        batches = groups.setdefault(key, [])
        previous = batches[-1] if batches else None
        gap = ((date.fromisoformat(event['sessions'][0]['date']) -
                date.fromisoformat(previous['sessions'][-1]['date'])).days if previous else None)
        if previous is None or not 0 <= gap <= 1:
            batches.append(event)
            continue
        for slot in event['sessions']:
            if slot not in previous['sessions']:
                previous['sessions'].append(slot)
        for field in ('inventory', 'prices', 'preview', 'notes'):
            if event.get(field) and not previous.get(field):
                previous[field] = event[field]
        previous['video'] = previous['video'] or event['video']
    return [event for batches in groups.values() for event in batches]


def load_bc(library, today, until, fetch):
    query = {**BC[library], 'startDate': (today - timedelta(days=7)).isoformat(),
             'endDate': (until + timedelta(days=1)).isoformat()}
    rows, seen, total, limit = [], set(), None, None
    for page in range(1, 9):
        body = fetch(f'https://{library}.bibliocommons.com/v2/events?' + urlencode({**query, 'page': page}))
        paging, chunk = bc_page(body, library, query, page)
        if page == 1:
            total, pages, limit = paging['count'], paging['pages'], paging['limit']
        if (paging['count'], paging['pages'], paging['limit']) != (total, pages, limit):
            raise ValueError('Event pagination changed during refresh')
        for key, raw, loc in chunk:
            if key in seen:
                raise ValueError('Duplicate event result')
            seen.add(key)
            event = bc_event(library, key, raw, loc)
            if event:
                rows.append(event)
        if page >= pages:
            break
    if len(seen) != total:
        raise ValueError('Event count changed during refresh')
    return group_sales(rows)


def _ics_value(s):
    return re.sub(r'\\([nN,;\\])', lambda m: '\n' if m[1].lower() == 'n' else m[1], s)


def _ics_local(raw, params):
    if re.fullmatch(r'\d{8}', raw) and params == 'VALUE=DATE':
        return datetime.strptime(raw, '%Y%m%d').date(), None
    if re.fullmatch(r'\d{8}T\d{6}Z', raw) and not params:
        result = datetime.fromisoformat(raw).astimezone(LA)
    elif re.fullmatch(r'\d{8}T\d{6}', raw) and params == 'TZID=America/Los_Angeles':
        result = datetime.fromisoformat(raw).replace(tzinfo=LA)
    else:
        raise ValueError('Unknown Sunnyvale calendar time')
    return result.date(), result.strftime('%H:%M')


def load_sunnyvale(body, today, until, metadata):
    body = re.sub(r'\r?\n[ \t]', '', body).replace('\r\n', '\n').strip()
    if not body.startswith('BEGIN:VCALENDAR\n') or not body.endswith('\nEND:VCALENDAR'):
        raise ValueError('Invalid Sunnyvale calendar')
    events = []
    for block in re.findall(r'^BEGIN:VEVENT\n(.*?)^END:VEVENT$', body, re.S | re.M):
        props = {}
        for line in block.splitlines():
            k, _, v = line.partition(':')
            key, _, params = k.partition(';')
            props.setdefault(key, (v, params))
        title = _ics_value(props.get('SUMMARY', ('', ''))[0])
        if (not re.search(r'\b(?:book|media)\s*sale\b', title, re.I) or CANCELLED.search(title)
                or props.get('STATUS', ('', ''))[0] == 'CANCELLED'):
            continue
        day, opens = _ics_local(*props['DTSTART'])
        if not today - timedelta(days=7) <= day <= until:
            continue
        if 'RRULE' in props:
            raise ValueError('Recurring Sunnyvale sale requires verification')
        last, closes = _ics_local(*props['DTEND']) if 'DTEND' in props else (day, None)
        if opens is not None and (last != day or (closes and closes <= opens)):
            raise ValueError('Unsupported Sunnyvale timed interval')
        duration = max(1, (last-day).days) if not opens else 1
        if duration > 7:
            raise ValueError('Unexpected Sunnyvale sale duration')
        event = sale_fields(title, _ics_value(props.get('DESCRIPTION', ('', ''))[0]))
        event.update(**metadata['defaults'])
        slots = [{'date': (day+timedelta(days=i)).isoformat(), 'start': opens, 'end': closes}
                 for i in range(duration)]
        if day.weekday() == 5 and opens == '10:00':
            slots.insert(0, {'date': day.isoformat(), 'start': '09:00', 'end': opens,
                             'label': 'Early access for Friends and eligible educators', 'preview': True})
            slots[1]['label'] = 'Public sale'
        if day.weekday() == 6:
            event['prices'] += ' Organizer’s Sunday policy: $5 per bag of books.'
        event.update(source_url=metadata['source_url'],
                     location=_ics_value(props.get('LOCATION', ('', ''))[0]) or None,
                     sessions=slots)
        events.append(event)
    return group_sales(events)


def read_cache(directory):
    try:
        cache = Path(directory) / CACHE
        with cache.open('rb') as handle:
            data = handle.read(LIMIT + 1)
        if len(data) > LIMIT:
            return {}
        result = json.loads(data)
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _sale_title(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _sale_days(event):
    return {slot['date'] for slot in event.get('sessions', ())}


def _merge_discovery(listings, snapshot, match_key):
    """Attach evidence, not authority: the view ages each individual observation."""
    from hub.sales import _checked_at

    for library, coverage in snapshot.get('coverage', {}).items():
        if library in listings:
            listings[library]['discovery'] = {**deepcopy(coverage), 'checked_at': snapshot.get('checked_at')}

    def priority(record):
        observed = _checked_at(record['observed_at'])
        return ('match_key' in record, record['source_kind'] != 'organizer', -(observed.timestamp() if observed else 0),
                record['source_url'], record['title'], sorted(_sale_days(record)))

    records = sorted((row for row in snapshot.get('records', []) if row['library_id'] in listings), key=priority)
    # Only computed event identities qualify for an exact match. A fallback
    # match must never create an alias an unrelated cancellation could target.
    keys = {library: [match_key(library, event) for event in listing['events']]
            for library, listing in listings.items()}
    for row in records:
        if row.get('cancelled') is True:
            continue
        library = row['library_id']
        events = listings[library]['events']
        exact = row.get('match_key')
        matches = [index for index, key in enumerate(keys[library]) if exact and key == exact]
        exact_match = bool(matches)
        if not matches:
            title, days = _sale_title(row['title']), _sale_days(row)
            matches = [index for index, event in enumerate(events)
                       if _sale_title(event['title']) == title and days & _sale_days(event)]
        if len(matches) == 1:
            events[matches[0]].setdefault('discovery_sources', []).append({**deepcopy(row), 'exact_match': exact_match})
        elif not matches and not exact:
            # A retained patch can outlive its target. It is not a new event.
            events.append({**{key: deepcopy(row[key]) for key in (
                'title', 'source_url', 'location', 'sessions', 'inventory', 'prices', 'preview', 'notes', 'video',
            ) if key in row}, 'discovery_primary': True, 'discovery_sources': [deepcopy(row)]})
            keys[library].append(match_key(library, row))

    for row in records:
        exact = row.get('match_key')
        if row.get('cancelled') is not True or row['source_kind'] != 'organizer' or not exact:
            continue
        library = row['library_id']
        listing = listings[library]
        matches = [event for key, event in zip(keys[library], listing['events'], strict=True) if key == exact]
        if len(matches) != 1:
            continue
        event, = matches
        observed = _checked_at(row['observed_at'])
        confirmed = (_checked_at(event['discovery_sources'][0]['observed_at']) if event.get('discovery_primary')
                     else _checked_at(listing.get('checked_at')))
        if observed is not None and (confirmed is None or observed >= confirmed):
            event.setdefault('discovery_cancellations', []).append(deepcopy(row))


def read_listings(directory, *, include_discovery=True):
    reviewed = json.loads(ROOT.read_text(encoding='utf-8'))
    cached = read_cache(directory)
    listings = {}
    for library, config in reviewed.items():
        data = cached.get(library) or {}
        records = deepcopy(data.get('events', []))
        for event in records:
            extra = config.get('overrides', {}).get(event['source_url'].rsplit('/', 1)[-1])
            if extra:
                event.update({key: value for key, value in extra.items() if key != 'extra_sessions'})
                event['sessions'] = sorted(event['sessions'] + extra.get('extra_sessions', []),
                                           key=lambda s: (s['date'], s.get('start') or ''))
        public_events = list(config.get('events', []))
        if dates := config.get('repeat_dates'):
            example = public_events[0]
            first_days = list(dict.fromkeys(slot['date'] for slot in example['sessions']))
            for days in dates:
                day_map = dict(zip(first_days, days, strict=True))
                public_events.append({**example, 'sessions': [{**slot, 'date': day_map[slot['date']]}
                                                             for slot in example['sessions']]})
        if schedule := config.get('annual_2027'):
            sample = public_events[-1]
            for pair in schedule['dates']:
                dates = pair.split('/')
                preview = ('Saturday is a Members’ Early Sale; check the organizer for entry times.'
                           if dates[0] in schedule['early_dates'] else None)
                public_events.append({**sample, 'preview': preview,
                                      'sessions': [{'date': '2027-'+day} for day in dates]})
        # Organizer announcements can precede the system calendar. Once a system
        # post exists for the same sale, prefer its current times and source.
        for supplement in config.get('supplements', []):
            days = {slot['date'] for slot in supplement['sessions']}
            if not any(supplement['match_title'].casefold() in known['title'].casefold()
                       and days.intersection(slot['date'] for slot in known['sessions'])
                       for known in records):
                public_events.append(supplement)
        listings[library] = {'source_url': config['source_url'], 'note': config.get('note'),
                             'status': data.get('status', config.get('status', 'unavailable')),
                             'checked_at': data.get('checked_at', config.get('checked_at')),
                             'events': records + public_events}
    if include_discovery:
        from hub.sale_discovery import match_key, read_discovery

        snapshot = read_discovery(directory)
        if snapshot and (snapshot.get('coverage') or snapshot.get('records')):
            _merge_discovery(listings, snapshot, match_key)
    return listings


def refresh(directory, *, now=None, fetch=download):
    from hub.sales import STALE_AFTER, add_months

    now = now or datetime.now(LA)
    today = now.astimezone(LA).date()
    # Cache one week plus a grace day so the full two-month view can roll
    # forward daily without fetching again or exposing events beyond its range.
    until = add_months(today + STALE_AFTER)
    reviewed = json.loads(ROOT.read_text(encoding='utf-8'))
    prior = read_cache(directory)

    def load(library):
        try:
            events = (load_sunnyvale(fetch(SUNNYVALE_ICS), today, until, reviewed[library])
                      if library == 'sunnyvale' else load_bc(library, today, until, fetch))
            return library, {'status': 'ok', 'checked_at': now.isoformat(), 'events': events}
        except (ValueError, OSError, KeyError, TypeError, httpx.HTTPError, AttributeError) as exc:
            print(f'{library}: public refresh failed ({type(exc).__name__})', file=sys.stderr)
            data = prior.get(library, {})
            return library, {**data, 'status': 'stale' if data.get('checked_at') else 'unavailable'}

    with ThreadPoolExecutor(max_workers=3) as pool:
        result = dict(pool.map(load, (*BC, 'sunnyvale')))
    payload = json.dumps(result, ensure_ascii=False)
    if len(payload.encode('utf-8')) > LIMIT:
        raise ValueError('Public cache exceeds size limit')
    destination = Path(directory) / CACHE
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=destination.parent, encoding='utf-8', delete=False) as handle:
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(handle.name, destination)
        finally:
            Path(handle.name).unlink(missing_ok=True)
    return {library: (data['status'], len(data.get('events', []))) for library, data in result.items()}


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: python -m hub.sale_sources DATA_DIRECTORY')
    print(json.dumps(refresh(Path(sys.argv[1])), sort_keys=True))
