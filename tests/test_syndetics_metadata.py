"""Offline synthetic projection checks; public URL shapes separately observed."""
import json
from dataclasses import asdict
from unittest.mock import patch

import pytest

from hub.bibliocommons import _row, syndetics_source
from hub.cli import export_snapshot
from hub.providers import Credentials, LibraryItem, Snapshot, fetch_snapshot
from hub.store import Store

PREFIX = 'https://secure.syndetics.com/index.aspx?'
BOOK = 'isbn=9780679405429/SC.GIF&client=paloaltocity&type=xw12&oclc='
VIDEO = 'isbn=0883929801831/SC.GIF&client=sanjosepl&type=xw12&oclc=1393187463&upc=0883929801831'
MUSIC = 'isbn=/SC.GIF&client=sunnyvaleca&type=xw12&oclc=&upc=077774600125'


@pytest.mark.parametrize('lib,query', [('paloalto', BOOK), ('sjpl', VIDEO), ('sunnyvale', MUSIC)])
def test_observed_shapes(lib, query):
    assert syndetics_source(PREFIX + query, lib) == query
    assert syndetics_source(PREFIX + query, 'other') is None


@pytest.mark.parametrize('url', [
    'http://secure.syndetics.com/index.aspx?' + BOOK,
    'https://secure.syndetics.com:443/index.aspx?' + BOOK,
    'https://secure.syndetics.com.evil/index.aspx?' + BOOK,
    'https://secure.syndetics.com@evil/index.aspx?' + BOOK,
    'https://secure.syndetics.com/Index.aspx?' + BOOK,
    PREFIX + BOOK + '#fragment', PREFIX + BOOK + '&client=paloaltocity',
    PREFIX + BOOK + '&token=secret', PREFIX + BOOK + '&upc=1%32',
    PREFIX + BOOK.replace('SC.GIF', 'MC.GIF'),
    PREFIX + BOOK.replace('paloaltocity', 'sanjosepl'),
    PREFIX + BOOK.replace('isbn=9780679405429', 'isbn='),
    PREFIX + BOOK.replace('oclc=', 'oclc=x'),
    PREFIX + BOOK + '&upc=1&upc=2', PREFIX + BOOK + '&',
    None, {}, [], 1,
])
def test_bad_metadata_rejected(url):
    assert syndetics_source(url, 'paloalto') is None


def entities(jacket, *, kind='checkouts'):
    transaction = {'checkoutId': 'transaction', 'metadataId': 'bib', 'materialType': 'PHYSICAL',
                   'status': 'OUT', 'format': 'DVD', 'dueDate': '2026-12-01'}
    if kind == 'holds':
        transaction = {'holdsId': 'transaction', 'metadataId': 'bib', 'materialType': 'PHYSICAL',
                       'status': 'READY_FOR_PICKUP', 'pickupByDate': '2026-12-01'}
    return {kind: {'transaction': transaction}, 'bibs': {'bib': {'briefInfo': {
        'title': 'Synthetic', 'authors': [], 'format': 'DVD', 'jacket': jacket}}}}


@pytest.mark.parametrize('kind', ['checkouts', 'holds'])
def test_row_projections_and_optional_fallback(kind):
    base = 'https://paloalto.bibliocommons.com'
    row = _row('transaction', entities({'type': 'SYNDETICS', 'small': PREFIX + BOOK}, kind=kind), kind, base)
    assert row['cover_source'] == BOOK
    assert row['id'] == 'transaction'
    for jacket in (None, [], {'type': 'OTHER', 'small': PREFIX + BOOK},
                   {'type': 'SYNDETICS', 'small': PREFIX + BOOK + '&token=secret'}):
        result = _row('transaction', entities(jacket, kind=kind), kind, base)
        assert 'cover_source' not in result
        assert result['id'] == row['id']


def test_provider_projection_store_and_sanitized_export(tmp_path):
    row = _row('transaction', entities({'type': 'SYNDETICS', 'small': PREFIX + BOOK}),
               'checkouts', 'https://paloalto.bibliocommons.com')
    with patch('hub.bibliocommons.fetch', return_value={'loans': [row], 'holds': []}):
        snapshot = fetch_snapshot('paloalto', Credentials('test', 'test'))
    assert snapshot.items[0].cover_source == BOOK
    assert PREFIX not in json.dumps(asdict(snapshot.items[0]), default=str)
    store = Store(tmp_path / 'state')
    store.save_snapshot('paloalto', snapshot)
    assert store.items()[0]['cover_source'] == BOOK
    export = json.dumps(export_snapshot(store))
    assert BOOK not in export and PREFIX not in export
    assert LibraryItem('loan', 'old', 'Out').cover_source is None


def test_malformed_adapter_optional_source_does_not_fail_sync():
    row = _row('transaction', entities(None), 'checkouts', 'https://paloalto.bibliocommons.com')
    for source in ('https://evil.example/x', BOOK + '&token=secret', [], None):
        row['cover_source'] = source
        with patch('hub.bibliocommons.fetch', return_value={'loans': [row], 'holds': []}):
            snapshot = fetch_snapshot('paloalto', Credentials('test', 'test'))
        assert snapshot.items[0].cover_source is None
