"""Native HTTPS Sales acceptance, against temporary synthetic state only."""
import json
import os
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright
from smoke_support import synthetic_portal

BOOTSTRAP = '''
from datetime import datetime
import os, sys
from pathlib import Path
import uvicorn
import hub.app as hub
from hub.config import Settings
from hub.providers import LA
class DemoClock(datetime):
    @classmethod
    def now(cls, tz=None):
        value = datetime(2026, 12, 3, 12, tzinfo=LA)
        return value.astimezone(tz) if tz else value.replace(tzinfo=None)
hub.datetime = DemoClock
settings = Settings(data_dir=Path(os.environ['LIBRARY_HUB_DATA_DIR']), worker_enabled=False,
    allowed_hosts=('127.0.0.1',), trusted_origins=(os.environ['LIBRARY_HUB_SMOKE_ORIGIN'],))
uvicorn.run(hub.create_app(settings), fd=int(sys.argv[1]), ssl_keyfile=sys.argv[2], ssl_certfile=sys.argv[3], access_log=False)
'''


def main():
    password = secrets.token_urlsafe(24)
    with synthetic_portal(BOOTSTRAP, (password,)) as (origin, state):
        parent = state/'public-sales'
        parent.mkdir(mode=0o700)
        record = {'title': 'Example Branch Winter Film & TV Sale', 'video': True,
                  'inventory': 'Blu-rays, DVDs and TV box sets', 'prices': 'Discs $1 each',
                  'preview': 'Members preview 9 to 10 a.m.', 'notes': 'Books too',
                  'location': 'Example Library, 123 Main St',
                  'source_url': 'https://sjpl.bibliocommons.com/v2/events/111111111111111111111111',
                  'sessions': [{'date': '2026-12-12', 'start': '09:00', 'end': '10:00', 'preview': True, 'label': 'Members preview'},
                               {'date': '2026-12-12', 'start': '10:00', 'end': '15:00', 'label': 'Public sale'},
                               {'date': '2026-12-13', 'start': '10:00', 'end': '13:00', 'label': 'Bag sale'}]}
        (parent/'snapshot.json').write_text(json.dumps({'sjpl': {'status':'ok', 'checked_at':'2026-12-03T12:00:00-08:00',
                                                                'events':[record]}}))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['LIBRARY_HUB_SMOKE_CHROMIUM'], headless=True)
            context = browser.new_context(ignore_https_errors=True, viewport={'width':1280,'height':900})
            page = context.new_page()
            outbound = []
            context.on('request', lambda request: outbound.append(request.url) if not request.url.startswith(origin) else None)
            page.goto(origin+'/sales')
            assert page.url == origin+'/setup'
            page.locator('[name=password]').fill(password)
            page.locator('[name=confirm_password]').fill(password)
            page.get_by_role('button', name='Create private hub').click()
            page.get_by_role('navigation', name='Main navigation').get_by_role('link', name='Sales').click()
            assert page.url == origin+'/sales'
            assert page.get_by_role('navigation', name='Main navigation').get_by_role('link', name='Sales').get_attribute('aria-current') == 'page'
            for text in (record['title'], record['inventory'], record['prices'], record['preview']):
                assert page.get_by_text(text, exact=True).count() == 1, text
            assert page.get_by_text(record['location']).is_visible()
            links = page.locator('a[href^="https://calendar.google.com/"]').all()
            queries = [(link, parse_qs(urlsplit(link.get_attribute('href')).query)) for link in links]
            sale_links = [(link, query) for link, query in queries if record['title'] in query.get('text', [''])[0]]
            assert len(sale_links) == 4, [q.get('text') for _, q in queries]
            assert {q['dates'][0] for _, q in sale_links} == {
                '20261212T170000Z/20261212T180000Z', '20261212T180000Z/20261212T230000Z',
                '20261213T180000Z/20261213T210000Z', '20261212/20261214',
            }
            assert all(q['stz'] == q['etz'] == ['America/Los_Angeles']
                       for _, q in sale_links if 'T' in q['dates'][0])
            assert all('noreferrer' in link.get_attribute('rel').split() and
                       link.get_attribute('target') == '_blank' for link, _ in sale_links)
            assert not outbound, outbound
            screenshots = os.environ.get('LIBRARY_SALES_SMOKE_SCREENSHOTS')
            if screenshots:
                Path(screenshots).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(Path(screenshots)/'sales-desktop.png'))
            page.set_viewport_size({'width':360,'height':800})
            page.emulate_media(color_scheme='dark')
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
            assert page.get_by_text(record['title'], exact=True).is_visible()
            if screenshots:
                page.screenshot(path=str(Path(screenshots)/'sales-mobile.png'))
            browser.close()
    print('PASS: native private Sales navigation, live HTML details, four calendar links, mobile width, and no outbound requests before a click')


if __name__ == '__main__':
    main()
