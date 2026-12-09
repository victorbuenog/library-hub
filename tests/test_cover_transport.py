import ipaddress
import subprocess
import time
import threading
from pathlib import Path

import pytest
from hub import covers

JPEG = (Path(__file__).parent / 'fixtures/cover.jpg').read_bytes()


class FakeSocket:
    def __init__(self, response):
        self.response = response
        self.connected = None
        self.timeouts = []
        self.sent = b''
    def settimeout(self, value):
        assert 0 < value <= covers.LOOKUP_TIMEOUT
        self.timeouts.append(value)
    def connect(self, address):
        self.connected = address
    def sendall(self, data):
        self.sent += data
    def recv(self, size):
        result, self.response = self.response[:size], self.response[size:]
        return result
    def close(self):
        pass


def test_dns_rejects_nonpublic_and_mapped(monkeypatch):
    for ip in ['127.0.0.1', '10.0.0.1', '169.254.1.1', '192.0.2.1', '::1', '::ffff:8.8.8.8']:
        monkeypatch.setattr(covers.subprocess, 'run', lambda *a, ip=ip, **k: subprocess.CompletedProcess(a, 0, (ip + ' STREAM x\n').encode()))
        with pytest.raises(ValueError):
            covers._resolve_public('openlibrary.org', time.monotonic() + 1)
    monkeypatch.setattr(covers.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a, 0, b'2606:4700:4700::1111 STREAM x\n'))
    assert covers._resolve_public('openlibrary.org', time.monotonic() + 1) == [ipaddress.ip_address('2606:4700:4700::1111')]


@pytest.mark.parametrize('ip', ['8.8.8.8', '2606:4700:4700::1111'])
def test_pin_and_sni(monkeypatch, ip):
    sock = FakeSocket(b'HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(JPEG)).encode() + b'\r\n\r\n' + JPEG)
    monkeypatch.setattr(covers, '_resolve_public', lambda host, deadline: [ipaddress.ip_address(ip)])
    monkeypatch.setattr(covers.socket, 'socket', lambda *a: sock)
    seen = []
    class Context:
        def wrap_socket(self, socket, server_hostname):
            seen.append(server_hostname)
            return socket
    monkeypatch.setattr(covers.ssl, 'create_default_context', Context)
    with covers._PinnedClient(time.monotonic() + covers.LOOKUP_TIMEOUT) as client:
        result = covers.read_bounded(client, 'https://covers.openlibrary.org/b/id/42-S.jpg?default=false', limit=covers.MAX_IMAGE, cover=42)
    assert result == (JPEG, 'image/jpeg')
    assert sock.connected[0] == ip and sock.connected[1] == 443
    assert seen == ['covers.openlibrary.org']
    assert b'Host: covers.openlibrary.org\r\n' in sock.sent


def test_redirect_and_deadline_fail_closed(monkeypatch):
    sock = FakeSocket(b'HTTP/1.1 302 Found\r\nLocation: https://evil.example/x\r\nContent-Length: 0\r\n\r\n')
    calls = []
    monkeypatch.setattr(covers, '_resolve_public', lambda host, deadline: calls.append(host) or [ipaddress.ip_address('8.8.8.8')])
    monkeypatch.setattr(covers.socket, 'socket', lambda *a: sock)
    class Context:
        def wrap_socket(self, sock, server_hostname): return sock
    monkeypatch.setattr(covers.ssl, 'create_default_context', Context)
    with covers._PinnedClient(time.monotonic() + 2) as client:
        assert covers.read_bounded(client, 'https://covers.openlibrary.org/b/id/42-S.jpg?default=false', limit=100, cover=42) == (None, None)
    assert calls == ['covers.openlibrary.org']
    with pytest.raises(TimeoutError):
        covers._remaining(time.monotonic() - 1)
    with pytest.raises(ValueError):
        covers._allowed_url('https://127.0.0.1/x')


def test_chunk_and_header_limits():
    assert covers._decode_chunked(b'3\r\nabc\r\n0\r\n\r\n', 3) == b'abc'
    with pytest.raises(ValueError):
        covers._decode_chunked(b'4\r\nabcd\r\n0\r\n\r\n', 3)
    with pytest.raises(ValueError):
        covers._decode_chunked(b'5\r\na', 100)


def test_stop_is_bounded_and_reports_stuck_worker(monkeypatch):
    service = covers.CoverService()
    service.stop()
    assert not service.thread.is_alive()
    class Stuck:
        def join(self, timeout): assert timeout == covers.LOOKUP_TIMEOUT + 2
        def is_alive(self): return True
    service.thread = Stuck()
    with pytest.raises(RuntimeError): service.stop()


def test_lookup_with_mock_transport(monkeypatch):
    import httpx
    docs = [{'key': '/works/OL123W', 'title': 'Title', 'author_name': ['Author'], 'cover_i': 42}]
    hosts = []
    def respond(request):
        hosts.append(request.url.host)
        if request.url.host == 'openlibrary.org':
            return httpx.Response(200, json={'numFound': len(docs), 'docs': docs})
        return httpx.Response(200, content=JPEG, headers={'content-type': 'image/jpeg'})
    monkeypatch.setattr(covers, '_PinnedClient', lambda deadline: httpx.Client(transport=httpx.MockTransport(respond)))
    assert covers.lookup('Title', 'Author') == JPEG
    assert hosts == ['openlibrary.org', 'covers.openlibrary.org']
    docs.append({'key': '/works/OL456W', 'title': 'Title', 'author_name': ['Author'], 'cover_i': 4})
    assert covers.lookup('Title', 'Author') is None


def test_dns_timeout_propagates(monkeypatch):
    def timeout(*args, **kwargs):
        assert kwargs['timeout'] <= 1
        raise subprocess.TimeoutExpired(args[0], kwargs['timeout'])
    monkeypatch.setattr(covers.subprocess, 'run', timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        covers._resolve_public('openlibrary.org', time.monotonic() + 1)
