"""Private, fail-closed MusicBrainz release-group artwork lookup.

Only call for confidently classified music CDs. The result represents a release
GROUP, not necessarily the library's exact edition. Set MUSICBRAINZ_CONTACT to
a real maintainer email before enabling; no calls occur without it.
"""
import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit

from hub.covers import (MAX_IMAGE, MAX_JSON, MAX_HEADERS, LOOKUP_TIMEOUT,
                        _decode_chunked, _remaining, _resolve_public, _Response,
                        eligible, jpeg_valid, normalized)

_UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
# Explicit known archive node, not a wildcard. Fail closed if archive moves it.
_NODES = {'dn711103.ca.archive.org'}
_lock = threading.Lock()
_next_request = 0.0


def _allowed_url(url):
    if not isinstance(url, str) or any(ord(c) < 33 or ord(c) > 126 for c in url):
        raise ValueError('invalid URL')
    u = urlsplit(url)
    if u.scheme != 'https' or u.username is not None or u.password is not None or u.port is not None or u.fragment:
        raise ValueError('invalid URL')
    if u.netloc == 'musicbrainz.org' and u.path == '/ws/2/release-group/' and u.query:
        pairs = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
        if (len(pairs) == 3 and {k for k, _ in pairs} == {'query', 'fmt', 'limit'}
                and dict(pairs)['fmt'] == 'json' and dict(pairs)['limit'] == '100'
                and dict(pairs)['query'].startswith('releasegroup:"')):
            return u
    if u.netloc == 'coverartarchive.org' and re.fullmatch('/release-group/' + _UUID + '/front-250', u.path) and not u.query:
        return u
    if u.netloc == 'archive.org' and re.fullmatch('/download/mbid-(' + _UUID + r')/mbid-\1-[0-9]+_thumb250\.jpg', u.path) and not u.query:
        return u
    if u.netloc in _NODES and re.fullmatch('/[0-9]{1,3}/items/mbid-(' + _UUID + r')/mbid-\1-[0-9]+_thumb250\.jpg', u.path) and not u.query:
        return u
    raise ValueError('URL not allowed')


class _PinnedClient:
    def __init__(self, deadline, user_agent):
        self.deadline = deadline
        self.user_agent = user_agent

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @contextmanager
    def stream(self, method, url, params=None, follow_redirects=False):
        if method != 'GET' or follow_redirects:
            raise ValueError('invalid request')
        u = _allowed_url(url)
        query = u.query
        if params is not None:
            if True:
                raise ValueError('invalid parameters')
            query = urlencode(params)
        target = u.path + ('?' + query if query else '')
        if len(target) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in target):
            raise ValueError('invalid request target')
        ip = _resolve_public(u.netloc, self.deadline)[0]
        body_limit = MAX_JSON if u.netloc == 'musicbrainz.org' else MAX_IMAGE
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(_remaining(self.deadline))
            sock.connect((str(ip), 443, 0, 0) if ip.version == 6 else (str(ip), 443))
            sock.settimeout(_remaining(self.deadline))
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.netloc)
            sock.settimeout(_remaining(self.deadline))
            sock.sendall(('GET ' + target + ' HTTP/1.1\r\nHost: ' + u.netloc +
                          '\r\nUser-Agent: ' + self.user_agent + '\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n').encode('ascii'))
            wire = bytearray()
            header_end = -1
            while True:
                sock.settimeout(_remaining(self.deadline))
                chunk = sock.recv(16384)
                if not chunk:
                    break
                wire.extend(chunk)
                if header_end < 0:
                    header_end = wire.find(b'\r\n\r\n')
                    if header_end < 0 and len(wire) > MAX_HEADERS:
                        raise ValueError('headers too large')
                    if header_end > MAX_HEADERS:
                        raise ValueError('headers too large')
                if len(wire) > body_limit * 2 + MAX_HEADERS:
                    raise ValueError('response too large')
            if header_end < 0:
                raise ValueError('missing headers')
            lines = bytes(wire[:header_end]).split(b'\r\n')
            status = re.fullmatch(rb'HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?', lines[0])
            if not status:
                raise ValueError('invalid status')
            headers = {}
            for line in lines[1:]:
                name, sep, value = line.partition(b':')
                if not sep or not re.fullmatch(rb'[!#$%&\'*+.^_`|~0-9A-Za-z-]+', name):
                    raise ValueError('invalid header')
                name = name.decode('ascii').lower()
                if name in headers:
                    raise ValueError('duplicate header')
                headers[name] = value.strip().decode('latin-1')
            body = bytes(wire[header_end+4:])
            transfer = headers.get('transfer-encoding', '').lower()
            if transfer:
                if transfer != 'chunked' or 'content-length' in headers:
                    raise ValueError('invalid transfer encoding')
                body = _decode_chunked(body, body_limit)
            elif 'content-length' in headers:
                length = headers['content-length']
                if not length.isascii() or not length.isdecimal() or int(length) != len(body):
                    raise ValueError('invalid content length')
            yield _Response(int(status[1]), headers, body)
        finally:
            sock.close()


def _get(client, url, limit):
    with client.stream('GET', url, follow_redirects=False) as response:
        if response.status_code in (302, 307):
            return response.status_code, response.headers.get('location'), None
        if response.status_code != 200 or response.headers.get('content-encoding', 'identity').lower().strip() != 'identity':
            return None, None, None
        data = response.body
        if len(data) > limit:
            return None, None, None
        return 200, response.headers.get('content-type', '').split(';')[0].strip().lower(), data


def _phrase(value):
    # Quoted Lucene phrases: escaping both backslashes and quotes is essential.
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _archive_target(location):
    try:
        u = _allowed_url(location)
        if u.netloc != 'archive.org':
            return None
        return u.path[len('/download/'):]
    except (ValueError, TypeError):
        return None


def _node_target(location, suffix):
    try:
        u = _allowed_url(location)
        return u.netloc in _NODES and bool(re.fullmatch(r'/[0-9]{1,3}/items/' + re.escape(suffix), u.path))
    except (ValueError, TypeError):
        return False


def lookup_music(title: str, artist: str) -> bytes | None:
    """Return a validated small JPEG or None; never expose URLs or log queries."""
    global _next_request
    contact = os.environ.get('MUSICBRAINZ_CONTACT', '')
    if not re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', contact) or len(contact) > 200:
        return None
    if not eligible({'title': title, 'author': artist}):
        return None
    # No waiting queue: concurrent/too-soon requests are skipped.
    if not _lock.acquire(blocking=False):
        return None
    try:
        now = time.monotonic()
        if now < _next_request:
            return None
        _next_request = now + 1.1
        deadline = now + LOOKUP_TIMEOUT
        query = 'releasegroup:' + _phrase(title) + ' AND artist:' + _phrase(artist)
        url = 'https://musicbrainz.org/ws/2/release-group/?' + urlencode({'query': query, 'fmt': 'json', 'limit': 100})
        with _PinnedClient(deadline, 'LibraryHub/1.0 (' + contact + ')') as client:
            status, kind, data = _get(client, url, MAX_JSON)
            if status != 200 or kind != 'application/json':
                return None
            obj = json.loads(data)
            if not isinstance(obj, dict):
                return None
            groups, count = obj.get('release-groups'), obj.get('count')
            if type(count) is not int or count < 0 or count > 100 or not isinstance(groups, list) or len(groups) != count:
                return None
            matches = set()
            for group in groups:
                if not isinstance(group, dict) or normalized(group.get('title')) != normalized(title):
                    continue
                credits = group.get('artist-credit')
                if (not isinstance(credits, list) or not credits or
                        any(not isinstance(c, dict) or not isinstance(c.get('name'), str) or
                            not isinstance(c.get('joinphrase', ''), str) for c in credits)):
                    continue
                credit = ''.join(c['name'] + c.get('joinphrase', '') for c in credits)
                if normalized(credit) != normalized(artist):
                    continue
                gid = group.get('id')
                if not isinstance(gid, str) or not re.fullmatch(_UUID, gid):
                    return None
                matches.add(gid)
            if len(matches) != 1:
                return None
            gid = next(iter(matches))
            status, location, _ = _get(client, 'https://coverartarchive.org/release-group/' + gid + '/front-250', MAX_IMAGE)
            # The CAA authenticated group endpoint chooses a representative release;
            # only its explicit redirect establishes that group-to-release mapping.
            suffix = _archive_target(location) if status == 307 else None
            if suffix is None:
                return None
            status, location, _ = _get(client, location, MAX_IMAGE)
            if status != 302 or not _node_target(location, suffix):
                return None
            status, kind, image = _get(client, location, MAX_IMAGE)
            return image if status == 200 and kind == 'image/jpeg' and image and jpeg_valid(image) else None
    except (ValueError, TypeError, KeyError, UnicodeError, OSError, subprocess.SubprocessError, TimeoutError):
        return None
    finally:
        _lock.release()
