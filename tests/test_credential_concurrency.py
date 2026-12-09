"""Deterministic concurrent HTTP edits against isolated synthetic state."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import Credentials
from hub.store import Store


@pytest.mark.parametrize('default', [True, False])
@pytest.mark.parametrize('second_pin', ['replacement-pin', ''])
def test_partial_edit_merges_at_write_time(tmp_path, monkeypatch, default, second_pin):
    store = Store(tmp_path / 'state')
    store.set_admin_password('synthetic-dashboard-password')
    store.set_credentials('paloalto', Credentials('initial-number', 'initial-pin'))
    other = store.add_card('paloalto', 'Other', Credentials('other-number', 'other-pin'))
    card = 'paloalto' if default else other
    path = '/settings/paloalto' if default else f'/settings/cards/{card}/credentials'
    token, csrf = store.new_session(authenticated=True)
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False,
                              trusted_origins=('https://localhost',)), store=store)
    entered, resume = Event(), Event()
    original = store.set_card_credentials

    def paused(card_id, credentials, *args, **kwargs):
        if credentials.pin == 'partial-pin':
            entered.set()
            if not resume.wait(10):
                raise AssertionError('second request did not finish')
        return original(card_id, credentials, *args, **kwargs)

    monkeypatch.setattr(store, 'set_card_credentials', paused)
    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        client.cookies.set(COOKIE, token)
        def post(number, pin):
            return client.post(path, data={'csrf_token': csrf, 'card_number': number, 'pin': pin},
                               headers={'origin': 'https://localhost'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(post, '', 'partial-pin')
            try:
                assert entered.wait(10), 'first request did not reach write'
                second = pool.submit(post, 'replacement-number', second_pin).result(timeout=10)
            finally:
                resume.set()
            first = first.result(timeout=10)
    assert (first.status_code, second.status_code) == (303, 303)
    assert store.get_card_credentials(card) == Credentials('replacement-number', 'partial-pin')
    untouched = other if default else 'paloalto'
    expected = Credentials('other-number', 'other-pin') if default else Credentials('initial-number', 'initial-pin')
    assert store.get_card_credentials(untouched) == expected
    for response in (first, second):
        assert 'replacement-number' not in response.text
        assert 'partial-pin' not in response.text
