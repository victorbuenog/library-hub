"""Title-only calendar presentation; synthetic records and temporary state only."""
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import Credentials, LibraryItem, Snapshot
from hub.store import Store
from hub.sync import SyncService


TEMPLATES = Path(__file__).resolve().parents[1] / 'hub' / 'templates'
PRIVATE_METADATA = ('Private author', 'PRIVATE_FORMAT', 'Private status',
                    'Private pickup', 'Private owner', 'Private library')


class Element:
    def __init__(self, tag, attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    @property
    def text(self):
        return ''.join(child.text if isinstance(child, Element) else child
                       for child in self.children)

    def find(self, tag=None, *, class_name=None, **attrs):
        found = []
        for child in self.children:
            if not isinstance(child, Element):
                continue
            if ((tag is None or child.tag == tag)
                    and (class_name is None or class_name in child.attrs.get('class', '').split())
                    and all(child.attrs.get(key) == value for key, value in attrs.items())):
                found.append(child)
            found.extend(child.find(tag, class_name=class_name, **attrs))
        return found


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.root = Element('root')
        self.stack = [self.root]
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        element = Element(tag, attrs)
        self.stack[-1].children.append(element)
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
                       'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append(element)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def assert_compact_titles(section, titles):
    visible = section.find('ul', class_name='calendar-visible-titles')
    assert len(visible) == bool(titles)
    assert ([item.text for item in visible[0].find('li')] if visible else []) == titles[:3]
    details = section.find('details', class_name='calendar-more')
    assert len(details) == (len(titles) > 3)
    if details:
        assert 'open' not in details[0].attrs
        assert details[0].find('summary')[0].text == f'Show {len(titles) - 3} more'
        assert [item.text for item in details[0].find('li')] == titles[3:]
        assert len(details[0].find('ul')) == 1
    assert [item.text for item in section.find('li')] == titles
    for item, title in zip(section.find('li'), titles):
        assert item.attrs == {'class': 'calendar-item', 'title': title}
        assert all(isinstance(child, str) for child in item.children)
    assert not any(value in section.text for value in PRIVATE_METADATA)
    assert not section.find('article')
    assert not section.find('img')
    assert not section.find('script')
    assert not section.find(class_name='media-icon')


def render_titles(titles):
    environment = Environment(loader=FileSystemLoader(TEMPLATES),
                              autoescape=select_autoescape(['html']))
    macro = environment.get_template('_item_macros.html').module.calendar_titles
    items = [dict(title=title, author=PRIVATE_METADATA[0], format=PRIVATE_METADATA[1],
                  status=PRIVATE_METADATA[2], pickup_location=PRIVATE_METADATA[3],
                  card_owner=PRIVATE_METADATA[4], library_name=PRIVATE_METADATA[5],
                  kind='hold', queue_position=42, pickup_deadline='2028-02-15')
             for title in titles]
    return str(macro(items))


@pytest.mark.parametrize('count', [0, 1, 3, 4, 12])
def test_title_macro_caps_initial_list_and_preserves_exact_remainder(count):
    titles = [f'Title {index}' for index in range(count)]
    html = render_titles(titles)
    assert_compact_titles(Markup(html).root, titles)
    assert '<time' not in html and 'Queue position' not in html


@pytest.mark.parametrize('count', [1, 4, 8])
def test_title_macro_escapes_text_and_tooltips_without_deduplicating(count):
    title = '<script>alert("title")</script> & " onmouseover="bad" <img src=x>'
    html = render_titles([title] * count)
    assert '<script>' not in html and '<img src=x>' not in html
    assert '&lt;script&gt;' in html and '&amp;' in html
    assert_compact_titles(Markup(html).root, [title] * count)


@pytest.fixture
def portal(tmp_path):
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-calendar-test-password')
    token, _ = store.new_session(authenticated=True)
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False,
                              trusted_origins=('https://localhost',)),
                     store=store, connector=lambda *_: Snapshot(()))
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        yield client, store


@pytest.mark.parametrize('count', [0, 1, 3, 4, 12])
def test_desktop_mobile_and_whole_undated_section_share_title_only_caps(portal, count):
    client, store = portal
    titles = ['Repeated <title> & "copy"'] * count
    items = []
    for deadline in (date(2028, 2, 15), None):
        for index, title in enumerate(titles):
            items.append(LibraryItem(
                'loan' if index % 2 == 0 else 'hold', title, PRIVATE_METADATA[2],
                author=PRIVATE_METADATA[0], format=PRIVATE_METADATA[1],
                due_date=deadline if index % 2 == 0 else None,
                pickup_deadline=deadline if index % 2 else None,
                pickup_location=PRIVATE_METADATA[3], queue_position=42,
                item_id=f'{deadline}-{index}'))
    store.set_credentials('paloalto', Credentials('synthetic-card', 'synthetic-pin'))
    assert SyncService(store, lambda *_: Snapshot(tuple(items))).sync('paloalto')['paloalto']['ok']
    response = client.get('/calendar?month=2028-02&library=paloalto')
    assert response.status_code == 200
    calendar = response.context['calendar']
    assert calendar['dated_count'] == count
    assert len(calendar['undated']) == count
    assert sum(len(cell['items']) for week in calendar['weeks'] for cell in week if cell) == count
    assert sum(len(cell['items']) for cell in calendar['agenda']) == count
    markup = Markup(response.text).root
    desktop = markup.find(class_name='calendar-month-grid')[0]
    day = next(cell for cell in desktop.find('td')
               if cell.find('time', datetime='2028-02-15'))
    agenda = markup.find(class_name='calendar-agenda')[0]
    undated = markup.find(id='calendar-undated')[0]
    assert_compact_titles(day, titles)
    assert_compact_titles(agenda, titles)
    assert_compact_titles(undated, titles)
    assert len(desktop.find('time')) == 29
    assert len(agenda.find('time')) == bool(count)
    assert not undated.find('time')
    assert f'{count} deadlines in this month' in response.text
    assert f'{count} with no deadline reported' in response.text
    assert len(markup.find('details', id='library-status')) == 1
