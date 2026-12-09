"""Synthetic artwork integration; no account or live network access."""
import re
import time
from dataclasses import replace

import pytest
from hub import covers
from hub.providers import LibraryItem, Snapshot
from test_covers import JPEG, cover_portal, cover_route

Q = 'isbn=9780679405429/SC.GIF&client=paloaltocity&type=xw12&oclc='
Q2 = 'isbn=9780679405429/SC.GIF&client=paloaltocity&type=xw12&oclc=123'


def row(fmt='DVD', source=Q):
    return LibraryItem('loan', 'Synthetic title', 'Out', item_id='transaction-1', author='Synthetic artist', format=fmt, cover_source=source)


@pytest.mark.parametrize('fmt', ['DVD', 'Blu-ray', 'Music CD', 'BK', 'Audiobook CD', 'Kit'])
def test_syndetics_visible_and_not_leaked(cover_portal, monkeypatch, fmt):
    client, store, app, _, _, calls = cover_portal
    monkeypatch.setattr(covers, 'lookup_syndetics', lambda library, source: JPEG)
    store.save_snapshot('paloalto', Snapshot((row(fmt),)))
    page = client.get('/?view=grid')
    assert Q not in page.text and 'syndetics.com' not in page.text
    assert Q not in client.get('/api/items').text and 'cover_source' not in client.get('/api/items').text
    route = re.search(r'data-cover-url="([^"]+)"', page.text)[1]
    assert client.get(route).status_code == 204
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        r = client.get(route)
        if r.status_code == 200:
            break
        time.sleep(.01)
    assert r.content == JPEG


def test_metadata_change_and_queued_revocation(cover_portal, monkeypatch):
    client, store, app, _, _, calls = cover_portal
    looked = []
    monkeypatch.setattr(covers, 'lookup_syndetics', lambda *args: looked.append(args) or JPEG)
    store.save_snapshot('paloalto', Snapshot((row(),)))
    route = cover_route(client)
    token = route.rsplit('/', 1)[-1]
    service = app.state.covers
    with service.lock:
        service.pending.add(token)
        service.queue.put_nowait(token)
        store.save_snapshot('paloalto', Snapshot((row(source=Q2),)))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with service.lock:
            pending = token in service.pending
        if not pending:
            break
        time.sleep(.01)
    assert not pending and not looked
    assert client.get(route).status_code == 404


def test_source_validation_and_separate_keys(monkeypatch):
    base = {'library_id':'paloalto', 'title':'A', 'author':'B', 'format':'DVD', 'cover_source':Q}
    assert covers.artwork_plan(base)
    for bad in ('https://evil.example/', Q + '&secret=x', Q.replace('paloaltocity', 'sanjosepl'), Q + '#x'):
        assert covers.artwork_plan({**base, 'cover_source':bad}) is None
    for url in ('https://evil.example/index.aspx?' + Q, 'https://secure.syndetics.com:443/index.aspx?' + Q,
                'https://user@secure.syndetics.com/index.aspx?' + Q, 'https://secure.syndetics.com/index.aspx?' + Q + '&x=y'):
        with pytest.raises(ValueError):
            covers._allowed_url(url)
    assert covers.artwork_plan({**base, 'cover_source':Q}) != covers.artwork_plan({**base, 'cover_source':Q2})
    monkeypatch.delenv('MUSICBRAINZ_CONTACT', raising=False)
    assert covers.artwork_plan({**base, 'format':'Music CD', 'cover_source':None}) is None
    monkeypatch.setenv('MUSICBRAINZ_CONTACT', 'test@example.org')
    assert covers.artwork_plan({**base, 'format':'Music CD', 'cover_source':None})[2] == 'music'


def test_no_redirect_and_bad_jpeg(monkeypatch):
    class Client:
        def __init__(self, *args): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
    monkeypatch.setattr(covers, '_PinnedClient', Client)
    monkeypatch.setattr(covers, 'read_bounded', lambda *args, **kw: (b'not a jpeg', 'image/jpeg'))
    assert covers.lookup_syndetics('paloalto', Q) is None
    monkeypatch.setattr(covers, 'read_bounded', lambda *args, **kw: (JPEG, 'image/jpeg'))
    assert covers.lookup_syndetics('paloalto', Q) == JPEG
    assert covers.lookup_syndetics('sjpl', Q) is None


@pytest.mark.parametrize('fmt', ['CD', 'Audio CD', 'AUDIOCD', 'CDAUDIO', 'MP3 CD', 'AB', 'audio', 'unknown'])
def test_ambiguous_audio_never_falls_back_to_music(monkeypatch, fmt):
    monkeypatch.setenv('MUSICBRAINZ_CONTACT', 'test@example.org')
    from hub import music_art
    calls = []
    monkeypatch.setattr(music_art, 'lookup_music', lambda *args: calls.append(args))
    monkeypatch.setattr(covers, 'lookup_syndetics', lambda *args: None)
    base = {'library_id': 'paloalto', 'title': 'Synthetic', 'author': 'Artist', 'format': fmt}
    assert covers.artwork_plan(base) is None
    plan = covers.artwork_plan({**base, 'cover_source': Q})
    assert plan and plan[2] is None
    assert covers.lookup_artwork(plan) is None
    assert not calls


@pytest.mark.parametrize('fmt', ['Music CD', 'MUSIC_CD'])
def test_explicit_music_only_physical_fallback(monkeypatch, fmt):
    monkeypatch.setenv('MUSICBRAINZ_CONTACT', 'test@example.org')
    from hub import music_art
    calls = []
    monkeypatch.setattr(music_art, 'lookup_music', lambda *args: calls.append(args) or JPEG)
    base = {'library_id': 'paloalto', 'title': 'Synthetic', 'author': 'Artist', 'format': fmt}
    assert covers.lookup_artwork(covers.artwork_plan(base)) == JPEG
    assert calls == [('Synthetic', 'Artist')]
    assert covers.artwork_plan({**base, 'material_scope': 'unclassified'}) is None
    assert covers.artwork_plan({**base, 'material_scope': 'digital'}) is None


@pytest.mark.parametrize('fmt', ['Audio book', 'Audiobook CD', 'Book on CD'])
def test_explicit_audiobook_uses_book_not_music(monkeypatch, fmt):
    monkeypatch.setenv('MUSICBRAINZ_CONTACT', 'test@example.org')
    base = {'library_id': 'paloalto', 'title': 'Synthetic', 'author': 'Artist', 'format': fmt}
    assert covers.artwork_plan(base)[2] == 'book'


@pytest.mark.parametrize('changed', ['CD', 'Audio CD', 'Audiobook CD', 'DVD'])
def test_queued_music_reclassification_revokes(cover_portal, monkeypatch, changed):
    monkeypatch.setenv('MUSICBRAINZ_CONTACT', 'test@example.org')
    from hub import music_art
    looked = []
    monkeypatch.setattr(music_art, 'lookup_music', lambda *args: looked.append(args))
    client, store, app, _, _, calls = cover_portal
    store.save_snapshot('paloalto', Snapshot((row('Music CD', None),)))
    route = cover_route(client)
    token = route.rsplit('/', 1)[-1]
    service = app.state.covers
    with service.lock:
        service.pending.add(token)
        service.queue.put_nowait(token)
        store.save_snapshot('paloalto', Snapshot((row(changed, None),)))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with service.lock:
            pending = token in service.pending
        if not pending:
            break
        time.sleep(.01)
    assert not pending and not looked and not calls
    assert client.get(route).status_code == 404


def test_unclassified_vendor_source_shows_warning_without_lookup(cover_portal, monkeypatch):
    client, store, _, _, _, calls = cover_portal
    vendor_calls = []
    monkeypatch.setattr(covers, 'lookup_syndetics', lambda *args: vendor_calls.append(args))
    store.save_snapshot('paloalto', Snapshot((replace(row(), material_scope='unclassified'),)))
    page = client.get('/?view=grid').text
    assert 'Synthetic title' in page and 'Format not verified' in page
    assert 'data-cover-url=' not in page
    assert not calls and not vendor_calls
    assert covers.artwork_plan({'library_id':'paloalto', 'cover_source':Q, 'format':'DVD',
                                'material_scope':'unclassified'}) is None
