"""Real HTTPS/uvicorn portal setup smoke. State is temporary, never production."""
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
            # Exercise the real ASGI entrypoint without contacting live catalogs.
            bootstrap = '''
import sys
from hub import bibliocommons
def unavailable(*args):
    raise bibliocommons.ConnectorError('network_error')
bibliocommons.fetch = unavailable
import uvicorn
uvicorn.run('hub.app:app', fd=int(sys.argv[1]), ssl_keyfile=sys.argv[2], ssl_certfile=sys.argv[3], access_log=False)
'''
            server = subprocess.Popen([sys.executable, '-c', bootstrap, str(listener.fileno()), str(keyfile), str(certfile)],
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
                assert 'name="password"' in client.get('/setup').text
                password = secrets.token_urlsafe(24)
                card, pin = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
                if os.environ.get('LIBRARY_HUB_SMOKE_CHROMIUM'):
                    # Native form navigation: do not synthesize Origin headers.
                    # HTTP clients cannot catch referrer-policy/browser interactions.
                    from playwright.sync_api import sync_playwright
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(
                            executable_path=os.environ['LIBRARY_HUB_SMOKE_CHROMIUM'],
                            headless=True)
                        try:
                            context = browser.new_context(ignore_https_errors=True)
                            browser_page = context.new_page()
                            browser_page.goto(origin+'/setup')
                            browser_page.locator('[name=password]').fill(password)
                            browser_page.locator('[name=confirm_password]').fill(password)
                            with browser_page.expect_response(lambda r: r.request.method == 'POST' and r.url == origin+'/setup') as posted:
                                browser_page.locator('button[type=submit]').click()
                            origin_sent = posted.value.request.headers.get('origin')
                            assert posted.value.status == 303, f'Native browser setup failed: HTTP {posted.value.status}, Origin={origin_sent}'
                            assert origin_sent == origin
                            browser_page.wait_for_url(origin+'/')
                            browser_page.goto(origin+'/settings')
                            account_form = browser_page.locator('form[action="/settings/paloalto"]')
                            account_form.locator('[name=card_number]').fill(card)
                            account_form.locator('[name=pin]').fill(pin)
                            with browser_page.expect_response(lambda r: r.request.method == 'POST' and r.url == origin+'/settings/paloalto') as saved:
                                account_form.locator('button[type=submit]').click()
                            assert saved.value.status == 303
                            browser_page.wait_for_url(origin+'/settings?saved=1')
                            assert all(secret not in browser_page.content() for secret in (password,card,pin))
                            browser_page.goto(origin+'/')
                            browser_page.locator('form[action="/logout"] button').click()
                            browser_page.wait_for_url(origin+'/login')
                            browser_page.locator('[name=password]').fill(password)
                            with browser_page.expect_response(lambda r: r.request.method == 'POST' and r.url == origin+'/login') as logged_in:
                                browser_page.locator('button[type=submit]').click()
                            assert logged_in.value.status == 303
                            browser_page.wait_for_url(origin+'/')
                            for cookie in context.cookies():
                                client.cookies.set(cookie['name'], cookie['value'], domain='127.0.0.1', path='/')
                            print('PASS real Chromium native setup/settings/logout/login forms; browser-generated trusted Origin; isolated synthetic credentials only')
                        finally:
                            browser.close()
                else:
                    setup_page = client.get('/setup')
                    csrf_setup = re.search(r'name="csrf_token" value="([^"]+)"', setup_page.text).group(1)
                    response = client.post('/setup', data={'password':password, 'confirm_password':password, 'csrf_token':csrf_setup}, headers={'origin':origin})
                    assert response.status_code == 303
                    page = client.get('/settings')
                    csrf_settings = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
                    response = client.post('/settings/paloalto', data={'card_number':card,'pin':pin,'csrf_token':csrf_settings}, headers={'origin':origin})
                    assert response.status_code == 303
                page = client.get('/')
                assert page.status_code == 200 and 'authentication not verified' in page.text.lower()
                assert all(secret not in page.text for secret in (password, card, pin))
                assert client.get('/api/items').json() == {'items':[]}
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
                assert client.post('/refresh', data={'csrf_token':'wrong'}, headers={'origin':origin}).status_code == 403
                assert client.post('/refresh', data={'csrf_token':csrf}, headers={'origin':origin}).status_code == 303
                states = {v['library_id']:v for v in client.get('/api/status').json()['libraries']}
                assert states['paloalto']['error_code'] == 'ConnectorUnavailable'
                assert states['sjpl']['error_code'] == 'NotConfigured'
                assert all(v['last_success'] is None for v in states.values())
                local_export = subprocess.run([str(ROOT / 'hubctl'), 'export'], env=env, cwd=ROOT, capture_output=True, text=True, timeout=10)
                assert local_export.returncode == 0
                import json
                assert json.loads(local_export.stdout)['items'] == []
                assert all(secret not in local_export.stdout for secret in (password, card, pin))
                assert client.get('/assets/style.css').status_code == 200
                assert client.post('/logout', data={'csrf_token':csrf}, headers={'origin':origin}).status_code == 303
                assert client.get('/api/items').status_code == 401
                assert client.get('/', headers={'host':'attacker.invalid'}).status_code == 400
            print('PASS HTTPS browser portal setup/settings; credential-safe responses; CSRF; explicit unverified ConnectorUnavailable/NotConfigured; sanitized local JSON export; CSS; logout; Host rejection (connector network mocked unavailable)')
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
