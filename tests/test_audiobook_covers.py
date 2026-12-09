"""Synthetic-only coverage of conservative audiobook artwork eligibility."""
import re
import time

import pytest

from hub.media import is_explicit_audiobook
from hub.providers import LibraryItem, Snapshot
from test_covers import JPEG, cover_portal


@pytest.mark.parametrize('format', ['AUDIOBOOK', 'Audiobook CD', 'Audio Book on CD', 'Book on CD'])
def test_explicit_formats(format):
    assert is_explicit_audiobook(format)


@pytest.mark.parametrize('format', [None, 'CD', 'Music CD', 'Audio CD', 'MP3 CD', 'AB', 'DVD', 'audiobook-ish'])
def test_ambiguous_or_other_formats(format):
    assert not is_explicit_audiobook(format)


def test_grid_mixed_media_and_revocation(cover_portal):
    client, store, app, _, _, calls = cover_portal
    def item(title, format, author='Synthetic author', scope='physical'):
        return LibraryItem('loan', title, 'Checked out', item_id=title, author=author, format=format, material_scope=scope)
    rows = (
        item('Synthetic audiobook', 'Audiobook CD'),
        item('Synthetic book', 'BK'),
        item('Synthetic music', 'Music CD'),
        item('Synthetic CD', 'CD'),
        item('Synthetic video', 'DVD'),
        item('Synthetic missing author', 'Audiobook', None),
        item('Synthetic unclassified', 'Audiobook', scope='unclassified'),
        item('Synthetic other', 'Kit'),
    )
    store.save_snapshot('paloalto', Snapshot(rows))
    before = store.read_snapshot()
    page = client.get('/?view=grid')
    assert page.status_code == 200
    cards = re.findall(r'<article class="item-card">(.*?)</article>', page.text, re.S)
    assert len(cards) == len(rows)
    routes = {}
    for card in cards:
        row = next(r for r in rows if r.title in card)
        match = re.search(r'data-cover-url="(/covers/[^"]+)"', card)
        assert 'class="media-icon"' in card
        if match:
            routes[row.title] = match.group(1)
    assert set(routes) == {'Synthetic audiobook', 'Synthetic book'}
    assert not calls  # Viewing a grid alone does not invoke the lookup.
    assert store.read_snapshot() == before
    for route in routes.values():
        assert client.get(route).status_code == 204
    deadline = time.monotonic() + 10
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(.01)
    assert set(calls) == {('Synthetic audiobook', 'Synthetic author'), ('Synthetic book', 'Synthetic author')}
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        response = client.get(routes['Synthetic audiobook'])
        if response.status_code == 200:
            break
        time.sleep(.01)
    assert response.content == JPEG
    # A formerly eligible audiobook must not retain its handle after reclassification.
    store.save_snapshot('paloalto', Snapshot((item('Synthetic audiobook', 'Music CD'),)))
    assert client.get(routes['Synthetic audiobook']).status_code == 404
    assert len(calls) == 2
