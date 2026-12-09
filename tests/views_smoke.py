"""Native HTTPS acceptance for tabs/calendar/grid, with synthetic state only.

No real provider login or borrowing records. Run through uv's transient smoke
packages, never install into the shared production virtualenv.
"""
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BOOTSTRAP = '''
import os,sys
from datetime import date,datetime
from pathlib import Path
import uvicorn
import hub.app as app_module
from hub.config import Settings
from hub.providers import LibraryItem,Snapshot,LA
class DemoClock(datetime):
    @classmethod
    def now(cls,tz=None):
        fixed=datetime(2028,2,15,12,tzinfo=LA)
        return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
app_module.datetime=DemoClock

def fixture(library_id,credentials):
    def item(kind,title,fmt,identifier,deadline=None):
        return LibraryItem(kind,title,'Checked out' if kind=='loan' else ('Ready For Pickup' if deadline else 'Waiting'),
            item_id=identifier,author='Synthetic creator',format=fmt,
            due_date=deadline if kind=='loan' else None,
            pickup_deadline=deadline if kind=='hold' else None,
            queue_position=2 if kind=='hold' and deadline is None else None,
            pickup_location='Example Main Branch' if kind=='hold' else None,
            source_url='https://librarycatalog.mountainview.gov' if library_id=='mountainview' else
                f'https://{library_id}.bibliocommons.com/v2/'+('checkedout' if kind=='loan' else 'holds'))
    if library_id=='paloalto':
        return Snapshot((
            item('loan','Example book','BK','book-1',date(2028,2,16)),
            item('loan','Example book','BK','book-2',date(2028,2,16)),
            item('loan','Example jazz CD','MUSIC_CD','cd',date(2028,2,29)),
            item('loan','Example movie','BLURAY','film',date(2028,2,14)),
            item('loan','Example mystery object','UNKNOWN_FORMAT','other'),
            item('hold','Example concert video','NONSTANDARD_VIDEO','ready',date(2028,2,18)),
            item('hold','Example waiting CD','MUSIC_CD','waiting'),
        ))
    if library_id=='mountainview':
        return Snapshot((item('loan','Example Mountain View film','DVD','mv-film',date(2028,2,20)),))
    return Snapshot((item('loan','Additional audio','MUSIC_CD','extra',date(2028,2,16)),))
settings=Settings(data_dir=Path(os.environ['LIBRARY_HUB_DATA_DIR']),worker_enabled=False,
    allowed_hosts=('127.0.0.1',),trusted_origins=(os.environ['LIBRARY_HUB_SMOKE_ORIGIN'],))
app=app_module.create_app(settings,connector=fixture)
uvicorn.run(app,fd=int(sys.argv[1]),ssl_keyfile=sys.argv[2],ssl_certfile=sys.argv[3],access_log=False)
'''


def smoke():
    scratch = Path(os.environ.get('TMPDIR', Path.home()/'.hermes/cache/scratch'))
    scratch.mkdir(parents=True, exist_ok=True)
    screenshots = Path(os.environ['LIBRARY_HUB_SMOKE_SCREENSHOTS']) if os.environ.get('LIBRARY_HUB_SMOKE_SCREENSHOTS') else None
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    password, card, pin = (secrets.token_urlsafe(24) for _ in range(3))
    with tempfile.TemporaryDirectory(prefix='library-views-smoke-', dir=scratch) as directory:
        temporary = Path(directory)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Synthetic views smoke')])
        certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc)-timedelta(minutes=1))
            .not_valid_after(datetime.now(timezone.utc)+timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
            .sign(key, hashes.SHA256()))
        keyfile, certfile = temporary/'test.key', temporary/'test.crt'
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        certfile.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        keyfile.chmod(0o600)
        certfile.chmod(0o600)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(16)
            origin = f'https://127.0.0.1:{listener.getsockname()[1]}'
            env = {**os.environ, 'LIBRARY_HUB_DATA_DIR':str(temporary/'state'),
                'LIBRARY_HUB_SMOKE_ORIGIN':origin, 'PYTHONDONTWRITEBYTECODE':'1'}
            server = subprocess.Popen([sys.executable, '-c', BOOTSTRAP, str(listener.fileno()), str(keyfile), str(certfile)],
                cwd=ROOT, env=env, pass_fds=(listener.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with httpx.Client(base_url=origin, verify=False, trust_env=False, timeout=10) as client:
                deadline = time.monotonic()+20
                while True:
                    try:
                        if client.get('/healthz').status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert server.poll() is None, 'Synthetic views server exited'
                    assert time.monotonic() < deadline, 'Synthetic server startup timed out'
                    time.sleep(.1)
                assert client.get('/api/items').status_code == 401
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=os.environ['LIBRARY_HUB_SMOKE_CHROMIUM'], headless=True)
                try:
                    context = browser.new_context(ignore_https_errors=True, viewport={'width':1440, 'height':1000})
                    external = []
                    def isolate(route):
                        if route.request.url.startswith(origin+'/'):
                            route.continue_()
                        else:
                            external.append(urlsplit(route.request.url).hostname)
                            route.abort()
                    context.route('**/*', isolate)
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(type(error).__name__))
                    def submit(form):
                        action = form.get_attribute('action')
                        with page.expect_response(lambda response: response.request.method=='POST' and urlsplit(response.url).path==action) as posted:
                            form.locator('button[type=submit]').click()
                        assert posted.value.status == 303, f'Native form {action}: HTTP {posted.value.status}'
                        assert posted.value.request.headers.get('origin') == origin
                        page.wait_for_load_state('networkidle')
                        assert all(secret not in page.content() for secret in (password, card, pin))
                    def screenshot(name):
                        if screenshots:
                            page.screenshot(path=str(screenshots/name), full_page=True)
                    def click_tab(name):
                        page.get_by_role('link', name=re.compile(r'^'+name+r'(?:\s|$)')).first.click()
                        page.wait_for_load_state('networkidle')
                    def save_credentials(identifier):
                        page.goto(origin+'/settings')
                        form = page.locator(f'form[action="/settings/{identifier}"]')
                        form.locator('xpath=ancestor::details').locator('summary').click()
                        form.locator('[name=card_number]').fill(card)
                        form.locator('[name=pin]').fill(pin)
                        submit(form)
                    page.goto(origin+'/setup')
                    setup = page.locator('form[action="/setup"]')
                    setup.locator('[name=password]').fill(password)
                    setup.locator('[name=confirm_password]').fill(password)
                    submit(setup)
                    save_credentials('paloalto')
                    page.goto(origin+'/')
                    submit(page.locator('form[action="/refresh"]'))
                    assert page.locator('tbody tr').count() == 5
                    assert 'Example concert video' not in page.locator('tbody').inner_text()
                    assert page.get_by_text('Example book', exact=True).count() == 2
                    assert page.locator('#library-status').get_attribute('open') is None
                    click_tab('Holds')
                    assert parse_qs(urlsplit(page.url).query).get('tab') == ['holds']
                    assert page.locator('tbody tr').count() == 2
                    assert 'Example concert video' in page.locator('tbody').inner_text()
                    assert 'Example movie' not in page.locator('tbody').inner_text()
                    page.get_by_role('link', name='Grid', exact=True).click()
                    assert page.locator('.item-card').count() == 2
                    assert page.locator('.media-art').count() == 2
                    assert page.locator('img[src]').count() == 0, 'Cover artwork is deferred; no vendor images'
                    screenshot('views-holds-grid-desktop.png')
                    click_tab('Loans')
                    assert parse_qs(urlsplit(page.url).query).get('view') == ['grid']
                    assert page.locator('.item-card').count() == 5
                    assert page.get_by_text('Example book', exact=True).count() == 2
                    assert 'UNKNOWN_FORMAT' in page.locator('.collection').inner_text()
                    screenshot('views-loans-grid-desktop.png')
                    page.get_by_role('link', name='Palo Alto City Library', exact=True).first.click()
                    page.get_by_role('link', name='CDs & audio', exact=True).click()
                    assert page.locator('.item-card').count() == 1
                    click_tab('Holds')
                    query = parse_qs(urlsplit(page.url).query)
                    assert query.get('library') == ['paloalto'] and query.get('media') == ['audio'] and query.get('view') == ['grid']
                    assert page.locator('.item-card').count() == 1
                    assert 'Example waiting CD' in page.locator('.collection').inner_text()
                    click_tab('Calendar')
                    query = parse_qs(urlsplit(page.url).query)
                    assert urlsplit(page.url).path == '/calendar'
                    assert query.get('library') == ['paloalto'] and query.get('media') == ['audio']
                    assert page.locator('.calendar-month-grid').is_visible()
                    assert not page.locator('.calendar-agenda').is_visible()
                    assert 'Example jazz CD' in page.locator('.calendar-month-grid').inner_text()
                    assert 'Example waiting CD' in page.locator('#calendar-undated').inner_text()
                    assert 'Example movie' not in page.locator('.calendar-month-grid').inner_text()
                    page.locator('a[href*="month=2028-03"]').first.click()
                    query = parse_qs(urlsplit(page.url).query)
                    assert query.get('month') == ['2028-03'] and query.get('media') == ['audio'] and query.get('library') == ['paloalto']
                    assert 'Example jazz CD' not in page.locator('.calendar-month-grid').inner_text()
                    page.locator('a[href*="month=2028-02"]').first.click()
                    page.get_by_role('link', name='All media', exact=True).click()
                    calendar = page.locator('.calendar-month-grid')
                    assert page.get_by_role('heading', name='February 2028', exact=True).count() == 1
                    assert calendar.get_by_text('Example book', exact=True).count() == 2
                    assert 'Example concert video' in calendar.inner_text()
                    assert 'Example movie' in calendar.inner_text()
                    assert '29' in calendar.inner_text(), 'Leap-day cell missing'
                    assert 'Example mystery object' in page.locator('#calendar-undated').inner_text()
                    assert 'Example waiting CD' in page.locator('#calendar-undated').inner_text()
                    assert page.locator('#library-status').get_attribute('open') is None
                    screenshot('views-calendar-desktop.png')
                    page.set_viewport_size({'width':390, 'height':844})
                    assert not page.locator('.calendar-month-grid').is_visible()
                    assert page.locator('.calendar-agenda').is_visible()
                    assert 'Example jazz CD' in page.locator('.calendar-agenda').inner_text()
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    screenshot('views-calendar-mobile.png')
                    click_tab('Loans')
                    page.get_by_role('link', name='Grid', exact=True).click()
                    assert page.locator('.item-card').count() == 5
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    screenshot('views-loans-grid-mobile.png')
                    from hub.store import Store
                    from customization_smoke import protected_rows
                    store = Store.open_readonly(temporary/'state')
                    original = protected_rows(store, 'paloalto')
                    original_key = (temporary/'state'/'fernet.key').read_bytes()
                    page.goto(origin+'/settings')
                    preset = page.locator('form[action="/settings/libraries/add"]').filter(has=page.locator('input[name=catalog_url][type=hidden][value="https://librarycatalog.mountainview.gov/"]'))
                    assert preset.count() == 1
                    submit(preset)
                    assert protected_rows(store, 'paloalto') == original
                    assert (temporary/'state'/'fernet.key').read_bytes() == original_key
                    assert store.catalogs()['mountainview']['provider'] == 'vega'
                    state = next(value for value in store.status() if value['library_id']=='mountainview')
                    assert not state['connected'] and state['last_success'] is None
                    with store.connection() as con:
                        assert con.execute('SELECT 1 FROM accounts WHERE library_id=?', ('mountainview',)).fetchone() is None
                    save_credentials('mountainview')
                    page.goto(origin+'/')
                    submit(page.locator('form[action="/refresh"]'))
                    assert 'Example Mountain View film' in page.locator('.collection').inner_text()
                    page.goto(origin+'/settings')
                    sccl = page.locator('form[action="/settings/libraries/add"]').filter(
                        has=page.locator('[name=catalog_url]:not([type=hidden])'))
                    sccl.locator('[name=name]').fill('Santa Clara County')
                    sccl.locator('[name=catalog_url]').fill('https://sccl.bibliocommons.com')
                    submit(sccl)
                    page.goto(origin+'/')
                    page.get_by_role('link', name='Library Info', exact=True).click()
                    assert page.url.endswith('/library-info')
                    assert page.locator('.branch-card').count() == 41
                    networks = page.locator('details.library-network-disclosure')
                    assert networks.count() == 5
                    assert page.locator('details.library-network-disclosure[open]').count() == 0
                    assert page.locator('.branch-card:visible').count() == 0
                    first = networks.nth(0)
                    second = networks.nth(1)
                    first.locator('summary').focus()
                    page.keyboard.press('Enter')
                    assert first.get_attribute('open') is not None
                    assert first.locator('.branch-card:visible').count() > 0
                    assert second.get_attribute('open') is None
                    second.locator('summary').click()
                    assert second.get_attribute('open') is not None
                    first.locator('summary').click()
                    assert first.get_attribute('open') is None
                    assert second.get_attribute('open') is not None
                    for i in range(networks.count()):
                        detail = networks.nth(i)
                        if detail.get_attribute('open') is None:
                            detail.locator('summary').click()
                    assert page.locator('.branch-card:visible').count() == 41
                    assert page.locator('.hours-table tr.today-hours').count() == 41
                    assert page.locator('.hours-table tr.today-hours td strong').count() == 41
                    assert page.locator('a[href^="https://www.google.com/maps/dir/"]').count() == 41
                    assert page.get_by_role('heading', name='San José Public Library', exact=True).count() == 1
                    assert page.get_by_role('heading', name='Santa Clara County', exact=True).count() == 1
                    page.set_viewport_size({'width':1440,'height':1000})
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    screenshot('library-info-desktop.png')
                    page.set_viewport_size({'width':390,'height':844})
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    assert page.locator('.branch-card').count() == 41
                    screenshot('library-info-mobile.png')
                    page.set_viewport_size({'width':1440,'height':1000})
                    page.emulate_media(color_scheme='dark')
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    screenshot('library-info-dark.png')
                    page.emulate_media(color_scheme='light')
                    assert protected_rows(store, 'paloalto')['accounts'] == original['accounts']
                    assert (temporary/'state'/'fernet.key').read_bytes() == original_key
                    from hub.cli import export_snapshot
                    exported = export_snapshot(store)
                    assert any(item['library_id']=='mountainview' and item['source_url']=='https://librarycatalog.mountainview.gov' for item in exported['items'])
                    assert all(secret not in str(exported) for secret in (password, card, pin))
                    assert not external and not errors, 'Unexpected external requests or browser errors'
                    with httpx.Client(base_url=origin, verify=False, trust_env=False, timeout=10) as probe:
                        for cookie in context.cookies():
                            probe.cookies.set(cookie['name'], cookie['value'], domain='127.0.0.1', path='/')
                        assert probe.get('/calendar?month=2028-13').status_code == 400
                        assert probe.get('/?view=bad').status_code == 400
                    page.goto(origin+'/')
                    page.locator('form[action="/logout"] button').click()
                    page.wait_for_url(origin+'/login')
                    assert page.goto(origin+'/calendar').url == origin+'/login'
                    print('PASS native HTTPS Loans/Holds tabs, List/Grid, combined filters and no remote artwork')
                    print('PASS leap-month calendar, repeated copies, unknown dates, month navigation and mobile agenda/layout')
                    print('PASS 41 public branches, local weekday highlight, directions, desktop/mobile layout')
                    print('PASS native Mountain View preset and SYNTHETIC credential/sync/export flow; no real Mountain View authentication claimed')
                    if screenshots:
                        print('Synthetic screenshots:', screenshots)
                finally:
                    browser.close()
        finally:
            server.terminate()
            output, errors = server.communicate(timeout=15)
            assert all(secret.encode() not in output+errors for secret in (password, card, pin)), 'Synthetic secret logged'
            assert server.returncode in (0, -15) and b'Application shutdown complete.' in errors
    print('PASS temporary state/certificates removed; production and real accounts untouched')


if __name__ == '__main__':
    smoke()
