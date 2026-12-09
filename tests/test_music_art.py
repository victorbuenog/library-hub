import ipaddress
import json
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from hub import music_art as m
from hub.covers import _Response

JPEG = (Path(__file__).parent / 'fixtures/cover.jpg').read_bytes()
GID = '48140466-cff6-3222-bd55-63c27e43190d'
RID = '76df3287-6cda-33eb-8e9a-044b5e15ffdd'
SUFFIX = f'mbid-{RID}/mbid-{RID}-829521842_thumb250.jpg'
ARCHIVE = 'https://archive.org/download/' + SUFFIX
NODE = 'https://dn711103.ca.archive.org/0/items/' + SUFFIX


def group(gid=GID, title='Dummy', artist='Portishead'):
    return {'id': gid, 'title': title, 'artist-credit': [{'name': artist}]}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv('MUSICBRAINZ_CONTACT', 'maintainer@example.org')
    monkeypatch.setattr(m, '_next_request', 0)
    state = {'groups': [group()], 'seen': [], 'archive': ARCHIVE, 'node': NODE, 'image': JPEG, 'kind': 'image/jpeg'}
    class Client:
        def __init__(self, deadline, user_agent): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        @contextmanager
        def stream(self, method, url, **kwargs):
            state['seen'].append(url)
            if url.startswith('https://musicbrainz.org/'):
                body = json.dumps({'count': len(state['groups']), 'release-groups': state['groups']}).encode()
                yield _Response(200, {'content-type': 'application/json'}, body)
            elif url.startswith('https://coverartarchive.org/'):
                yield _Response(307, {'location': state['archive']}, b'')
            elif url == state['archive']:
                yield _Response(302, {'location': state['node']}, b'')
            else:
                yield _Response(200, {'content-type': state['kind']}, state['image'])
    monkeypatch.setattr(m, '_PinnedClient', Client)
    return state


def test_success_and_exact_match(fake):
    assert m.lookup_music('Dummy', 'Portishead') == JPEG
    assert len(fake['seen']) == 4
    query = parse_qs(urlsplit(fake['seen'][0]).query)['query'][0]
    assert query == 'releasegroup:"Dummy" AND artist:"Portishead"'


def test_ambiguity_and_no_invented_match(fake, monkeypatch):
    fake['groups'].append(group('11111111-1111-1111-1111-111111111111'))
    assert m.lookup_music('Dummy', 'Portishead') is None
    assert len(fake['seen']) == 1
    monkeypatch.setattr(m, '_next_request', 0)
    fake['groups'] = [group(artist='Portishead tribute')]
    assert m.lookup_music('Dummy', 'Portishead') is None


def test_no_contact_no_call(fake, monkeypatch):
    monkeypatch.delenv('MUSICBRAINZ_CONTACT')
    assert m.lookup_music('Dummy', 'Portishead') is None
    assert not fake['seen']


@pytest.mark.parametrize('hostile', [
    'http://archive.org/download/x', 'https://archive.org.evil.test/download/x',
    'https://archive.org@evil.test/download/x', 'https://archive.org:443/download/x',
    ARCHIVE + '?x=1', ARCHIVE.replace(RID, '11111111-1111-1111-1111-111111111111', 1),
    ARCHIVE + '#fragment', 'https://127.0.0.1/x', ARCHIVE.replace('_thumb250', '_thumb500'),
])
def test_bad_redirects_are_rejected(fake, hostile):
    fake['archive'] = hostile
    assert m.lookup_music('Dummy', 'Portishead') is None
    assert len(fake['seen']) == 2


@pytest.mark.parametrize('node', [NODE.replace('dn711103.ca.archive.org', 'evil.test'), NODE.replace('/0/items/', '/1/items/').replace('829521842', '829521843'), NODE + '?x=1', NODE.replace('dn711103', 'dn711104')])
def test_bad_node_rejected(fake, node):
    fake['node'] = node
    assert m.lookup_music('Dummy', 'Portishead') is None
    assert len(fake['seen']) == 3


@pytest.mark.parametrize('kind,image', [('image/png', JPEG), ('image/jpeg', b'not jpeg'), ('image/jpeg', JPEG + b'x' * m.MAX_IMAGE)])
def test_image_validation(fake, kind, image):
    fake['kind'], fake['image'] = kind, image
    assert m.lookup_music('Dummy', 'Portishead') is None


def test_escaped_query_and_rate(fake, monkeypatch):
    fake['groups'] = []
    assert m.lookup_music('a" OR artist:*', 'artist\\name') is None
    query = parse_qs(urlsplit(fake['seen'][0]).query)['query'][0]
    assert query == 'releasegroup:"a\\" OR artist:*" AND artist:"artist\\\\name"'
    assert m.lookup_music('Dummy', 'Portishead') is None
    assert len(fake['seen']) == 1


def test_pinned_tls_and_header(monkeypatch):
    class Sock:
        def __init__(self): self.wire = b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: image/jpeg\r\n\r\nok'; self.sent = b''
        def settimeout(self, t): assert t > 0
        def connect(self, addr): self.addr = addr
        def sendall(self, data): self.sent += data
        def recv(self, n): data, self.wire = self.wire, b''; return data
        def close(self): pass
    sock = Sock(); seen = []
    monkeypatch.setattr(m, '_resolve_public', lambda host, deadline: [ipaddress.ip_address('8.8.8.8')])
    monkeypatch.setattr(m.socket, 'socket', lambda *a: sock)
    class TLS:
        def wrap_socket(self, sock, server_hostname): seen.append(server_hostname); return sock
    monkeypatch.setattr(m.ssl, 'create_default_context', TLS)
    with m._PinnedClient(time.monotonic()+2, 'LibraryHub/1.0 (maintainer@example.org)') as client:
        with client.stream('GET', 'https://coverartarchive.org/release-group/'+GID+'/front-250') as res:
            assert res.body == b'ok'
    assert sock.addr == ('8.8.8.8', 443)
    assert seen == ['coverartarchive.org']
    assert b'Host: coverartarchive.org\r\n' in sock.sent
    assert b'Cookie:' not in sock.sent and b'Authorization:' not in sock.sent
