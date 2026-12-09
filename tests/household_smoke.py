"""Synthetic native-browser acceptance: household cards and compact calendar.

All card numbers/PINs are generated test strings. Injected providers never make
catalog requests. No live state, credentials, images, or circulation actions.
"""
import os
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import sync_playwright

from smoke_support import ROOT, synthetic_portal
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
class Clock(datetime):
    @classmethod
    def now(cls,tz=None):
        fixed=datetime(2028,2,15,12,tzinfo=LA)
        return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
app_module.datetime=Clock

def fixture(library_id,credentials):
    def item(kind,title,identifier,fmt='BK',scope='physical',deadline=date(2028,2,16)):
        return LibraryItem(kind,title,'Checked Out' if kind=='loan' else ('Ready For Pickup' if deadline else 'Waiting'),
            item_id=identifier,author='Synthetic author',format=fmt,material_scope=scope,
            due_date=deadline if kind=='loan' else None,pickup_deadline=deadline if kind=='hold' else None,
            pickup_location='Synthetic branch' if kind=='hold' else None,
            source_url=f'https://{library_id}.bibliocommons.com/v2/'+('checkedout' if kind=='loan' else 'holds'))
    if credentials.card_number.startswith('synthetic-partner-'):
        return Snapshot((item('loan','Shared title','shared-copy'),
            item('loan','Partner only','partner-copy','MUSIC_CD'),
            item('hold','Partner waiting hold','partner-hold',deadline=None)))
    return Snapshot((item('loan','Shared title','shared-copy'),
        item('loan','Second title','second-copy','MUSIC_CD'),
        item('loan','Third title','third-copy'),
        item('loan','Fourth title','fourth-copy','BLURAY'),
        item('loan','Unclassified example','unknown-copy','Unclassified','unclassified'),
        item('hold','Pickup title','pickup-copy',deadline=date(2028,2,18))))
settings=Settings(data_dir=Path(os.environ['LIBRARY_HUB_DATA_DIR']),worker_enabled=False,
    allowed_hosts=('127.0.0.1',),trusted_origins=(os.environ['LIBRARY_HUB_SMOKE_ORIGIN'],))
app=app_module.create_app(settings,connector=fixture)
uvicorn.run(app,fd=int(sys.argv[1]),ssl_keyfile=sys.argv[2],ssl_certfile=sys.argv[3],access_log=False)
'''


def smoke():
    password = secrets.token_urlsafe(24)
    primary = 'synthetic-primary-'+secrets.token_urlsafe(15)
    partner = 'synthetic-partner-'+secrets.token_urlsafe(15)
    pin, partner_pin, updated_pin = (secrets.token_urlsafe(20) for _ in range(3))
    all_secrets = (password,primary,partner,pin,partner_pin,updated_pin)
    screenshots = Path(os.environ['LIBRARY_HUB_SMOKE_SCREENSHOTS']) if os.environ.get('LIBRARY_HUB_SMOKE_SCREENSHOTS') else None
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    with synthetic_portal(BOOTSTRAP, all_secrets) as (origin,state):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['LIBRARY_HUB_SMOKE_CHROMIUM'], headless=True)
            try:
                context = browser.new_context(ignore_https_errors=True, viewport={'width':1440,'height':1000})
                external, errors = [], []
                def isolate(route):
                    if route.request.url.startswith(origin+'/'):
                        route.continue_()
                    else:
                        external.append('external-request')
                        route.abort()
                context.route('**/*', isolate)
                page = context.new_page()
                page.on('pageerror', lambda error:errors.append(type(error).__name__))
                def hidden():
                    assert all(value not in page.content() for value in all_secrets), 'Secret on ordinary page'
                def open_form(form):
                    # Only exposes existing native details for test setup; no
                    # Origin/CSRF/session values are injected or overridden.
                    form.evaluate('(node)=>{for(let p=node.parentElement;p;p=p.parentElement){if(p.tagName==="DETAILS")p.open=true}}')
                def submit(form, expected=303, sensitive=False):
                    open_form(form)
                    action = urlsplit(form.get_attribute('action')).path
                    with page.expect_response(lambda r:r.request.method=='POST' and urlsplit(r.url).path==action) as sent:
                        form.locator('button[type=submit]').click()
                    assert sent.value.status == expected, f'Native form {action}: HTTP {sent.value.status}'
                    assert sent.value.request.headers.get('origin') == origin
                    assert 'no-store' in sent.value.headers.get('cache-control','')
                    page.wait_for_load_state('networkidle')
                    if not sensitive:
                        hidden()
                def screenshot(name):
                    if screenshots:
                        page.screenshot(path=str(screenshots/name), full_page=True)
                def refresh_settings():
                    page.goto(origin+'/settings')
                    form = page.locator('form[action="/refresh?return_to=settings"]')
                    assert form.count() == 1
                    submit(form)
                    assert urlsplit(page.url).path == '/settings'
                    assert parse_qs(urlsplit(page.url).query).get('refreshed') == ['1']
                def card_filter(identifier):
                    form = page.locator('form[method=get]').filter(has=page.locator('select[name=card]'))
                    assert form.count() == 1
                    form.locator('[name=card]').select_option(identifier)
                    form.locator('button[type=submit]').click()
                    page.wait_for_load_state('networkidle')
                page.goto(origin+'/setup')
                form = page.locator('form[action="/setup"]')
                form.locator('[name=password]').fill(password)
                form.locator('[name=confirm_password]').fill(password)
                submit(form)
                page.goto(origin+'/settings')
                form = page.locator('form[action="/settings/paloalto"]')
                open_form(form)
                form.locator('[name=card_number]').fill(primary)
                form.locator('[name=pin]').fill(pin)
                submit(form)
                refresh_settings()
                from hub.store import Store
                from hub.cli import export_snapshot
                store = Store.open_readonly(state)
                with store.connection() as con:
                    original_cipher = con.execute('SELECT credentials FROM accounts WHERE library_id=?',('paloalto',)).fetchone()[0]
                    original_items = [tuple(r) for r in con.execute('SELECT * FROM items WHERE library_id=? ORDER BY ordinal',('paloalto',))]
                key_before = (state/'fernet.key').read_bytes()
                page.goto(origin+'/settings')
                add = page.locator('form[action="/settings/libraries/paloalto/cards"]')
                open_form(add)
                add.locator('[name=label]').fill('Partner')
                add.locator('[name=card_number]').fill(partner)
                add.locator('[name=pin]').fill(partner_pin)
                submit(add)
                with store.connection() as con:
                    assert con.execute('SELECT credentials FROM accounts WHERE library_id=?',('paloalto',)).fetchone()[0] == original_cipher
                    assert [tuple(r) for r in con.execute('SELECT * FROM items WHERE library_id=? ORDER BY ordinal',('paloalto',))] == original_items
                cards = store.cards('paloalto', include_disabled=True)
                partner_id = next(c['card_id'] for c in cards if c['label']=='Partner')
                assert {c['card_id'] for c in cards} == {'paloalto',partner_id}
                refresh_settings()
                items = store.items('paloalto')
                assert len([i for i in items if i['item_id']=='shared-copy']) == 2
                assert {i['card_id'] for i in items if i['item_id']=='shared-copy'} == {'paloalto',partner_id}
                edit = page.locator('form[action="/settings/cards/paloalto"]')
                open_form(edit)
                edit.locator('[name=label]').fill('Mine')
                edit.locator('[name=enabled]').select_option('true')
                submit(edit)
                hidden()
                screenshot('household-settings-desktop.png')
                page.goto(origin+'/?library=paloalto')
                assert 'Mine' in page.locator('.collection').inner_text() and 'Partner' in page.locator('.collection').inner_text()
                assert page.get_by_text('Shared title', exact=True).count() == 2
                card_filter(partner_id)
                query = parse_qs(urlsplit(page.url).query)
                assert query.get('card') == [partner_id] and query.get('library') == ['paloalto']
                assert 'Partner only' in page.locator('.collection').inner_text()
                assert 'Fourth title' not in page.locator('.collection').inner_text()
                page.goto(origin+'/calendar?library=paloalto&month=2028-02')
                day = page.locator('.calendar-month-grid td').filter(has=page.locator('time.day-number[datetime="2028-02-16"]'))
                assert day.count() == 1
                assert day.locator('.calendar-visible-titles > li').count() == 3
                assert day.locator('li:visible').count() == 3
                more = day.locator('details.calendar-more')
                assert more.count() == 1 and more.get_attribute('open') is None
                summary = more.locator('summary')
                summary.focus()
                summary.press('Enter')
                assert more.get_attribute('open') is not None
                due = [i for i in store.items('paloalto') if i['kind']=='loan' and i['due_date']=='2028-02-16']
                assert day.locator('li:visible').count() == len(due)
                assert day.get_by_text('Shared title', exact=True).count() == 2
                assert all(text not in day.inner_text() for text in ('Synthetic author','Checked Out','Format:','Palo Alto City Library'))
                assert day.locator('.subline,.badge,.deadline').count() == 0
                summary.press('Enter')
                assert day.locator('li:visible').count() == 3
                screenshot('household-calendar-desktop.png')
                page.set_viewport_size({'width':390,'height':844})
                assert page.locator('.calendar-agenda').is_visible()
                agenda = page.locator('.calendar-agenda .agenda-day').filter(has=page.locator('time[datetime="2028-02-16"]'))
                assert agenda.locator('li:visible').count() == 3
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                screenshot('household-calendar-mobile.png')
                page.goto(origin+'/settings')
                pause = page.locator(f'form[action="/settings/cards/{partner_id}"]')
                open_form(pause)
                pause.locator('[name=enabled]').select_option('false')
                submit(pause)
                assert not any(i['card_id']==partner_id for i in store.items('paloalto'))
                assert any(i['card_id']=='paloalto' for i in store.items('paloalto'))
                resume = page.locator(f'form[action="/settings/cards/{partner_id}"]')
                open_form(resume)
                resume.locator('[name=enabled]').select_option('true')
                submit(resume)
                assert any(i['card_id']==partner_id for i in store.items('paloalto'))
                reveal = page.locator('form[action="/settings/cards/paloalto/reveal"]')
                open_form(reveal)
                reveal.locator('[name=dashboard_password]').fill('synthetic-wrong-password')
                submit(reveal, expected=401)
                page.goto(origin+'/settings')
                reveal = page.locator('form[action="/settings/cards/paloalto/reveal"]')
                open_form(reveal)
                reveal.locator('[name=dashboard_password]').fill(password)
                submit(reveal, expected=200, sensitive=True)
                assert primary in page.content() and pin in page.content()
                page.goto(origin+'/settings')
                hidden()
                screenshot('household-settings-mobile.png')
                with store.connection() as con:
                    partner_cipher = con.execute('SELECT credentials FROM accounts WHERE library_id=?',(partner_id,)).fetchone()[0]
                partner_before = [i for i in store.items('paloalto') if i['card_id']==partner_id]
                edit_credentials = page.locator('form[action="/settings/paloalto"]')
                open_form(edit_credentials)
                edit_credentials.locator('[name=card_number]').fill('')
                edit_credentials.locator('[name=pin]').fill(updated_pin)
                submit(edit_credentials)
                assert [i for i in store.items('paloalto') if i['card_id']==partner_id] == partner_before
                with store.connection() as con:
                    assert con.execute('SELECT credentials FROM accounts WHERE library_id=?',(partner_id,)).fetchone()[0] == partner_cipher
                refresh_settings()
                assert (state/'fernet.key').read_bytes() == key_before
                exported = export_snapshot(store)
                assert len([i for i in exported['items'] if i['item_id']=='shared-copy']) == 2
                assert all(value not in str(exported) for value in all_secrets)
                with httpx.Client(base_url=origin,verify=False,trust_env=False,timeout=10) as probe:
                    for cookie in context.cookies():
                        probe.cookies.set(cookie['name'],cookie['value'],domain='127.0.0.1',path='/')
                    assert probe.get('/settings/cards/paloalto/reveal').status_code in (404,405)
                    csrf = page.locator('input[name=csrf_token]').first.get_attribute('value')
                    denied = probe.post('/refresh?return_to=https://evil.invalid/',data={'csrf_token':csrf},headers={'origin':origin})
                    assert denied.status_code == 400 and not denied.headers.get('location','').startswith('https://evil.invalid')
                assert not external and not errors
                print('PASS native Settings refresh return, add/label/pause/resume independent cards, scoped PIN update and card filters')
                print('PASS same provider IDs/copies retained across two cards; normal pages/exports hide secrets; explicit reauthenticated reveal only')
                print('PASS title-only calendar: three initially visible, keyboard Show-more, duplicate titles, desktop/mobile layout')
            finally:
                browser.close()
    print('PASS synthetic HTTPS server/state removed; no real catalogs or production data accessed')


if __name__=='__main__':
    smoke()
