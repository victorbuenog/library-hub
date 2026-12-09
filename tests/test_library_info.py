from datetime import datetime

from fastapi.testclient import TestClient

from hub.app import COOKIE, create_app
from hub.config import Settings
from hub.providers import LA
from hub.store import Store


def test_library_info_is_authenticated_and_highlights_local_today(monkeypatch, tmp_path):
    import hub.library_info as info

    monkeypatch.setattr(info, 'LOCATIONS', {
        'paloalto': {
            'source_url': 'https://official.example/paloalto/locations',
            'verified_on': '2026-11-17',
            'branches': [{
                'name': 'Synthetic Main Branch',
                'address': '123 Example St, Palo Alto, CA 94301',
                'hours': {'Tuesday': '10 AM–6 PM'},
                'source_url': 'https://official.example/paloalto/main',
            }],
        },
    })

    class DemoClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 11, 17, 12, tzinfo=LA)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr('hub.app.datetime', DemoClock)
    store = Store(tmp_path / 'private')
    store.set_admin_password('synthetic-private-test-password')
    token, _ = store.new_session(authenticated=True)
    app = create_app(Settings(data_dir=store.directory, worker_enabled=False), store=store)

    with TestClient(app, base_url='https://localhost', follow_redirects=False) as client:
        unauthenticated = client.get('/library-info')
        assert unauthenticated.status_code == 303
        assert unauthenticated.headers['location'] == '/login'

        client.cookies.set(COOKIE, token)
        response = client.get('/library-info')

    assert response.status_code == 200
    assert 'Library Info' in response.text
    assert 'Synthetic Main Branch' in response.text
    assert 'Tuesday' in response.text and '<strong>10 AM–6 PM</strong>' in response.text
    assert 'class="today-hours"' in response.text and 'Today' in response.text
    assert '123 Example St, Palo Alto, CA 94301' in response.text
    assert 'https://www.google.com/maps/search/?api=1&amp;query=123+Example+St%2C+Palo+Alto%2C+CA+94301' in response.text
    assert 'No verified branch schedule is available for this added catalog yet.' in response.text


def test_dataset_covers_all_five_networks_and_forty_one_public_branches():
    from hub.library_info import LOCATIONS, WEEKDAYS

    expected_counts = {'paloalto': 5, 'sjpl': 25, 'sunnyvale': 2, 'sccl': 8, 'mountainview': 1}
    assert {key: len(value['branches']) for key, value in LOCATIONS.items()} == expected_counts
    seen = set()
    for network_id, info in LOCATIONS.items():
        assert info['source_url'].startswith('https://')
        for branch in info['branches']:
            assert branch['name'] and branch['address'] and branch['source_url'].startswith('https://')
            assert branch['directions_url'].startswith('https://www.google.com/maps/')
            hours = {day.lower(): value for day, value in branch['hours'].items()}
            assert all(hours.get(day.lower()) for day in WEEKDAYS)
            identity = (network_id, branch['name'])
            assert identity not in seen
            seen.add(identity)
    assert len(seen) == 41

