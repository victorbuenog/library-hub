"""Bounded, best-effort Open Library cover lookups for viewed book tiles.

Opaque handles remain process-local; successful thumbnails may be cached privately
on disk. Neither snapshots nor the database are modified. No third-party URL reaches a browser.
"""
import hashlib
import hmac
import fcntl
import stat
import os
import json
import ipaddress
import socket
import ssl
import subprocess
from contextlib import contextmanager
import logging
import queue
import re
import secrets
import threading
import time
import unicodedata
from collections import OrderedDict
from contextvars import ContextVar
from urllib.parse import urlsplit, urlencode

from hub.bibliocommons import syndetics_source
from hub.media import media_category, is_explicit_audiobook

import httpx

MAX_IMAGE = 512 * 1024
MAX_JSON = 128 * 1024
TTL = 3600


_PRIVATE_LOGS = ContextVar('cover_private_http_logs', default=False)


class _PrivateRequestFilter(logging.Filter):
    def filter(self, record):
        return not _PRIVATE_LOGS.get()


for _name in ('httpx', 'httpcore', 'httpcore.connection', 'httpcore.http11',
              'httpcore.http2', 'httpcore.proxy', 'httpcore.socks'):
    logging.getLogger(_name).addFilter(_PrivateRequestFilter())


def archive_redirect(url, cover, archive_path=None):
    """Accept only the observed two-hop archive layout, with matching ID."""
    if not isinstance(url, str) or any(ord(c) < 33 or ord(c) == 127 for c in url):
        return None
    try:
        u = urlsplit(url)
        if u.scheme != 'https' or u.username is not None or u.password is not None or u.port is not None or u.fragment:
            return None
        padded = f'{cover:010d}'
        if archive_path is None:
            m = re.fullmatch(r'/download/(s_covers_[0-9]{4})/\1_([0-9]{2})\.zip/([0-9]{10})-S\.jpg', u.path)
            if u.netloc != 'archive.org' or u.query or not m or m[3] != padded:
                return None
            return f'{m[1]}/{m[1]}_{m[2]}.zip'
        if u.netloc not in {'ia903209.us.archive.org', 'ia803209.us.archive.org', 'ia600503.us.archive.org', 'ia800503.us.archive.org'} or u.path != '/view_archive.php':
            return None
        if not re.fullmatch(r'archive=/[0-9]{1,3}/items/' + re.escape(archive_path) + r'&file=' + padded + r'-S\.jpg', u.query):
            return None
        return archive_path
    except ValueError:
        return None


def normalized(value):
    if not isinstance(value, str):
        return ''
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in unicodedata.normalize('NFKC', value).casefold()).split())


def eligible(item):
    title, author = item.get('title'), item.get('author')
    return (isinstance(title, str) and isinstance(author, str) and 0 < len(title) <= 300
            and 0 < len(author) <= 200 and bool(normalized(title)) and bool(normalized(author))
            and normalized(author) not in {'unknown', 'unknown author', 'anonymous', 'n a'})


def artwork_plan(item):
    """Build an immutable, validated backend-only lookup plan."""
    if item.get('material_scope', 'physical') != 'physical':
        return None
    source = item.get('cover_source')
    library = item.get('library_id')
    if not isinstance(source, str) or syndetics_source(
            'https://secure.syndetics.com/index.aspx?' + source, library) != source:
        source = None
    scope = item.get('material_scope', 'physical')
    category = media_category(item.get('format'))
    fallback = None
    if scope == 'physical' and eligible(item):
        if category == 'books' or (category == 'audio' and is_explicit_audiobook(item.get('format'))):
            fallback = 'book'
        elif category == 'audio' and str(item.get('format', '')).strip().upper().replace('_', '').replace('-', '').replace(' ', '') == 'MUSICCD':
            contact = os.environ.get('MUSICBRAINZ_CONTACT', '')
            if len(contact) <= 200 and re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', contact):
                fallback = 'music'
        # Preserve the original service API for callers without a format.
        elif 'format' not in item and 'library_id' not in item:
            fallback = 'book'
    return (library, source, fallback, item.get('title'), item.get('author'), category if source else fallback) if source or fallback else None


def lookup_syndetics(library, source):
    if not isinstance(source, str) or syndetics_source('https://secure.syndetics.com/index.aspx?' + source, library) != source:
        return None
    try:
        with _PinnedClient(time.monotonic() + LOOKUP_TIMEOUT) as client:
            image, kind = read_bounded(client, 'https://secure.syndetics.com/index.aspx?' + source, limit=MAX_IMAGE)
            return image if kind == 'image/jpeg' and image and jpeg_valid(image) else None
    except (ValueError, TypeError, UnicodeError, OSError, subprocess.SubprocessError):
        return None


def lookup_artwork(plan, stop_event=None):
    library, source, fallback, title, author, _kind = plan
    image = lookup_syndetics(library, source) if source else None
    if image is not None or (stop_event is not None and stop_event.is_set()):
        return image
    if fallback == 'book':
        return lookup(title, author)
    if fallback == 'music':
        from hub.music_art import lookup_music
        return lookup_music(title, author)
    return None


def jpeg_valid(data):
    """Check JPEG framing, marker lengths and dimensions; browser performs decode."""
    if len(data) < 32 or len(data) > MAX_IMAGE or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
        return False
    pos, dimensions, scan = 2, False, False
    while pos < len(data) - 2:
        if data[pos] != 255:
            return False
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos >= len(data):
            return False
        marker = data[pos]
        pos += 1
        if marker in (0xd8, 0xd9, 0x00) or 0xd0 <= marker <= 0xd7:
            return False
        if pos + 2 > len(data):
            return False
        size = int.from_bytes(data[pos:pos+2], 'big')
        if size < 2 or pos + size > len(data) - 2:
            return False
        if marker in (0xc0, 0xc1, 0xc2):
            if size < 11:
                return False
            height = int.from_bytes(data[pos+3:pos+5], 'big')
            width = int.from_bytes(data[pos+5:pos+7], 'big')
            if not (2 <= width <= 2000 and 2 <= height <= 2000 and width * height <= 4_000_000):
                return False
            dimensions = True
        if marker == 0xda:
            scan = True
            # Entropy bytes may contain escaped markers. Require at least one
            # scan byte; the browser's native JPEG decoder validates the rest.
            return dimensions and scan and pos + size < len(data) - 2
        pos += size
    return False


LOOKUP_TIMEOUT = 12.0
MAX_HEADERS = 32 * 1024


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('cover lookup deadline')
    return remaining


def _resolve_public(host, deadline):
    # NSS lookup is isolated in one short-lived process, killed by run on timeout.
    result = subprocess.run(['getent', 'ahosts', host], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=_remaining(deadline),
                            check=True)
    if len(result.stdout) > 65536:
        raise ValueError('oversized DNS result')
    addresses = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if not fields:
            continue
        ip = ipaddress.ip_address(fields[0].decode('ascii'))
        if not ip.is_global or getattr(ip, 'ipv4_mapped', None) is not None:
            raise ValueError('non-public DNS address')
        if ip not in addresses:
            addresses.append(ip)
    if not addresses:
        raise ValueError('no DNS address')
    return addresses


def _allowed_url(url):
    u = urlsplit(url)
    if u.scheme != 'https' or u.username is not None or u.password is not None or u.port is not None or u.fragment:
        raise ValueError('invalid cover URL')
    host = u.netloc
    allowed = (host == 'secure.syndetics.com' and u.path == '/index.aspx' and any(
                   syndetics_source(url, lib) == u.query for lib in ('paloalto', 'sjpl', 'sunnyvale')) or
               host == 'openlibrary.org' and u.path == '/search.json' or
               host == 'covers.openlibrary.org' and re.fullmatch(r'/b/id/[1-9][0-9]*-S\.jpg', u.path) and u.query == 'default=false' or
               host == 'archive.org' and re.fullmatch(r'/download/s_covers_[0-9]{4}/s_covers_[0-9]{4}_[0-9]{2}\.zip/[0-9]{10}-S\.jpg', u.path) and not u.query or
               host in {'ia903209.us.archive.org', 'ia803209.us.archive.org', 'ia600503.us.archive.org', 'ia800503.us.archive.org'} and u.path == '/view_archive.php' and re.fullmatch(r'archive=/[0-9]{1,3}/items/s_covers_[0-9]{4}/s_covers_[0-9]{4}_[0-9]{2}\.zip&file=[0-9]{10}-S\.jpg', u.query))
    if not allowed:
        raise ValueError('cover URL not allowed')
    return u


def _decode_chunked(body, limit):
    out = bytearray()
    while True:
        end = body.find(b'\r\n')
        if end < 0 or end > 128:
            raise ValueError('invalid chunk')
        line, body = body[:end], body[end+2:]
        size_text = line.split(b';', 1)[0]
        if not re.fullmatch(b'[0-9a-fA-F]+', size_text):
            raise ValueError('invalid chunk length')
        size = int(size_text, 16)
        if size == 0:
            if not body.startswith(b'\r\n'):
                raise ValueError('unsupported trailers')
            return bytes(out)
        if size > limit - len(out) or len(body) < size + 2 or body[size:size+2] != b'\r\n':
            raise ValueError('invalid or oversized chunk')
        out.extend(body[:size])
        body = body[size+2:]


class _Response:
    def __init__(self, status, headers, body):
        self.status_code, self.headers, self.body = status, headers, body

    def iter_bytes(self):
        yield self.body


class _PinnedClient:
    def __init__(self, deadline):
        self.deadline = deadline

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
            if u.netloc != 'openlibrary.org' or query:
                raise ValueError('invalid parameters')
            query = urlencode(params)
        target = u.path + ('?' + query if query else '')
        if len(target) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in target):
            raise ValueError('invalid request target')
        ip = _resolve_public(u.netloc, self.deadline)[0]
        body_limit = MAX_JSON if u.netloc == 'openlibrary.org' else MAX_IMAGE
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(_remaining(self.deadline))
            sock.connect((str(ip), 443, 0, 0) if ip.version == 6 else (str(ip), 443))
            sock.settimeout(_remaining(self.deadline))
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.netloc)
            sock.settimeout(_remaining(self.deadline))
            sock.sendall(('GET ' + target + ' HTTP/1.1\r\nHost: ' + u.netloc +
                          '\r\nUser-Agent: LibraryHub/1.0\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n').encode('ascii'))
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

def read_bounded(client, url, *, params=None, limit, cover=None):
    # No automatic redirects: unknown origins and paths fail closed.
    with client.stream('GET', url, params=params, follow_redirects=False) as response:
        if response.status_code in (301, 302, 303, 307, 308) and cover is not None:
            location = response.headers.get('location')
            archive_path = archive_redirect(location, cover)
            if not archive_path:
                return None, None
            return read_archive(client, location, cover, archive_path, limit)
        if response.status_code != 200:
            return None, None
        if response.headers.get('content-encoding', 'identity').lower().strip() != 'identity':
            return None, None
        length = response.headers.get('content-length')
        if length and (not length.isdecimal() or int(length) > limit):
            return None, None
        started = time.monotonic()
        result = bytearray()
        for chunk in response.iter_bytes():
            result.extend(chunk)
            if len(result) > limit or time.monotonic() - started > 8:
                return None, None
        return bytes(result), response.headers.get('content-type', '').split(';')[0].strip().lower()


def read_archive(client, url, cover, archive_path, limit):
    with client.stream('GET', url, follow_redirects=False) as response:
        if response.status_code not in (301, 302, 303, 307, 308):
            return None, None
        target = response.headers.get('location')
        if not archive_redirect(target, cover, archive_path):
            return None, None
    return read_bounded(client, target, limit=limit)


def lookup(title, author):
    token = _PRIVATE_LOGS.set(True)
    try:
        return _lookup(title, author)
    finally:
        _PRIVATE_LOGS.reset(token)


def _lookup(title, author):
    try:
        with _PinnedClient(time.monotonic() + LOOKUP_TIMEOUT) as client:
            data, content_type = read_bounded(client, 'https://openlibrary.org/search.json', params={
                'title': title, 'author': author, 'fields': 'key,title,author_name,cover_i', 'limit': 20}, limit=MAX_JSON)
            if content_type != 'application/json' or data is None:
                return None
            result = json.loads(data)
            docs = result.get('docs') if isinstance(result, dict) else None
            found = result.get('numFound') if isinstance(result, dict) else None
            if type(found) is not int or found > 20 or found < 0 or not isinstance(docs, list) or len(docs) != found:
                return None
            matches = {}
            for doc in docs:
                if not isinstance(doc, dict) or normalized(doc.get('title')) != normalized(title):
                    continue
                authors = doc.get('author_name')
                key = doc.get('key')
                if (not isinstance(authors, list) or not any(normalized(a) == normalized(author) for a in authors)
                        or not isinstance(key, str) or not re.fullmatch(r'/works/OL[1-9][0-9]*W', key)):
                    continue
                matches[key] = doc.get('cover_i')
            if len(matches) != 1:
                return None
            cover = next(iter(matches.values()))
            if type(cover) is not int or not 0 < cover <= 2_147_483_647:
                return None
            image, kind = read_bounded(client, f'https://covers.openlibrary.org/b/id/{cover}-S.jpg?default=false', limit=MAX_IMAGE, cover=cover)
            return image if kind == 'image/jpeg' and image and jpeg_valid(image) else None
    except (httpx.HTTPError, ValueError, TypeError, UnicodeError, OSError, subprocess.SubprocessError):
        return None


def active_cover_plans(store):
    # Include paused/hidden cards: their saved lists are still retained.
    return {plan for item in store.read_snapshot(include_disabled=True)['items']
            if item.get('kind') in ('loan', 'hold')
            for plan in [artwork_plan(item)] if plan is not None}


class PrivateCoverCache:
    """Private bounded cache; filenames contain only keyed digests."""
    MAX_FILES = 4096
    MAX_BYTES = 2 * 1024 * 1024 * 1024
    MAX_AGE = 21 * 86400
    HEADER = 40

    def __init__(self, data_dir):
        self.fd = None
        self.key = None
        self.lock = threading.Lock()
        try:
            parent = os.open(data_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                self._private_dir(parent)
                try:
                    os.mkdir('cover-cache', 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                self.fd = os.open('cover-cache', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                self._private_dir(self.fd)
            finally:
                os.close(parent)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                keyfd = os.open('.key', flags, dir_fd=self.fd)
            except FileNotFoundError:
                try:
                    keyfd = os.open('.key', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
                    try:
                        os.fchmod(keyfd, 0o600)
                        key = secrets.token_bytes(32)
                        if os.write(keyfd, key) != len(key):
                            raise OSError('short key write')
                        os.fsync(keyfd)
                    finally:
                        os.close(keyfd)
                except FileExistsError:
                    pass
                keyfd = os.open('.key', flags, dir_fd=self.fd)
            try:
                self._private_file(keyfd, 32)
                key = os.read(keyfd, 33)
                if len(key) != 32:
                    raise ValueError('invalid key')
                self.key = key
            finally:
                os.close(keyfd)
        except (OSError, ValueError):
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None

    @staticmethod
    def _private_dir(fd):
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('unsafe cache directory')

    @staticmethod
    def _private_file(fd, maximum):
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > maximum):
            raise ValueError('unsafe cache file')
        return info

    def _identity(self, plan):
        digest = hmac.new(self.key, repr(plan).encode('utf-8'), hashlib.sha256).digest()
        return digest, digest.hex()

    def get(self, plan):
        if self.fd is None:
            return None
        try:
            digest, name = self._identity(plan)
            with self.lock, self._exclusive():
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
                try:
                    info = self._private_file(fd, MAX_IMAGE + self.HEADER)
                    if not (0 <= time.time() - info.st_mtime < self.MAX_AGE):
                        return None
                    data = bytearray()
                    while len(data) <= MAX_IMAGE + self.HEADER:
                        chunk = os.read(fd, MAX_IMAGE + self.HEADER + 1 - len(data))
                        if not chunk:
                            break
                        data.extend(chunk)
                    if len(data) < self.HEADER or not hmac.compare_digest(data[:32], digest):
                        return None
                    created = int.from_bytes(data[32:40], 'big')
                    if not 0 <= time.time() - created < self.MAX_AGE:
                        return None
                    image = bytes(data[self.HEADER:])
                    return image if jpeg_valid(image) and not self._blocked(digest, image) else None
                finally:
                    os.close(fd)
        except (OSError, ValueError, UnicodeError):
            return None

    @contextmanager
    def _exclusive(self):
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)

    def _entries(self):
        # Refuse a suspiciously large directory instead of unbounded work.
        names = []
        with os.scandir(self.fd) as entries:
            for entry in entries:
                if len(names) >= self.MAX_FILES * 2:
                    raise ValueError('cache directory too large')
                names.append(entry.name)
        return names

    def _remove_regular(self, name):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
            try:
                self._private_file(fd, MAX_IMAGE + self.HEADER)
            finally:
                os.close(fd)
            os.unlink(name, dir_fd=self.fd)
        except (OSError, ValueError):
            pass

    BAD_LIMIT = 4096
    BAD_RECORD = 72

    def _bad_records(self):
        try:
            fd = os.open('.bad', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return []
        try:
            self._private_file(fd, self.BAD_LIMIT * self.BAD_RECORD)
            data = bytearray()
            while len(data) <= self.BAD_LIMIT * self.BAD_RECORD:
                part = os.read(fd, self.BAD_LIMIT * self.BAD_RECORD + 1 - len(data))
                if not part:
                    break
                data.extend(part)
            if len(data) % self.BAD_RECORD or len(data) > self.BAD_LIMIT * self.BAD_RECORD:
                raise ValueError('invalid tombstones')
            now = time.time()
            return [bytes(data[i:i+self.BAD_RECORD]) for i in range(0, len(data), self.BAD_RECORD)
                    if now - int.from_bytes(data[i+64:i+72], 'big') < self.MAX_AGE]
        finally:
            os.close(fd)

    def _blocked(self, identity, image):
        pair = identity + hashlib.sha256(image).digest()
        return any(hmac.compare_digest(record[:64], pair) for record in self._bad_records())

    def allowed(self, plan, image):
        if self.fd is None:
            return True
        try:
            identity, _ = self._identity(plan)
            with self.lock, self._exclusive():
                return not self._blocked(identity, image)
        except (OSError, ValueError, UnicodeError):
            return False

    def discard_image(self, plan, image_digest):
        """Persist a bounded tombstone before acknowledging a report."""
        if self.fd is None:
            return False
        try:
            identity, name = self._identity(plan)
            pair = identity + bytes.fromhex(image_digest)
            with self.lock, self._exclusive():
                records = self._bad_records()
                if not any(hmac.compare_digest(r[:64], pair) for r in records):
                    if len(records) >= self.BAD_LIMIT:
                        return False
                    records.append(pair + int(time.time()).to_bytes(8, 'big'))
                    self._remove_regular('.bad-tmp')
                    fd = os.open('.bad-tmp', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
                    try:
                        data = b''.join(records)
                        while data:
                            written = os.write(fd, data)
                            if not written:
                                raise OSError('short tombstone write')
                            data = data[written:]
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    os.replace('.bad-tmp', '.bad', src_dir_fd=self.fd, dst_dir_fd=self.fd)
                # Also retry directory sync if an earlier attempt failed after rename.
                os.fsync(self.fd)
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
                except FileNotFoundError:
                    return True
                try:
                    self._private_file(fd, MAX_IMAGE + self.HEADER)
                    data = bytearray()
                    while len(data) <= MAX_IMAGE + self.HEADER:
                        part = os.read(fd, MAX_IMAGE + self.HEADER + 1 - len(data))
                        if not part:
                            break
                        data.extend(part)
                    if (len(data) >= self.HEADER and hmac.compare_digest(data[:32], identity)
                            and hmac.compare_digest(hashlib.sha256(data[self.HEADER:]).hexdigest(), image_digest)):
                        os.unlink(name, dir_fd=self.fd)
                        os.fsync(self.fd)
                finally:
                    os.close(fd)
            return True
        except (OSError, ValueError, UnicodeError, OverflowError):
            return False

    def reconcile(self, plans):
        """Drop expired and unreferenced entries; caller serializes snapshots."""
        if self.fd is None:
            return
        try:
            active = {self._identity(plan)[1] for plan in plans if plan is not None}
            with self.lock, self._exclusive():
                for name in self._entries():
                    if name == '.tmp':
                        self._remove_regular(name)
                        continue
                    # Two-digit names are obsolete direct-map entries from staging.
                    if not re.fullmatch(r'(?:[0-9a-f]{64}|[0-9a-f]{2})', name):
                        continue
                    if len(name) == 2 or name not in active:
                        self._remove_regular(name)
                        continue
                    try:
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
                        try:
                            info = self._private_file(fd, MAX_IMAGE + self.HEADER)
                            header = os.read(fd, self.HEADER)
                            age = time.time() - int.from_bytes(header[32:40], 'big')
                            expired = (len(header) != self.HEADER or header[:32].hex() != name or
                                       not 0 <= age < self.MAX_AGE or
                                       not 0 <= time.time() - info.st_mtime < self.MAX_AGE)
                        finally:
                            os.close(fd)
                        if expired:
                            self._remove_regular(name)
                    except (OSError, ValueError):
                        pass
        except (OSError, ValueError, UnicodeError):
            pass

    def put(self, plan, image):
        if self.fd is None or not image or not jpeg_valid(image):
            return
        try:
            digest, name = self._identity(plan)
            with self.lock, self._exclusive():
                if self._blocked(digest, image):
                    return
                names = self._entries()
                occupied = [n for n in names if re.fullmatch(r'[0-9a-f]{64}', n)]
                sizes = 0
                for existing in occupied:
                    info = os.stat(existing, dir_fd=self.fd, follow_symlinks=False)
                    sizes += info.st_size
                old_size = 0
                if name in occupied:
                    old_size = os.stat(name, dir_fd=self.fd, follow_symlinks=False).st_size
                if ((name not in occupied and len(occupied) >= self.MAX_FILES) or
                        sizes - old_size + len(image) + self.HEADER > self.MAX_BYTES):
                    return  # No routine eviction of still-active covers.
                # A single fixed staging name bounds crash leftovers; unlink never follows links.
                self._remove_regular('.tmp')
                fd = os.open('.tmp', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
                try:
                    os.fchmod(fd, 0o600)
                    data = digest + int(time.time()).to_bytes(8, 'big') + image
                    while data:
                        written = os.write(fd, data)
                        if not written:
                            raise OSError('short cache write')
                        data = data[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace('.tmp', name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except (OSError, ValueError, UnicodeError, OverflowError):
            pass

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class CoverService:
    # Reuse identical session grids; bound distinct grids per session and globally.
    PAGE_LIMIT = 64
    SESSION_PAGE_LIMIT = 8
    PAGE_SIZE = 1000

    def __init__(self, data_dir=None, store=None):
        self.store = store
        self.disk = PrivateCoverCache(data_dir) if data_dir is not None else None
        self.lock = threading.Lock()
        self.handles = OrderedDict()
        self.pages = {}
        self.page_keys = {}
        self.page_slots = {}
        self.cache = OrderedDict()
        self.bad = OrderedDict()
        self.pending = set()
        self.queue = queue.Queue(maxsize=32)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._worker, name='cover-worker', daemon=True)
        self.thread.start()

    def _drop_page(self, page):
        self.pages.pop(page, None)
        self.page_keys.pop(page, None)
        for key, token in list(self.page_slots.items()):
            if key[0] == page:
                del self.page_slots[key]
        for token, entry in list(self.handles.items()):
            if entry[0] == page:
                del self.handles[token]

    def _purge(self):
        now = time.monotonic()
        for pair, created in list(self.bad.items()):
            if now - created >= (self.disk.MAX_AGE if self.disk else TTL):
                del self.bad[pair]
        for page, deadline in list(self.pages.items()):
            if deadline <= now:
                self._drop_page(page)
        for key, (created, _) in list(self.cache.items()):
            if now - created >= TTL:
                del self.cache[key]

    def new_page(self, session_hash=None, fingerprint=None):
        with self.lock:
            self._purge()
            key = (session_hash, fingerprint) if session_hash is not None else None
            if key is not None:
                for page, existing in self.page_keys.items():
                    if existing == key:
                        self.pages[page] = time.monotonic() + TTL
                        return page
                owned = [p for p, k in self.page_keys.items() if k and k[0] == session_hash]
                if len(owned) >= self.SESSION_PAGE_LIMIT:
                    self._drop_page(min(owned, key=self.pages.get))
            if len(self.pages) >= self.PAGE_LIMIT:
                self._drop_page(min(self.pages, key=self.pages.get))
            page = secrets.token_urlsafe(24)
            self.pages[page] = time.monotonic() + TTL
            self.page_keys[page] = key
            return page

    def register(self, item, page, session_hash, validate, slot=None):
        plan = artwork_plan(item)
        if page is None or plan is None:
            return None
        title, author = item.get('title'), item.get('author')
        identity = hashlib.sha256(repr(plan).encode()).digest()
        with self.lock:
            self._purge()
            if page not in self.pages:
                return None
            page_key = self.page_keys.get(page)
            if page_key is not None and page_key[0] != session_hash:
                return None
            if slot is not None:
                if not 0 <= slot < self.PAGE_SIZE:
                    return None
                existing = self.page_slots.get((page, slot))
                if existing in self.handles:
                    return existing
            entries = [entry for entry in self.handles.values() if entry[0] == page]
            if len(entries) >= self.PAGE_SIZE:
                return None
            token = secrets.token_urlsafe(24)
            self.handles[token] = (page, session_hash, identity, title, author, validate, plan)
            if slot is not None:
                self.page_slots[(page, slot)] = token
            return token

    def get(self, token, session_hash):
        with self.lock:
            self._purge()
            entry = self.handles.get(token)
            if entry is None or entry[1] != session_hash:
                return 'unavailable', None
            page, _, key, title, author, validate, plan = entry
            try:
                current = validate()
            except Exception:
                current = False
            if not current:
                self.handles.pop(token, None)
                return 'unavailable', None
            cached = self.cache.get(key)
            if cached and time.monotonic() - cached[0] < TTL:
                self.cache.move_to_end(key)
                if cached[1] is None:
                    return 'unavailable', None
                image = cached[1]
            else:
                image = None
        if image is not None and (not self.disk or self.disk.allowed(plan, image)):
            with self.lock:
                try:
                    current = self.handles.get(token) == entry and validate()
                except Exception:
                    current = False
                if current and (key, hashlib.sha256(image).hexdigest()) not in self.bad:
                    return 'ready', image
        # Disk reads can wait for fsync; never hold the service-wide lock here.
        image = self.disk.get(plan) if self.disk else None
        with self.lock:
            self._purge()
            if self.handles.get(token) != entry:
                return 'unavailable', None
            try:
                current = validate()
            except Exception:
                current = False
            if not current:
                self.handles.pop(token, None)
                return 'unavailable', None
            if image is not None and (key, hashlib.sha256(image).hexdigest()) not in self.bad:
                return 'ready', image
            if token not in self.pending:
                try:
                    self.queue.put_nowait(token)
                    self.pending.add(token)
                except queue.Full:
                    pass
            return 'pending', None

    def report_decode_error(self, token, session_hash, image_digest):
        with self.lock:
            self._purge()
            entry = self.handles.get(token)
            if entry is None or entry[1] != session_hash:
                return True
            try:
                if not entry[5]():
                    return True
            except Exception:
                return True
            key, plan = entry[2], entry[6]
            if len(self.bad) >= 4096 and (key, image_digest) not in self.bad:
                return False
            self.bad[(key, image_digest)] = time.monotonic()
            cached = self.cache.get(key)
            if cached and cached[1] and hmac.compare_digest(hashlib.sha256(cached[1]).hexdigest(), image_digest):
                del self.cache[key]
        # Disk I/O must not hold the service-wide lock.
        if self.disk:
            if not self.disk.discard_image(plan, image_digest):
                return False
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[1] and hmac.compare_digest(hashlib.sha256(cached[1]).hexdigest(), image_digest):
                del self.cache[key]
        return True

    def _worker(self):
        next_time = 0
        maintenance_at = 0
        while not self.stop_event.is_set():
            if self.store and time.monotonic() >= maintenance_at:
                self.reconcile()
                maintenance_at = time.monotonic() + 60
            try:
                token = self.queue.get(timeout=.25)
            except queue.Empty:
                with self.lock:
                    self._purge()
                continue
            try:
                if self.stop_event.wait(max(0, next_time - time.monotonic())):
                    break
                with self.lock:
                    self._purge()
                    entry = self.handles.get(token)
                    try:
                        current = entry is not None and entry[5]()
                    except Exception:
                        current = False
                    if not current:
                        self.handles.pop(token, None)
                        continue
                    _, _, key, title, author, _, plan = entry
                if self.stop_event.is_set():
                    break
                # Revocation can occur after this check and before network I/O;
                # avoiding that narrow race requires holding the lock across I/O.
                next_time = time.monotonic() + 6.1
                try:
                    image = lookup_artwork(plan, self.stop_event)
                except Exception:
                    image = None
                if self.disk and image is not None and not self.stop_event.is_set():
                    if self.store:
                        self._put_current(plan, image)
                    else:
                        self.disk.put(plan, image)
                with self.lock:
                    self.cache[key] = (time.monotonic(), image)
                    self.cache.move_to_end(key)
                    while len(self.cache) > 64:
                        self.cache.popitem(last=False)
            finally:
                with self.lock:
                    self.pending.discard(token)

    def reconcile(self):
        if not self.disk or not self.store:
            return
        try:
            # Empty cache needs no snapshot lock and must not impede settings.
            if not any(n == '.tmp' or re.fullmatch(r'(?:[0-9a-f]{64}|[0-9a-f]{2})', n)
                       for n in self.disk._entries()):
                return
            from hub.sync import sync_lock
            with sync_lock(self.store):
                self.disk.reconcile(active_cover_plans(self.store))
        except Exception:
            pass  # A busy sync or unreadable snapshot must preserve cache entries.

    def _put_current(self, plan, image):
        try:
            from hub.sync import sync_lock
            with sync_lock(self.store):
                if plan in active_cover_plans(self.store):
                    self.disk.put(plan, image)
        except Exception:
            pass

    def stop(self):
        self.stop_event.set()
        self.thread.join(LOOKUP_TIMEOUT + 2)
        if self.thread.is_alive():
            raise RuntimeError('cover worker did not stop within deadline')
        if self.disk:
            self.disk.close()
