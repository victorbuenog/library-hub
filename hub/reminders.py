"""Pure physical-item reminder planning over sanitized library snapshots; no I/O.

Unclassified records produce only a safety warning, never item alerts.
See docs/reminder-interface.md for schema, fingerprint, and delivery ACK rules.
"""
from datetime import date, datetime, timedelta, timezone
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import re
import unicodedata
from zoneinfo import ZoneInfo


__all__ = ['plan_reminders', 'plan_export_reminders', 'chunk_discord_text']
_LA = ZoneInfo('America/Los_Angeles')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')


class _VisibleText(HTMLParser):
    """Drop markup/attributes and script/style bodies rather than rendering HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden.append(tag)
        elif tag in ('br', 'p', 'div', 'li') and not self.hidden:
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif tag in ('p', 'div', 'li') and not self.hidden:
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _text(value):
    # Input is already sanitized metadata, not an arbitrary provider/auth payload.
    parser = _VisibleText()
    parser.feed(unescape(value))
    parser.close()
    value = ''.join(parser.parts)
    value = ''.join(' ' if unicodedata.category(c).startswith('C') else c for c in value)
    value = ' '.join(value.split()).replace('<', '‹').replace('>', '›')
    # Discord renders Markdown even for a nominal plaintext message.
    value = re.sub(r'([\\`*_~|\[\]])', r'\\\1', value)
    return value.replace('@', '@\u200b')


def _invalid():
    # Do not include raw field values in exceptions/logs.
    raise ValueError('Invalid reminder snapshot')


def _string(value, nullable=False, nonempty=False):
    if nullable and value is None:
        return value
    if not isinstance(value, str) or (nonempty and not value.strip()):
        _invalid()
    return value


def _date(value):
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        _invalid()
    try:
        return date.fromisoformat(value)
    except ValueError:
        _invalid()


def _timestamp(value):
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _records(values, kind):
    if not isinstance(values, list):
        _invalid()
    result = {}
    fields = {'id', 'title', 'due_date'} if kind == 'loan' else {
        'id', 'title', 'status', 'pickup_by', 'pickup_location'}
    for value in values:
        if not isinstance(value, dict) or not fields <= value.keys():
            _invalid()
        item = {'id': _string(value['id'], nonempty=True), 'title': _string(value['title'])}
        scope = value.get('material_scope', 'physical')
        if scope not in ('physical', 'unclassified'):
            _invalid()
        item['material_scope'] = scope
        if value.get('card_id') is not None:
            item['card_id'] = _string(value['card_id'], nonempty=True)
        if value.get('card_label') is not None:
            item['card_label'] = _string(value['card_label'], nonempty=True)
        if kind == 'loan':
            item['due_date'] = _date(value['due_date'])
        else:
            item.update(status=_string(value['status']), pickup_by=_date(value['pickup_by']),
                        pickup_location=_string(value['pickup_location'], nullable=True))
        identity = (item.get('card_id', ''), item['id'])
        if identity in result and result[identity] != item:
            _invalid()
        result[identity] = item
    return [result[key] for key in sorted(result)]


def _libraries(snapshot):
    if (not isinstance(snapshot, dict) or type(snapshot.get('schema_version')) is not int
            or snapshot['schema_version'] != 1 or not isinstance(snapshot.get('libraries'), list)):
        _invalid()
    result = {}
    fields = {'library_id', 'name', 'connected', 'last_success', 'error', 'loans', 'holds'}
    for value in snapshot['libraries']:
        if not isinstance(value, dict) or not fields <= value.keys():
            _invalid()
        library_id = _string(value['library_id'], nonempty=True)
        if library_id in result or type(value['connected']) is not bool:
            _invalid()
        result[library_id] = {
            'library_id': library_id, 'name': _string(value['name'], nonempty=True),
            'connected': value['connected'],
            'last_success': _timestamp(_string(value['last_success'], nullable=True)),
            # Presence matters; error text itself is never retained or rendered.
            'error': _string(value['error'], nullable=True) is not None,
            'loans': _records(value['loans'], 'loan'), 'holds': _records(value['holds'], 'hold'),
        }
    return [result[key] for key in sorted(result)]


def _fingerprint(*parts):
    encoded = json.dumps(['library-reminder', 1, *parts], separators=(',', ':'),
                         ensure_ascii=True).encode('utf-8')
    return 'library-reminder:v1:' + hashlib.sha256(encoded).hexdigest()


def _item_fingerprint(item, library_id, *parts):
    # Retain every legacy/default fingerprint byte-for-byte. Additional cards
    # add a separate namespace without rewriting provider transaction IDs.
    card_id = item.get('card_id')
    return _fingerprint(*parts, 'card', card_id) if card_id and card_id != library_id else _fingerprint(*parts)


def _owner_label(item):
    label = _text(item['card_label']) if item.get('card_label') else ''
    return f' [{label}]' if label else ''


def _milestone(deadline, today):
    days = (deadline - today).days
    if days in (2, 3):
        return 'day3'  # same event: day2 is only a catch-up for unACKed day3
    if days in (0, 1):
        return f'day{days}'
    if days < 0:
        return 'overdue:' + today.isoformat()
    return None


def _deadline_text(deadline, today, hold=False):
    days = (deadline - today).days
    if hold:
        if days < 0:
            return (f'pickup deadline passed ({deadline.isoformat()}); '
                    'may no longer be available; check your library account')
        label = 'pickup deadline'
    else:
        if days < 0:
            count = -days
            return f'OVERDUE by {count} day' + ('s' if count != 1 else '') + f' (due {deadline.isoformat()})'
        label = 'due'
    if days == 0:
        return f'{label} today ({deadline.isoformat()})'
    if days == 1:
        return f'{label} tomorrow ({deadline.isoformat()})'
    if days in (2, 3):
        catchup = '; catch-up' if days == 2 else ''
        return f'{label} in {days} days ({deadline.isoformat()}){catchup}'
    return f'{label} {deadline.isoformat()}'


def plan_reminders(snapshot: dict, now: datetime, delivered_fingerprints=()) -> dict:
    """Return JSON-compatible {text, fingerprints}, without mutation or delivery.

    ``now`` must be timezone-aware. ``delivered_fingerprints`` contains only
    gateway-ACKed fingerprints, not previous prepared/failed results. Full text
    is intentionally lossless; deliver ``chunk_discord_text(result['text'])``.
    """
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware datetime')
    libraries = _libraries(snapshot)
    if (not isinstance(delivered_fingerprints, (list, tuple, set, frozenset))
            or any(not isinstance(f, str) for f in delivered_fingerprints)):
        raise ValueError('Invalid delivered fingerprints')
    delivered = set(delivered_fingerprints)  # never mutate the caller's ledger
    pending = set()
    now_utc = now.astimezone(timezone.utc)
    today = now.astimezone(_LA).date()
    sections = []
    for library in libraries:
        if not library['connected']:
            continue
        library_id = library['library_id']
        success = library['last_success']
        stale = (library['error'] or success is None or success > now_utc
                 or now_utc - success > timedelta(hours=2))
        if success is None:
            checked = 'unknown (no valid successful check)'
        else:
            checked = success.astimezone(_LA).strftime('%Y-%m-%d %H:%M:%S %Z')
        stale_note = f' [STALE; last successful check: {checked}]' if stale else ''
        lines = []
        if any(item['material_scope'] == 'unclassified' for item in library['loans'] + library['holds']):
            # Informational safety warning only: never mint item fingerprints,
            # infer physical proof/deadlines, or report an all-clear for Other.
            lines.append('- WARNING: Unclassified materials are excluded from physical-item reminders; '
                         'check your library account for their format and any deadlines.')

        def add(fingerprints, line):
            fresh = set(fingerprints) - delivered - pending
            if fresh:
                pending.update(fresh)
                lines.append('- ' + line)

        if stale:
            add([_fingerprint('warning', library_id, today.isoformat())],
                f'STALE DATA: sync failed or freshness is unverified; last successful check: {checked}. '
                'Cached records may have changed; check your library account.')
        for item in library['loans']:
            if item['material_scope'] == 'unclassified':
                continue
            deadline = item['due_date']
            milestone = _milestone(deadline, today) if deadline is not None else None
            if milestone and deadline is not None:
                fp = _item_fingerprint(item, library_id, 'loan', library_id, item['id'], deadline.isoformat(), milestone)
                title = (_text(item['title']) or '[Untitled]') + _owner_label(item)
                add([fp], f'{title} — {_deadline_text(deadline, today)}; '
                    'return or check renewal availability in your library account.' + stale_note)
        for item in library['holds']:
            # Normalizer, not this planner, maps provider-specific statuses.
            if item['material_scope'] == 'unclassified' or item['status'] != 'ready':
                continue
            deadline = item['pickup_by']
            fps = [_item_fingerprint(item, library_id, 'hold-ready', library_id, item['id'])]
            milestone = _milestone(deadline, today) if deadline is not None else None
            if milestone and deadline is not None:
                fps.append(_item_fingerprint(item, library_id, 'hold-deadline', library_id, item['id'],
                                            deadline.isoformat(), milestone))
            if not (set(fps) - delivered - pending):
                continue
            title = (_text(item['title']) or '[Untitled]') + _owner_label(item)
            # Past pickup dates are warnings, not promises the item remains ready.
            prefix = 'Hold' if deadline is not None and deadline < today else 'Ready for pickup'
            detail = (_deadline_text(deadline, today, hold=True) if deadline is not None
                      else 'pickup deadline unknown; check your library account')
            location = _text(item['pickup_location']) if item['pickup_location'] else ''
            branch = f'; pickup location: {location}' if location else ''
            add(fps, f'{prefix}: {title} — {detail}{branch}.' + stale_note)
        if lines:
            name = _text(library['name']) or '[Unnamed library]'
            sections.append(name + '\n' + '\n'.join(lines))
    text = (f'Library reminders — {today.isoformat()} (America/Los_Angeles)\n\n'
            + '\n\n'.join(sections)) if sections else ''
    return {'text': text, 'fingerprints': sorted(pending)}


def plan_export_reminders(snapshot: dict, now: datetime, delivered_fingerprints=()) -> dict:
    """Adapt the documented sanitized ``hubctl export`` schema to the pure planner.

    No account is inferred empty from an unconnected or never-synced library.
    Export freshness is two hours; stale cached records remain actionable but
    are explicitly labeled. Fingerprints remain candidates until acknowledged.
    """
    def invalid():
        raise ValueError('Invalid reminder snapshot')

    if (not isinstance(snapshot, dict) or type(snapshot.get('schema_version')) is not int
            or snapshot['schema_version'] != 1 or not isinstance(snapshot.get('libraries'), list)
            or not isinstance(snapshot.get('items'), list)):
        invalid()
    libraries = {}
    required = {'library_id', 'name', 'connected', 'last_success', 'stale', 'error'}
    for lib in snapshot['libraries']:
        if not isinstance(lib, dict) or not required <= lib.keys():
            invalid()
        lid = lib['library_id']
        if not isinstance(lid, str) or not lid or lid in libraries:
            invalid()
        if type(lib['connected']) is not bool or type(lib['stale']) is not bool:
            invalid()
        if lib['error'] is not None and not isinstance(lib['error'], str):
            invalid()
        libraries[lid] = {'library_id': lid, 'name': lib['name'],
                          'connected': lib['connected'], 'last_success': lib['last_success'],
                          'error': lib['error'], 'stale': lib['stale'], 'loans': [], 'holds': []}
    for index, item in enumerate(snapshot['items']):
        fields = {'library_id', 'kind', 'title', 'status', 'due_date', 'pickup_deadline',
                  'item_id', 'pickup_location'}
        if not isinstance(item, dict) or not fields <= item.keys():
            invalid()
        lib = libraries.get(item['library_id'])
        if lib is None or item['kind'] not in ('loan', 'hold'):
            invalid()
        if item.get('material_scope', 'physical') not in ('physical', 'unclassified'):
            invalid()
        if not lib['connected']:
            continue
        ident = item['item_id']
        # Export permits unknown provider IDs; retain separate rows in this export
        # without using a title-only key that could collapse distinct copies.
        ident = ident if ident is not None else f'unknown-export-row-{index}'
        identity = {key:item[key] for key in ('card_id', 'card_label', 'material_scope') if key in item}
        if item['kind'] == 'loan':
            lib['loans'].append({'id': ident, 'title': item['title'], 'due_date': item['due_date'], **identity})
        else:
            status = item['status']
            normalized = 'ready' if isinstance(status, str) and status.casefold() in {
                'ready', 'ready for pickup'} else status
            lib['holds'].append({'id': ident, 'title': item['title'], 'status': normalized,
                                 'pickup_by': item['pickup_deadline'],
                                 'pickup_location': item['pickup_location'], **identity})
    for lib in libraries.values():
        if lib['stale']:
            lib['error'] = 'stale'
    return plan_reminders({'schema_version': 1, 'libraries': list(libraries.values())},
                          now, delivered_fingerprints)


def chunk_discord_text(text: str, limit: int = 2000) -> list[str]:
    """Lossless ordered chunks, bounded conservatively by UTF-16 code units.

    Prefer newline boundaries; split long titles rather than truncate them.
    The delivery owner must ACK the full result only after ALL chunks arrive.
    """
    if not isinstance(text, str) or type(limit) is not int or not 2 <= limit <= 2000:
        raise ValueError('Invalid Discord chunk input or limit')
    chunks = []
    start = 0
    while start < len(text):
        end = start
        units = 0
        newline = None
        while end < len(text):
            size = 2 if ord(text[end]) > 0xFFFF else 1
            if units + size > limit:
                break
            units += size
            end += 1
            if text[end - 1] == '\n':
                newline = end
        cut = newline if end < len(text) and newline is not None else end
        chunks.append(text[start:cut])
        start = cut
    return chunks
