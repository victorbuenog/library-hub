"""Native-browser acceptance for customization, isolated synthetic state only.

Run with Playwright/HTTPX/cryptography available and LIBRARY_HUB_SMOKE_CHROMIUM
set to a local Chromium executable. No real catalogs or credentials are used.
"""
from datetime import datetime, timedelta, timezone
import ipaddress
import json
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
# Direct script execution otherwise places only tests/ on the import path.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BOOTSTRAP = '''
import os,sys
from datetime import date,timedelta
from pathlib import Path
import uvicorn
from hub.app import create_app
from hub.config import Settings
from hub.providers import LibraryItem,Snapshot

def fixture(library_id,credentials):
    due=date.today()+timedelta(days=7)
    def item(kind,title,fmt,item_id):
        return LibraryItem(kind,title,'Checked out' if kind=='loan' else 'Ready For Pickup',
            format=fmt,item_id=item_id,
            due_date=due if kind=='loan' else None,
            pickup_deadline=due if kind=='hold' else None,
            source_url=f'https://{library_id}.bibliocommons.com/v2/'+('checkedout' if kind=='loan' else 'holds'))
    if library_id=='paloalto':
        return Snapshot((item('loan','Example book','BK','fixture-book'),
            item('loan','Example jazz CD','MUSIC_CD','fixture-cd'),
            item('loan','Example movie','BLURAY','fixture-video'),
            item('hold','Example concert video','NONSTANDARD_VIDEO','fixture-hold'),
            item('loan','Example mystery object','UNKNOWN_FORMAT','fixture-other')))
    return Snapshot((item('loan','Additional audio','MUSIC_CD','fixture-additional'),))
settings=Settings(data_dir=Path(os.environ['LIBRARY_HUB_DATA_DIR']),worker_enabled=False,
    allowed_hosts=('127.0.0.1',),trusted_origins=(os.environ['LIBRARY_HUB_SMOKE_ORIGIN'],))
app=create_app(settings,connector=fixture)
uvicorn.run(app,fd=int(sys.argv[1]),ssl_keyfile=sys.argv[2],ssl_certfile=sys.argv[3],access_log=False)
'''


def protected_rows(store, library_id):
    """Compare opaque state in memory, never print credentials or private rows."""
    with store.connection() as con:
        return {
            'accounts':[tuple(row) for row in con.execute('SELECT * FROM accounts WHERE library_id=?',(library_id,))],
            'items':[tuple(row) for row in con.execute('SELECT * FROM items WHERE library_id=? ORDER BY ordinal',(library_id,))],
            'state':[tuple(row) for row in con.execute('SELECT * FROM library_state WHERE library_id=?',(library_id,))],
            'admin':[tuple(row) for row in con.execute('SELECT * FROM meta ORDER BY key')],
            'sessions':[tuple(row) for row in con.execute('SELECT * FROM sessions ORDER BY token_hash')],
        }


def smoke():
    scratch=Path(os.environ.get('TMPDIR',Path.home()/'.hermes/cache/scratch'))
    scratch.mkdir(parents=True,exist_ok=True)
    screenshots=Path(os.environ['LIBRARY_HUB_SMOKE_SCREENSHOTS']) if os.environ.get('LIBRARY_HUB_SMOKE_SCREENSHOTS') else None
    if screenshots:
        screenshots.mkdir(parents=True,exist_ok=True)
    password,card,pin=(secrets.token_urlsafe(24) for _ in range(3))
    with tempfile.TemporaryDirectory(prefix='library-customization-smoke-',dir=scratch) as directory:
        temporary=Path(directory)
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Synthetic customization smoke')])
        certificate=(x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc)-timedelta(minutes=1))
            .not_valid_after(datetime.now(timezone.utc)+timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),False)
            .sign(key,hashes.SHA256()))
        keyfile,certfile=temporary/'test.key',temporary/'test.crt'
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        keyfile.chmod(0o600)
        certfile.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        certfile.chmod(0o600)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0))
            listener.listen(16)
            origin=f'https://127.0.0.1:{listener.getsockname()[1]}'
            env={**os.environ,'LIBRARY_HUB_DATA_DIR':str(temporary/'state'),
                'LIBRARY_HUB_SMOKE_ORIGIN':origin,'PYTHONDONTWRITEBYTECODE':'1'}
            server=subprocess.Popen([sys.executable,'-c',BOOTSTRAP,str(listener.fileno()),str(keyfile),str(certfile)],
                cwd=ROOT,env=env,pass_fds=(listener.fileno(),),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            with httpx.Client(base_url=origin,verify=False,trust_env=False,timeout=10) as client:
                deadline=time.monotonic()+20
                while True:
                    try:
                        if client.get('/healthz').status_code==200:
                            break
                    except httpx.TransportError:
                        pass
                    assert server.poll() is None,'Isolated smoke server exited'
                    assert time.monotonic()<deadline,'Isolated smoke server startup timed out'
                    time.sleep(.1)
                assert client.get('/api/items').status_code==401
            with sync_playwright() as playwright:
                browser=playwright.chromium.launch(executable_path=os.environ['LIBRARY_HUB_SMOKE_CHROMIUM'],headless=True)
                try:
                    context=browser.new_context(ignore_https_errors=True,viewport={'width':1280,'height':900})
                    page=context.new_page()
                    errors=[]
                    page.on('pageerror',lambda error:errors.append(type(error).__name__))
                    def submit(form,expected=303):
                        action=form.get_attribute('action')
                        with page.expect_response(lambda response:response.request.method=='POST' and urlsplit(response.url).path==action) as sent:
                            form.locator('button[type=submit]').click()
                        assert sent.value.status==expected,f'Native form {action} returned HTTP {sent.value.status}'
                        assert sent.value.request.headers.get('origin')==origin,'Browser Origin was not preserved'
                        page.wait_for_load_state('networkidle')
                    def credentials(library_id):
                        page.goto(origin+'/settings')
                        form=page.locator(f'form[action="/settings/{library_id}"]')
                        form.locator('[name=card_number]').fill(card)
                        form.locator('[name=pin]').fill(pin)
                        submit(form)
                        assert all(secret not in page.content() for secret in (password,card,pin))
                    def refresh():
                        page.goto(origin+'/')
                        submit(page.locator('form[action="/refresh"]'))
                    def metadata(library_id,name,enabled):
                        page.goto(origin+'/settings')
                        form=page.locator(f'form[action="/settings/libraries/{library_id}"]')
                        form.locator('[name=name]').fill(name)
                        form.locator('[name=enabled]').select_option('true' if enabled else 'false')
                        submit(form)
                    page.goto(origin+'/setup')
                    setup=page.locator('form[action="/setup"]')
                    setup.locator('[name=password]').fill(password)
                    setup.locator('[name=confirm_password]').fill(password)
                    submit(setup)
                    credentials('paloalto')
                    refresh()
                    assert page.locator('tbody tr').count()==4
                    assert 'Example concert video' not in page.locator('tbody').inner_text()
                    page.goto(origin+'/?tab=holds')
                    assert page.locator('tbody tr').count()==1
                    assert 'Example concert video' in page.locator('tbody').inner_text()
                    page.goto(origin+'/')
                    details=page.locator('#library-status')
                    assert details.get_attribute('open') is None,'Library status must start collapsed'
                    assert page.locator('table').bounding_box()['y']<details.bounding_box()['y'],'Collection must precede status details'
                    summary=details.locator('summary').first
                    summary.focus()
                    summary.press('Enter')
                    assert details.get_attribute('open') is not None,'Native keyboard expansion failed'
                    summary.press('Enter')
                    assert details.get_attribute('open') is None
                    if screenshots:
                        page.screenshot(path=str(screenshots/'customization-desktop.png'),full_page=True)
                    page.locator('a[href="/?library=paloalto"]').first.click()
                    page.locator('a[href*="media=audio"]').first.click()
                    query=parse_qs(urlsplit(page.url).query)
                    assert query.get('library')==['paloalto'] and query.get('media')==['audio']
                    assert page.locator('tbody tr').count()==1 and 'Example jazz CD' in page.locator('tbody').inner_text()
                    page.get_by_role('link',name='All libraries',exact=True).click()
                    assert parse_qs(urlsplit(page.url).query).get('media')==['audio']
                    page.locator('a[href*="media=video"]').first.click()
                    assert page.locator('tbody tr').count()==1
                    assert 'Example movie' in page.locator('tbody').inner_text()
                    page.locator('a[href*="media=books"]').first.click()
                    assert page.locator('tbody tr').count()==1 and 'Example book' in page.locator('tbody').inner_text()
                    page.locator('a[href*="media=other"]').first.click()
                    assert 'Example mystery object' in page.locator('tbody').inner_text()
                    page.goto(origin+'/settings')
                    add=page.locator('form[action="/settings/libraries/add"]').filter(has=page.locator('[name=catalog_url]:not([type=hidden])'))
                    add.locator('[name=name]').fill('Example Additional Library')
                    add.locator('[name=catalog_url]').fill('https://seattle.bibliocommons.com')
                    submit(add)
                    assert 'Example Additional Library' in page.content()
                    credentials('seattle')
                    refresh()
                    assert page.locator('tbody tr').count()==5
                    from hub.store import Store
                    store=Store.open_readonly(temporary/'state')
                    before=protected_rows(store,'seattle')
                    key_before=(temporary/'state'/'fernet.key').read_bytes()
                    metadata('seattle','Renamed Example Library',False)
                    assert protected_rows(store,'seattle')==before,'Hide/rename changed protected state'
                    assert (temporary/'state'/'fernet.key').read_bytes()==key_before
                    assert 'seattle' not in store.libraries()
                    page.goto(origin+'/')
                    assert 'Renamed Example Library' not in page.content()
                    assert 'Additional audio' not in page.content()
                    assert page.locator('tbody tr').count()==4
                    metadata('seattle','Renamed Example Library',True)
                    assert protected_rows(store,'seattle')==before,'Re-enable changed protected state'
                    page.goto(origin+'/')
                    assert 'Renamed Example Library' in page.content()
                    assert 'Additional audio' in page.locator('tbody').inner_text()
                    assert page.locator('tbody tr').count()==5
                    page.set_viewport_size({'width':390,'height':844})
                    page.goto(origin+'/')
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'),'Mobile page overflows horizontally'
                    assert page.locator('#library-status').get_attribute('open') is None
                    if screenshots:
                        page.screenshot(path=str(screenshots/'customization-mobile.png'),full_page=True)
                        page.goto(origin+'/settings')
                        page.screenshot(path=str(screenshots/'customization-settings-mobile.png'),full_page=True)
                    assert not errors,'Browser script/page errors occurred'
                    print('PASS native Chromium setup/credentials/add/rename/hide/re-enable; real browser-generated trusted Origin; protected state unchanged')
                    print('PASS combined library/media filters including unknown media; loans-first collapsed keyboard-accessible status; desktop/mobile layout')
                    if screenshots:
                        print('Synthetic-only screenshots:',screenshots)
                finally:
                    browser.close()
        finally:
            server.terminate()
            output,errors=server.communicate(timeout=15)
            assert all(secret.encode() not in output+errors for secret in (password,card,pin)),'Synthetic credential appeared in server logs'
            assert server.returncode in (0,-15),'Smoke server failed shutdown'
            assert b'Application shutdown complete.' in errors,'Smoke server lifespan did not close'
    print('PASS isolated state/certificates removed; no live catalogs contacted or production state modified')


if __name__=='__main__':
    smoke()
