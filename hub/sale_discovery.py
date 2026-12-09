"""Validate and publish offline evidence from public library sale sources.

Snapshots contain only public provenance and sale details. A record without a
match key is a new listing; a record with one is a patch for that exact base
listing (or a cancellation tombstone). Missing fields never assert negative
findings. Source authority is configured in sale_discovery_sources.json.
"""

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from hub.sales import LA, STALE_AFTER, add_months

SOURCES = Path(__file__).with_name('sale_discovery_sources.json')
CACHE = Path('public-sales') / 'discovery.json'
LIBRARY_IDS = ('mountainview', 'paloalto', 'sccl', 'sjpl', 'sunnyvale')
MAX_BYTES = 512_000
MAX_RECORDS = 256
_MAX_SESSIONS = 48
_MAX_SOURCES = 64
_MAX_URL = 1500
_LOOKBACK = timedelta(days=7)
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_TIME = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_KEY = re.compile(r'[0-9a-f]{20}')
_ISO_INSTANT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                          r'(?:\.[0-9]{1,6})?(?:[+-][0-9]{2}:[0-9]{2}|Z)')
_DNS_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_HOST = re.compile(rf'(?:{_DNS_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?')
_URI = re.compile(r"[A-Za-z0-9:/?\[\]@!$&'()*+,;=._~%\-]+")
_PERCENT = re.compile(r'%([0-9A-Fa-f]{2})')
_SOCIAL_HOSTS = {
    'facebook.com': 'www.facebook.com', 'www.facebook.com': 'www.facebook.com',
    'instagram.com': 'www.instagram.com', 'www.instagram.com': 'www.instagram.com',
    'bsky.app': 'bsky.app', 'www.bsky.app': 'bsky.app',
}
_FB_ACCOUNT = r'[A-Za-z0-9._-]{1,120}'
_FB_ID = r'[0-9]{1,24}'
_POST_ID = r'[A-Za-z0-9_-]{1,160}'
_BSKY_ACCOUNT = r'(?:[a-zA-Z0-9.-]{1,253}|did:[a-z0-9]+:[a-zA-Z0-9.:-]{1,253})'
_TEXT_FIELDS = {'location': 300, 'inventory': 1000, 'prices': 1500, 'preview': 600, 'notes': 1000}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


class DiscoveryError(ValueError):
    """Input or local snapshot is invalid; no candidate changes were published."""


def _shape(value, required, optional=(), *, field):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise DiscoveryError(f'{field} has missing or unknown fields')
    return value


def _array(value, limit, field, *, minimum=0):
    if not isinstance(value, list) or not minimum <= len(value) <= limit:
        raise DiscoveryError(f'{field} needs between {minimum} and {limit} entries')
    return value


def _enum(value, options, field):
    if value not in options:
        raise DiscoveryError(f'{field} has an unsupported value')
    return value


def _text(value, limit, field, *, multiline=False):
    if (not isinstance(value, str) or not 1 <= len(value) <= limit or not value.strip()
            or any(unicodedata.category(c).startswith('C') and not (multiline and c == '\n')
                   for c in value)):
        raise DiscoveryError(f'{field} needs nonempty plain text (up to {limit} characters)')
    return value.strip()


def _day(value):
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _instant(value, field):
    if isinstance(value, str) and _ISO_INSTANT.fullmatch(value):
        try:
            moment = datetime.fromisoformat(value)
            moment.astimezone(LA)
            return moment
        except (ValueError, OverflowError):
            pass
    raise DiscoveryError(f'{field} needs an ISO timestamp with an offset')


def _clock(now):
    if now is None:
        return datetime.now(LA)
    return now.replace(tzinfo=LA) if now.tzinfo is None else now.astimezone(LA)


def _dates(row):
    slots = row.get('sessions')
    if not isinstance(slots, (list, tuple)):
        return []
    return [day for slot in slots if isinstance(slot, dict)
            and (day := _day(slot.get('date'))) is not None]


def match_key(library_id, event):
    """Hash the original title, earliest announced session and exact source URL.

    NFKC, case-folding and collapsed whitespace are applied to the title only.
    Session order, hours, location and supplemental details do not affect it.
    Return None if the listing has no complete announcement identity.
    """
    if not isinstance(library_id, str) or not isinstance(event, dict):
        return None
    title, source, days = event.get('title'), event.get('source_url'), _dates(event)
    if not (isinstance(title, str) and isinstance(source, str) and source and days):
        return None
    title = ' '.join(unicodedata.normalize('NFKC', title).casefold().split())
    if not title:
        return None
    identity = json.dumps([library_id, title, min(days).isoformat(), source], ensure_ascii=True,
                          separators=(',', ':'))
    return sha256(identity.encode('ascii')).hexdigest()[:20]


def _url(value):
    # No fragments (even simple anchors), userinfo, port, escapes in the host,
    # raw Unicode/space, or escaped controls/backslashes/delimiters that can
    # change interpretation in browsers. Regular percent-encoded paths work.
    if not (isinstance(value, str) and 1 <= len(value) <= _MAX_URL and _URI.fullmatch(value)
            and '%' not in _PERCENT.sub('', value)):
        raise DiscoveryError('source URL needs a safe, fragment-free HTTPS URL')
    if any((n := int(m[1], 16)) < 32 or n in (34, 60, 62, 92, 127) for m in _PERCENT.finditer(value)):
        raise DiscoveryError('source URL contains an unsafe percent escape')
    try:
        parts = urlsplit(value)
    except ValueError:
        raise DiscoveryError('source URL is malformed') from None
    host = parts.netloc.lower()
    if parts.scheme != 'https' or len(host) > 253 or not _HOST.fullmatch(host):
        raise DiscoveryError('source URL needs an exact HTTPS hostname without credentials or port')
    return parts._replace(netloc=host)


def _social_parts(value):
    parts = _url(value)
    host = _SOCIAL_HOSTS.get(parts.netloc)
    if not host or '%' in parts.path or '%' in parts.query:
        raise DiscoveryError('unsupported social URL')
    return parts._replace(netloc=host, path=parts.path.removesuffix('/'))


def _profile(value):
    parts = _social_parts(value)
    path, query = parts.path, parts.query
    if parts.netloc == 'www.facebook.com':
        valid = (path == '/profile.php' and re.fullmatch(rf'id={_FB_ID}', query)) or (
            not query and (re.fullmatch(rf'/people/{_FB_ACCOUNT}/{_FB_ID}', path)
                           or re.fullmatch(rf'/groups/{_FB_ACCOUNT}', path)
                           or (re.fullmatch(rf'/{_FB_ACCOUNT}', path) and not path.endswith('.php'))))
    elif parts.netloc == 'www.instagram.com':
        valid = not query and re.fullmatch(r'/[A-Za-z0-9._]{1,30}', path)
    else:
        valid = not query and re.fullmatch(rf'/profile/{_BSKY_ACCOUNT}', path)
    if not valid or any(segment in ('.', '..') for segment in path.split('/')):
        raise DiscoveryError('social profile URL is not a direct profile')
    return parts


def _social_permalink(source, profile):
    parts = _social_parts(source)
    path, query = parts.path, parts.query
    if parts.netloc != profile.netloc:
        raise DiscoveryError('social source and profile are on different platforms')
    prefix = re.escape(profile.path)
    if parts.netloc == 'www.facebook.com':
        if not query and not profile.query:
            valid = re.fullmatch(rf'{prefix}/(?:posts|videos|permalink)/{_POST_ID}', path)
        elif path in ('/permalink.php', '/story.php'):
            # Legacy numeric permalinks are attributable only when their owner
            # ID is in the exact reviewed profile URL.
            owner = profile.query.removeprefix('id=') if profile.query else profile.path.rsplit('/', 1)[-1]
            valid = re.fullmatch(_FB_ID, owner) and (
                re.fullmatch(rf'story_fbid={_POST_ID}&id={owner}', query)
                or re.fullmatch(rf'id={owner}&story_fbid={_POST_ID}', query))
        else:
            valid = False
    elif parts.netloc == 'www.instagram.com':
        # Generic Instagram permalinks don't encode their author. The reviewer
        # must independently verify the post was authored by this profile.
        valid = not query and re.fullmatch(rf'(?:{prefix})?/(?:p|reel)/{_POST_ID}', path)
    else:
        valid = not query and re.fullmatch(rf'{prefix}/post/{_POST_ID}', path)
    if not valid:
        raise DiscoveryError('social source must be a direct post attributable to the reviewed profile')
    return parts.geturl()


def _json_value(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DiscoveryError('JSON contains a duplicate object key')
        result[key] = value
    return result


def _invalid_number(_):
    raise DiscoveryError('JSON contains a nonfinite number')


def _read_json(path, *, dir_fd=None, label):
    fd = os.open(path, _FILE_FLAGS, dir_fd=dir_fd)
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise DiscoveryError(f'{label} is not a regular file')
        payload = handle.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise DiscoveryError(f'{label} exceeds {MAX_BYTES} bytes')
    try:
        return json.loads(payload.decode('utf-8'), object_pairs_hook=_json_value, parse_constant=_invalid_number)
    except DiscoveryError:
        raise
    except (ValueError, RecursionError):
        raise DiscoveryError(f'{label} is not valid UTF-8 JSON') from None


def _manifest():
    try:
        raw = _read_json(SOURCES, label='reviewed manifest')
        _shape(raw, LIBRARY_IDS, field='reviewed manifest')
        reviewed = {}
        for library, entry in raw.items():
            _shape(entry, ('web_hosts', 'social_profiles'), ('starting_pages',), field='manifest entry')
            hosts = set()
            for value in _array(entry['web_hosts'], _MAX_SOURCES, 'web_hosts'):
                if (not isinstance(value, str) or len(value) > 253 or not _HOST.fullmatch(value.lower())
                        or value.lower() in _SOCIAL_HOSTS):
                    raise DiscoveryError('manifest contains an invalid organizer host')
                hosts.add(value.lower())
            profiles = {}
            for value in _array(entry['social_profiles'], _MAX_SOURCES, 'social_profiles'):
                profile = _profile(value)
                profiles[profile.geturl()] = profile
            for page in _array(entry.get('starting_pages', []), _MAX_SOURCES, 'starting_pages'):
                if _url(page).netloc not in hosts:
                    raise DiscoveryError('manifest starting page is not on a reviewed organizer host')
            reviewed[library] = (hosts, profiles)
        return reviewed
    except OSError as exc:
        raise DiscoveryError('cannot open reviewed source manifest') from exc


def _sessions(value, bounds):
    result, seen = [], set()
    for index, row in enumerate(_array(value, _MAX_SESSIONS, 'sessions', minimum=1), 1):
        _shape(row, ('date',), ('start', 'end', 'label', 'preview'), field=f'session {index}')
        day = _day(row['date'])
        if day is None:
            raise DiscoveryError(f'session {index} needs a real date in YYYY-MM-DD form')
        if bounds and not bounds[0] <= day <= bounds[1]:
            raise DiscoveryError(f'session {index} date is outside {bounds[0]} through {bounds[1]}')
        slot = {'date': row['date']}
        if 'start' in row or 'end' in row:
            start, end = row.get('start'), row.get('end')
            if not (isinstance(start, str) and _TIME.fullmatch(start)
                    and isinstance(end, str) and _TIME.fullmatch(end) and start < end):
                raise DiscoveryError(f'session {index} needs paired, ordered same-day HH:MM times')
            slot.update(start=start, end=end)
        if 'label' in row:
            slot['label'] = _text(row['label'], 200, 'session label')
        if 'preview' in row:
            if type(row['preview']) is not bool:
                raise DiscoveryError('session preview must be a boolean')
            slot['preview'] = row['preview']
        identity = (slot['date'], slot.get('start', ''), slot.get('end', ''), slot.get('label', ''))
        if identity in seen:
            raise DiscoveryError('sessions contain a duplicate slot')
        seen.add(identity)
        result.append((identity, slot))
    return [row for _, row in sorted(result)]


def _record(raw, reviewed, bounds, *, snapshot):
    required = {'library_id', 'title', 'source_url', 'source_kind'}
    if snapshot:
        required.add('observed_at')
    _shape(raw, required, {'profile_url', 'match_key', 'sessions', 'video', 'cancelled', *_TEXT_FIELDS},
           field='record')
    library = _enum(raw['library_id'], LIBRARY_IDS, 'library_id')
    kind = _enum(raw['source_kind'], ('organizer', 'social'), 'source_kind')
    title = _text(raw['title'], 200, 'title')
    hosts, profiles = reviewed[library]
    row = {'library_id': library, 'title': title, 'source_kind': kind}
    if kind == 'organizer':
        parts = _url(raw['source_url'])
        if parts.netloc not in hosts or 'profile_url' in raw:
            raise DiscoveryError('organizer URL must use a reviewed host and omit profile_url')
        row['source_url'] = parts.geturl()
    else:
        profile = _profile(raw.get('profile_url'))
        if profile.geturl() not in profiles:
            raise DiscoveryError('social profile is not reviewed for this library')
        row.update(source_url=_social_permalink(raw['source_url'], profile), profile_url=profile.geturl())
    if 'match_key' in raw:
        key = raw['match_key']
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise DiscoveryError('match_key needs 20 lowercase hexadecimal characters')
        row['match_key'] = key
    if 'sessions' in raw:
        row['sessions'] = _sessions(raw['sessions'], bounds)
    elif 'match_key' not in row:
        raise DiscoveryError('a new listing needs announced sessions')
    for field, limit in _TEXT_FIELDS.items():
        if field in raw:
            row[field] = _text(raw[field], limit, field, multiline=field in ('prices', 'notes', 'inventory'))
    if 'video' in raw:
        if type(raw['video']) is not bool:
            raise DiscoveryError('video must be a boolean')
        row['video'] = raw['video']
    if 'cancelled' in raw:
        if raw['cancelled'] is not True or kind != 'organizer' or 'match_key' not in row:
            raise DiscoveryError('cancellation requires true, an organizer source and an exact match key')
        row['cancelled'] = True
    if snapshot:
        _instant(raw['observed_at'], 'observed_at')
        row['observed_at'] = raw['observed_at']
    return row


def _coverage_url(value, reviewed, cited_posts):
    parts = _url(value)
    hosts, profiles = reviewed
    if parts.netloc in hosts:
        return parts.geturl()
    social = _social_parts(value)
    canonical = social.geturl()
    if canonical in profiles or canonical in cited_posts:
        return canonical
    # An attributable branded permalink may also be checked without becoming a sale record.
    for profile in profiles.values():
        if profile.netloc == 'www.instagram.com' and not social.path.startswith(profile.path + '/'):
            continue  # Generic IG permalinks require the unambiguous record/profile pair above.
        try:
            return _social_permalink(value, profile)
        except DiscoveryError:
            continue
    raise DiscoveryError('coverage URL is not reviewed for this library')


def _coverage(value, reviewed, records):
    _shape(value, LIBRARY_IDS, field='coverage')
    posts = {library: set() for library in LIBRARY_IDS}
    for row in records:
        if row['source_kind'] == 'social':
            posts[row['library_id']].add(row['source_url'])
    result = {}
    for library in LIBRARY_IDS:
        entry = _shape(value[library], ('status', 'sources'), field=f'coverage for {library}')
        status = _enum(entry['status'], ('checked', 'partial', 'unavailable'), f'coverage status for {library}')
        urls, sources = set(), []
        for raw in _array(entry['sources'], _MAX_SOURCES, f'coverage sources for {library}'):
            _shape(raw, ('url', 'status'), field='coverage source')
            url = _coverage_url(raw['url'], reviewed[library], posts[library])
            if url in urls:
                raise DiscoveryError(f'duplicate coverage URL for {library}')
            urls.add(url)
            sources.append({'url': url, 'status': _enum(raw['status'], ('checked', 'unavailable'), 'source status')})
        result[library] = {'status': status, 'sources': sources}
    return result


def _validate(value, reviewed, *, bounds=None, snapshot=False):
    fields = ('version', 'coverage', 'records', 'checked_at') if snapshot else ('version', 'coverage', 'records')
    _shape(value, fields, field='snapshot' if snapshot else 'candidate')
    if type(value['version']) is not int or value['version'] != 1:
        raise DiscoveryError('discovery version must be 1')
    records, seen = [], set()
    for index, raw in enumerate(_array(value['records'], MAX_RECORDS, 'records'), 1):
        try:
            row = _record(raw, reviewed, bounds, snapshot=snapshot)
        except DiscoveryError as exc:
            raise DiscoveryError(f'record {index}: {exc}') from exc
        key = (row.get('match_key') or match_key(row['library_id'], row), row['source_url'])
        if key in seen:
            raise DiscoveryError(f'record {index}: duplicate listing identity')
        seen.add(key)
        records.append(row)
    result = {'version': 1, 'coverage': _coverage(value['coverage'], reviewed, records), 'records': records}
    if snapshot:
        _instant(value['checked_at'], 'checked_at')
        result['checked_at'] = value['checked_at']
    return result


def _read_snapshot(fd, reviewed):
    try:
        raw = _read_json(CACHE.name, dir_fd=fd, label='discovery snapshot')
    except FileNotFoundError:
        return None
    return _validate(raw, reviewed, snapshot=True)


def read_discovery(directory):
    """Return a bounded, source-validated snapshot, or None on missing/bad data."""
    try:
        fd = os.open(Path(directory) / CACHE.parent, _DIR_FLAGS)
        try:
            return _read_snapshot(fd, _manifest())
        finally:
            os.close(fd)
    except (OSError, DiscoveryError):
        return None


def _base_listings(directory):
    # Keep this local: the renderer can read_discovery without a recursive read.
    from hub.sale_sources import read_listings

    return read_listings(directory, include_discovery=False)


def _base_events(listings):
    for library in LIBRARY_IDS:
        for row in listings.get(library, {}).get('events', ()):
            if isinstance(row, dict) and (key := match_key(library, row)):
                yield library, key, row


def _within(row, bounds):
    return any(bounds[0] <= day <= bounds[1] for day in _dates(row))


def _public_projection(row, fields):
    return {field: row[field] for field in fields if type(row.get(field)) in (str, bool)}


def context(directory, *, now=None):
    """Project public data only; compute exact base keys before clipping sessions."""
    directory = Path(directory)
    today = _clock(now).date()
    bounds = (today - _LOOKBACK, add_months(today + STALE_AFTER))
    source = _base_listings(directory)
    result = {library: {**_public_projection(source.get(library, {}), ('source_url', 'status', 'checked_at', 'note')),
                        'events': []} for library in LIBRARY_IDS}
    previous = read_discovery(directory) or {'records': []}
    base = list(_base_events(source))
    base_keys = {key for _, key, _ in base}
    extras = [(row['library_id'], key, row) for row in previous['records'] if 'match_key' not in row
              and (key := match_key(row['library_id'], row)) not in base_keys]
    for library, key, event in base + extras:
        sessions = [_public_projection(slot, ('date', 'start', 'end', 'label', 'preview'))
                    for slot in event['sessions'] if isinstance(slot, dict) and (day := _day(slot.get('date')))
                    and bounds[0] <= day <= bounds[1]]
        if sessions:
            row = _public_projection(event, ('title', 'source_url', 'video', 'source_kind', 'profile_url',
                                             'observed_at', *_TEXT_FIELDS))
            result[library]['events'].append({**row, 'match_key': key, 'sessions': sessions})
    return {'version': 1, 'today': today.isoformat(), 'earliest': bounds[0].isoformat(),
            'active_until': add_months(today).isoformat(), 'until': bounds[1].isoformat(), 'listings': result}


def _retain(row, base, earliest):
    dates = _dates(row)
    dates.extend(day for _, event in base.get(row.get('match_key'), ()) for day in _dates(event))
    if dates:
        return max(dates) >= earliest
    # A feed may temporarily lose a target. Retain the observation, but put a
    # finite upper bound on a patch's lifetime when no session can be traced.
    observed_on = _instant(row['observed_at'], 'observed_at').astimezone(LA).date()
    return observed_on >= earliest or add_months(observed_on + STALE_AFTER) >= earliest


def _merge(incoming, previous, base, bounds, instant):
    retained = {(row.get('match_key') or match_key(row['library_id'], row), row['source_url']): row
                for row in previous if _retain(row, base, bounds[0])}
    # Resolve targets against the same input view; a record cannot target one
    # that another record in this candidate claims to discover.
    before = retained.copy()
    discovered_rows = {key: row for (key, _), row in before.items() if 'match_key' not in row}
    for index, row in enumerate(incoming, 1):
        library, given_key = row['library_id'], row.get('match_key')
        key = given_key or match_key(library, row)
        observation = (key, row['source_url'])
        old = before.get(observation)
        targets = base.get(key, ())
        target = targets[0] if len(targets) == 1 else None
        discovered = discovered_rows.get(key)
        if not given_key and (targets or old or observation in retained):
            raise DiscoveryError(f'record {index}: an existing listing must use its exact match_key')
        if given_key and not ((target and target[0] == library and _within(target[1], bounds)) or
                              (not targets and discovered and discovered['library_id'] == library and _within(discovered, bounds))):
            raise DiscoveryError(f'record {index}: match_key does not identify an in-window listing for this library')
        updated = {**(old or {}), **row, 'observed_at': instant}
        if row['source_kind'] == 'organizer':
            updated.pop('profile_url', None)
        if old and old.get('cancelled') and not row.get('cancelled'):
            # A silent or social report does not reopen a cancelled sale.
            if row['source_kind'] != 'organizer' or 'sessions' not in row:
                raise DiscoveryError(f'record {index}: reinstatement needs organizer evidence with sessions')
            updated.pop('cancelled', None)
        if discovered is not None and discovered is old and not target and not row.get('cancelled'):
            updated.pop('match_key')
            updated_key = match_key(library, updated)
            updated_observation = (updated_key, updated['source_url'])
            if updated_key != key and (updated_key in base or updated_key in discovered_rows
                                       or updated_observation in retained or updated_observation in before):
                raise DiscoveryError(f'record {index}: updated listing identity conflicts with another listing')
            del retained[observation]
            observation = updated_observation
        retained[observation] = updated
    return list(retained.values())


def _atomic_write(fd, data):
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n'
    if len(payload) > MAX_BYTES:
        raise DiscoveryError(f'discovery snapshot exceeds {MAX_BYTES} bytes')
    name = f'.discovery-{secrets.token_hex(12)}.tmp'
    handle_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle_fd, 'wb') as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, CACHE.name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


def publish(directory, candidate, *, now=None):
    """Validate parsed candidate, preserve prior evidence, and atomically publish.

    Returns the saved snapshot. Raises DiscoveryError on malformed input, an
    invalid existing cache, or local write failure. Never calls the network or
    opens a patron database. Pass an aware datetime (or an LA wall time) in tests.
    """
    directory = Path(directory)
    current = _clock(now)
    today = current.date()
    bounds = (today - _LOOKBACK, add_months(today + STALE_AFTER))
    reviewed = _manifest()
    normalized = _validate(candidate, reviewed, bounds=bounds)
    base = defaultdict(list)
    for library, key, row in _base_events(_base_listings(directory)):
        base[key].append((library, row))
    public = directory / CACHE.parent
    try:
        public.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(public, _DIR_FLAGS)
        try:
            # Serialize cooperating publishers without leaving a lock file.
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = _clock(now)
            if current.date() != today:
                today = current.date()
                bounds = (today - _LOOKBACK, add_months(today + STALE_AFTER))
                normalized = _validate(candidate, reviewed, bounds=bounds)
            prior = _read_snapshot(fd, reviewed)
            snapshot = {**normalized, 'checked_at': current.isoformat(), 'records': _merge(
                normalized['records'], prior['records'] if prior else [], base, bounds, current.isoformat())}
            snapshot = _validate(snapshot, reviewed, snapshot=True)
            _atomic_write(fd, snapshot)
        finally:
            os.close(fd)
    except OSError as exc:
        raise DiscoveryError(f'cannot access discovery snapshot ({exc.strerror})') from exc
    return snapshot


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('context').add_argument('directory', type=Path, metavar='DATA_DIR')
    writer = commands.add_parser('publish')
    writer.add_argument('directory', type=Path, metavar='DATA_DIR')
    writer.add_argument('candidate', type=Path, metavar='CANDIDATE.json')
    args = parser.parse_args(argv)
    try:
        if args.command == 'context':
            result = context(args.directory)
        else:
            candidate = _read_json(args.candidate, label='candidate')
            snapshot = publish(args.directory, candidate)
            submitted = len(candidate['records'])
            complete = all(row['status'] == 'checked' and row['sources']
                           and all(source['status'] == 'checked' for source in row['sources'])
                           for row in snapshot['coverage'].values())
            result = {'checked_at': snapshot['checked_at'], 'records': len(snapshot['records']),
                      'submitted_records': submitted, 'result': 'published' if submitted else
                      ('verified_no_changes' if complete else 'no_records_reported')}
    except (DiscoveryError, OSError) as exc:
        parser.exit(1, f'sale discovery: {exc}\n')
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
