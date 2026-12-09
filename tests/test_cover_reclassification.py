"""Synthetic regression tests for cover eligibility after snapshot changes."""
import time

import pytest

from hub.providers import LibraryItem, Snapshot
from test_covers import JPEG, cover_portal, cover_route


def item(format, scope='physical'):
    return LibraryItem('loan', 'synthetic-private-title', 'Checked out',
                       item_id='transaction-1', author='synthetic-private-author', format=format, material_scope=scope)


@pytest.mark.parametrize('original', ['BK', 'Audiobook CD'])
@pytest.mark.parametrize('changed,scope', [
    ('Music CD', 'physical'), ('DVD', 'physical'), ('CD', 'physical'),
    ('Kit', 'physical'), ('BK', 'unclassified'), ('Audiobook CD', 'unclassified'),
])
def test_reclassified_handle_rejected_even_when_cached(cover_portal, original, changed, scope):
    client, store, app, _, _, calls = cover_portal
    store.save_snapshot('paloalto', Snapshot((item(original),)))
    route = cover_route(client)
    service = app.state.covers
    token = route.rsplit('/', 1)[-1]
    with service.lock:
        key = service.handles[token][2]
        service.cache[key] = (time.monotonic(), JPEG)
    store.save_snapshot('paloalto', Snapshot((item(changed, scope),)))
    assert client.get(route).status_code == 404
    assert not calls


@pytest.mark.parametrize('original,changed', [
    ('BK', 'BK'), ('Audiobook CD', 'Audiobook CD'),
])
def test_still_eligible_handle_succeeds(cover_portal, original, changed):
    client, store, app, _, _, calls = cover_portal
    store.save_snapshot('paloalto', Snapshot((item(original),)))
    route = cover_route(client)
    store.save_snapshot('paloalto', Snapshot((item(changed),)))
    assert client.get(route).status_code == 204
    deadline = time.monotonic() + 2
    while not calls and time.monotonic() < deadline:
        time.sleep(.01)
    assert calls == [('synthetic-private-title', 'synthetic-private-author')]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        response = client.get(route)
        if response.status_code == 200:
            break
        time.sleep(.01)
    assert response.content == JPEG


@pytest.mark.parametrize('original', ['BK', 'Audiobook CD'])
@pytest.mark.parametrize('changed,scope', [('Music CD', 'physical'), ('BK', 'unclassified')])
def test_queued_handle_reclassified_before_lookup(cover_portal, original, changed, scope):
    client, store, app, _, _, calls = cover_portal
    store.save_snapshot('paloalto', Snapshot((item(original),)))
    route = cover_route(client)
    token = route.rsplit('/', 1)[-1]
    service = app.state.covers
    # Queue while holding the worker lock so reclassification precedes validation.
    with service.lock:
        service.pending.add(token)
        service.queue.put_nowait(token)
        store.save_snapshot('paloalto', Snapshot((item(changed, scope),)))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with service.lock:
            pending = token in service.pending
        if not pending:
            break
        time.sleep(.01)
    assert not pending
    assert client.get(route).status_code == 404
    assert not calls

@pytest.mark.parametrize('change', ['format', 'transaction'])
@pytest.mark.parametrize('queued', [False, True])
def test_exact_transaction_and_format_revoked(cover_portal, monkeypatch, change, queued):
    from dataclasses import replace
    from hub import covers
    from test_media_art_integration import Q
    client, store, app, _, _, calls = cover_portal
    vendor_calls = []
    monkeypatch.setattr(covers, 'lookup_syndetics', lambda *args: vendor_calls.append(args) or JPEG)
    original = replace(item('DVD'), cover_source=Q)
    other = replace(original, item_id='transaction-2')
    store.save_snapshot('paloalto', Snapshot((original, other)))
    route = cover_route(client)
    token = route.rsplit('/', 1)[-1]
    service = app.state.covers
    replacement = replace(original, format='Blu-ray') if change == 'format' else other
    with service.lock:
        if queued:
            service.pending.add(token)
            service.queue.put_nowait(token)
        store.save_snapshot('paloalto', Snapshot((replacement,)))
    if queued:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with service.lock:
                pending = token in service.pending
            if not pending:
                break
            time.sleep(.01)
        assert not pending
    assert client.get(route).status_code == 404
    assert not calls and not vendor_calls


def test_idless_item_never_gets_handle(cover_portal):
    from dataclasses import replace
    client, store, _, _, _, _ = cover_portal
    store.save_snapshot('paloalto', Snapshot((replace(item('BK'), item_id=None),)))
    assert 'data-cover-url=' not in client.get('/?view=grid').text
