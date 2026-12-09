"""Validated complete-account boundary for registry-selected providers.

Connectors return COMPLETE loans-and-holds snapshots for ONE library, or raise.
Reviewed physical items are the default. User-approved unresolved Vega materials
are explicitly unclassified, never inferred physical; consumers must warn and
exclude them from physical-only reminders. Authentication, schema and collection
completeness failures still fail closed. No example production data is returned.
"""
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Protocol, Literal
from zoneinfo import ZoneInfo

LIBRARIES = {
    'paloalto': 'Palo Alto City Library',
    'sjpl': 'San José Public Library',
    'sunnyvale': 'Sunnyvale Public Library',
}
LA = ZoneInfo('America/Los_Angeles')


class HubError(Exception):
    """A safe error code, not a vehicle for provider response text."""


class UnknownLibrary(HubError):
    pass


class NotConfigured(HubError):
    pass


class ConnectorUnavailable(HubError):
    pass


class IncompleteSnapshot(HubError):
    pass


class InvalidSnapshot(HubError):
    pass


def require_library(library_id: str, libraries=None) -> str:
    registry = LIBRARIES if libraries is None else libraries
    if not isinstance(library_id, str) or library_id not in registry:
        raise UnknownLibrary('Unsupported library identifier')
    return library_id


@dataclass(frozen=True)
class Credentials:
    card_number: str = field(repr=False)
    pin: str = field(repr=False)


@dataclass(frozen=True)
class LibraryItem:
    kind: Literal['loan', 'hold']
    title: str
    status: str
    due_date: date | None = None
    pickup_deadline: date | None = None
    item_id: str | None = None
    author: str | None = None
    pickup_location: str | None = None
    queue_position: int | None = None
    format: str | None = None
    source_url: str | None = None
    material_scope: Literal['physical', 'unclassified'] = 'physical'
    # Validated Syndetics query component, never a URL or credential. Optional
    # so existing constructors and persisted snapshots remain compatible.
    cover_source: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Snapshot:
    items: tuple[LibraryItem, ...]
    complete: bool = True


class Connector(Protocol):
    def __call__(self, library_id: str, credentials: Credentials) -> Snapshot: ...


def local_date(value: date | datetime | str) -> date:
    """Normalize a library calendar date, never shift a date-only value via UTC."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('Datetime must include a timezone')
        return value.astimezone(LA).date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def validate_snapshot(snapshot: Snapshot, *, library_id: str | None = None) -> Snapshot:
    if not isinstance(snapshot, Snapshot):
        raise InvalidSnapshot()
    if snapshot.complete is not True:
        raise IncompleteSnapshot()
    if not isinstance(snapshot.items, tuple) or len(snapshot.items) > 10000:
        raise InvalidSnapshot()
    ids = set()
    cleaned = []
    for item in snapshot.items:
        if not isinstance(item, LibraryItem) or item.kind not in ('loan', 'hold'):
            raise InvalidSnapshot()
        if item.material_scope not in ('physical', 'unclassified'):
            raise InvalidSnapshot()
        if item.cover_source is not None:
            from hub.bibliocommons import syndetics_source
            libraries = (library_id,) if library_id is not None else ('paloalto', 'sjpl', 'sunnyvale')
            source = item.cover_source
            if (not isinstance(source, str) or not any(
                    syndetics_source('https://secure.syndetics.com/index.aspx?' + source, lib)
                    == source for lib in libraries)):
                item = replace(item, cover_source=None)
        for value in (item.title, item.status):
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                raise InvalidSnapshot()
        for value in (item.author, item.pickup_location, item.item_id, item.format, item.source_url):
            if value is not None and (not isinstance(value, str) or len(value) > 2000):
                raise InvalidSnapshot()
        for value in (item.due_date, item.pickup_deadline):
            if value is not None and type(value) is not date:
                raise InvalidSnapshot()
        if (item.kind == 'loan' and item.pickup_deadline is not None) or (item.kind == 'hold' and item.due_date is not None):
            raise InvalidSnapshot()
        if item.queue_position is not None and (type(item.queue_position) is not int or item.queue_position < 0):
            raise InvalidSnapshot()
        if item.item_id is not None:
            key = (item.kind, item.item_id)
            if key in ids:
                raise InvalidSnapshot()
            ids.add(key)
        cleaned.append(item)
    return replace(snapshot, items=tuple(cleaned))


def fetch_snapshot(library_id: str, credentials: Credentials, *, libraries=None, catalogs=None) -> Snapshot:
    """Adapt the strict real connector; no live authenticated validation claimed."""
    require_library(library_id, libraries)
    from hub.libraries import validate_catalog_spec
    if catalogs is None:
        # Legacy callers explicitly registered only BC catalog IDs.
        spec = validate_catalog_spec(library_id, 'bibliocommons', f'https://{library_id}.bibliocommons.com')
    else:
        if not isinstance(catalogs, dict) or library_id not in catalogs:
            raise UnknownLibrary('Unsupported library identifier')
        entry = catalogs[library_id]
        if not isinstance(entry, dict) or set(entry) != {'provider', 'catalog_url'}:
            raise ValueError('Invalid catalog registry binding')
        spec = validate_catalog_spec(library_id, entry['provider'], entry['catalog_url'])
    if spec['provider'] == 'vega':
        from hub import vega
        try:
            snapshot = vega.fetch(credentials.card_number, credentials.pin, catalog_url=spec['catalog_url'])
        except vega.ConnectorError:
            raise ConnectorUnavailable('Library connector could not complete the request') from None
        return validate_snapshot(snapshot, library_id=library_id)
    try:
        from hub import bibliocommons
    except ImportError:
        raise ConnectorUnavailable('Connector module is unavailable') from None
    try:
        result = bibliocommons.fetch(library_id, credentials.card_number, credentials.pin)
    except bibliocommons.ConnectorError:
        # Do not expose upstream content or arbitrary exception messages.
        raise ConnectorUnavailable('Library connector could not complete the request') from None
    if not isinstance(result, dict) or set(result) != {'loans', 'holds'}:
        raise InvalidSnapshot()
    if not all(isinstance(result[key], list) for key in ('loans', 'holds')):
        raise InvalidSnapshot()
    if sum(len(result[key]) for key in ('loans', 'holds')) > 10000:
        raise InvalidSnapshot()
    items = []
    required = {'id','title','author','due_date','pickup_by','pickup_location','status','format','source_url'}

    def calendar(value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise InvalidSnapshot()
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise InvalidSnapshot()
        return parsed

    for collection, kind, route in (('loans', 'loan', 'checkedout'), ('holds', 'hold', 'holds')):
        for row in result[collection]:
            if not isinstance(row, dict) or not required.issubset(row):
                raise InvalidSnapshot()
            if not isinstance(row['format'], str) or not row['format'].strip() or not isinstance(row['status'], str):
                raise InvalidSnapshot()
            format_code = row['format'].upper().replace('_','').replace('-','').replace(' ','')
            if format_code in {'EBOOK','EBOOKS','EAUDIO','EAUDIOBOOK','DIGITAL','STREAMINGVIDEO','VIDEODOWNLOAD','MUSICDOWNLOAD'}:
                raise InvalidSnapshot()
            canonical_source = f'https://{library_id}.bibliocommons.com/v2/{route}'
            if row['source_url'] != canonical_source:
                raise InvalidSnapshot()
            if (kind == 'loan' and row['pickup_by'] is not None) or (kind == 'hold' and row['due_date'] is not None):
                raise InvalidSnapshot()
            try:
                source = row.get('cover_source')
                if isinstance(source, str):
                    from hub.bibliocommons import syndetics_source
                    source = syndetics_source('https://secure.syndetics.com/index.aspx?' + source, library_id)
                else:
                    source = None
                item = LibraryItem(
                    kind=kind, title=row['title'], status=row['status'].replace('_',' ').title(),
                    due_date=calendar(row['due_date']), pickup_deadline=calendar(row['pickup_by']),
                    item_id=row['id'], author=row['author'], pickup_location=row['pickup_location'],
                    format=row['format'], source_url=canonical_source, cover_source=source,
                )
            except (ValueError, TypeError):
                raise InvalidSnapshot() from None
            items.append(item)
    snapshot = Snapshot(tuple(items))
    return validate_snapshot(snapshot, library_id=library_id)
