"""Connector boundary. No live library connector is implemented here.

A connector must return a COMPLETE physical loans-and-holds snapshot for ONE
library, or raise. It must bound network time, pagination and response sizes,
never log credentials, and never return a partial snapshot as complete.
"""
from dataclasses import dataclass, field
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


def require_library(library_id: str) -> str:
    if library_id not in LIBRARIES:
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


def validate_snapshot(snapshot: Snapshot) -> None:
    if not isinstance(snapshot, Snapshot):
        raise InvalidSnapshot()
    if snapshot.complete is not True:
        raise IncompleteSnapshot()
    if not isinstance(snapshot.items, tuple) or len(snapshot.items) > 10000:
        raise InvalidSnapshot()
    ids = set()
    for item in snapshot.items:
        if not isinstance(item, LibraryItem) or item.kind not in ('loan', 'hold'):
            raise InvalidSnapshot()
        for value in (item.title, item.status):
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                raise InvalidSnapshot()
        for value in (item.author, item.pickup_location, item.item_id):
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


def fetch_snapshot(library_id: str, credentials: Credentials) -> Snapshot:
    """Integration entrypoint; intentionally fails until a real connector exists."""
    require_library(library_id)
    raise ConnectorUnavailable('Live connector has not been integrated')
