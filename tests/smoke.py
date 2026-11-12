"""Real HTTPS/uvicorn + PTY smoke. All state is temporary, never production."""
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import pty
import re
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parents[1]


def terminal_setup(arguments, prompts_and_answers, env):
    master, slave = pty.openpty()
    child = subprocess.Popen([str(ROOT / 'hubctl'), *arguments], stdin=slave, stdout=slave,
                             stderr=slave, env=env, cwd=ROOT, start_new_session=True)
    os.close(slave)
    transcript = b''
    try:
        for prompt, answer in prompts_and_answers:
            deadline = time.monotonic()+15
            while prompt not in transcript:
                if time.monotonic() > deadline:
                    raise AssertionError('Hidden terminal prompt did not arrive')
                if select.select([master], [], [], .2)[0]:
                    transcript += os.read(master, 65536)
            os.write(master, answer.encode()+b'\n')
        deadline = time.monotonic()+15
        while child.poll() is None and time.monotonic() < deadline:
            if select.select([master], [], [], .1)[0]:
                try:
                    transcript += os.read(master, 65536)
                except OSError:
                    break
        assert child.wait(timeout=10) == 0, 'Local CLI setup failed'
        for _, answer in prompts_and_answers:
            assert answer.encode() not in transcript, 'Terminal echoed a test credential'
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        os.close(master)


def smoke():
    scratch = Path(os.environ.get('TMPDIR', Path.home() / '.hermes/cache/scratch'))
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='library-hub-smoke-', dir=scratch) as directory:
        temporary = Path(directory)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Library Hub test only')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(datetime.now(timezone.utc)-timedelta(minutes=1))
                .not_valid_after(datetime.now(timezone.utc)+timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
                .sign(key, hashes.SHA256()))
        keyfile, certfile = temporary / 'test.key', temporary / 'test.crt'
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        keyfile.chmod(0o600)
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        certfile.chmod(0o600)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
            listener.listen(16)
            origin = f'https://127.0.0.1:{port}'
            env = {**os.environ, 'LIBRARY_HUB_DATA_DIR':str(temporary / 'state'),
                   'LIBRARY_HUB_ALLOWED_HOSTS':'127.0.0.1,localhost',
                   'LIBRARY_HUB_TRUSTED_ORIGINS':origin}
            server = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'hub.app:app', '--fd', str(listener.fileno()),
                                       '--ssl-keyfile', str(keyfile), '--ssl-certfile', str(certfile), '--no-access-log'],
                                      env=env, cwd=ROOT, pass_fds=(listener.fileno(),),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with httpx.Client(base_url=origin, verify=False, trust_env=False, timeout=10, follow_redirects=False) as client:
                deadline = time.monotonic()+15
                while True:
                    try:
                        if client.get('/healthz').status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert server.poll() is None, 'ASGI server exited during startup'
                    assert time.monotonic() < deadline, 'ASGI server did not become ready'
                    time.sleep(.1)
                assert client.get('/api/items').status_code == 401
                assert './hubctl admin' in client.get('/setup').text
                password = secrets.token_urlsafe(24)
                card, pin = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
                terminal_setup(['admin'], [(b'New dashboard password (14+ characters): ', password),
                                           (b'Confirm dashboard password: ', password)], env)
                terminal_setup(['connect', 'paloalto'], [(b'Library card number (hidden): ', card),
                                                       (b'Library PIN/password (hidden): ', pin)], env)
                page = client.get('/login')
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
                assert 'secure' in page.headers['set-cookie'].lower()
                response = client.post('/login', data={'password':password, 'csrf_token':csrf}, headers={'origin':origin})
                assert response.status_code == 303
                page = client.get('/')
                assert page.status_code == 200 and 'Awaiting first successful sync' in page.text
                assert client.get('/api/items').json() == {'items':[]}
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
                assert client.post('/refresh', data={'csrf_token':'wrong'}, headers={'origin':origin}).status_code == 403
                assert client.post('/refresh', data={'csrf_token':csrf}, headers={'origin':origin}).status_code == 303
                states = {v['library_id']:v for v in client.get('/api/status').json()['libraries']}
                assert states['paloalto']['error_code'] == 'ConnectorUnavailable'
                assert states['sjpl']['error_code'] == 'NotConfigured'
                assert all(v['last_success'] is None for v in states.values())
                assert client.get('/assets/style.css').status_code == 200
                assert client.post('/logout', data={'csrf_token':csrf}, headers={'origin':origin}).status_code == 303
                assert client.get('/api/items').status_code == 401
                assert client.get('/', headers={'host':'attacker.invalid'}).status_code == 400
            print('PASS real HTTPS uvicorn hub.app:app on loopback; private setup/API; PTY admin/connect with no echo; secure-cookie login; CSRF; explicit ConnectorUnavailable/NotConfigured; CSS; logout; Host rejection')
        finally:
            server.terminate()
            output, errors = server.communicate(timeout=15)
            # Captured logs never leave memory unless checked to contain no secrets.
            for secret in (locals().get('password'), locals().get('card'), locals().get('pin')):
                if secret:
                    assert secret.encode() not in output+errors
            # Uvicorn re-raises SIGTERM after graceful shutdown on current versions.
            assert server.returncode in (0, -15), 'ASGI server shutdown failed'
            assert b'Application shutdown complete.' in errors, 'ASGI lifespan did not shut down'
            print(f'PASS graceful ASGI shutdown (exit {server.returncode})')
    print('PASS temporary test state/certificates removed; no service deployed')


if __name__ == '__main__':
    smoke()
