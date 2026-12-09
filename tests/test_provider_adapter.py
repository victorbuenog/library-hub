"""Real connector adapter contract; transport is mocked, never real credentials."""
from copy import deepcopy
from datetime import date
import pytest

from hub import bibliocommons
from hub.providers import Credentials, fetch_snapshot, InvalidSnapshot, LibraryItem, Snapshot, ConnectorUnavailable
from hub.store import Store
from hub.sync import SyncService


def response():
    return {
        'loans':[{'id':'loan-1', 'title':'Physical book', 'author':'Author', 'due_date':'2026-11-20',
                  'pickup_by':None,'pickup_location':None,'status':'CHECKED_OUT','format':'BOOK',
                  'source_url':'https://paloalto.bibliocommons.com/v2/checkedout'}],
        'holds':[{'id':'hold-1', 'title':'Ready book', 'author':None,'due_date':None,
                  'pickup_by':'2026-11-15','pickup_location':'Main','status':'READY_FOR_PICKUP','format':'BOOK',
                  'source_url':'https://paloalto.bibliocommons.com/v2/holds'}],
    }


def test_default_adapter_real_callable_keys_dates_and_safe_fields(monkeypatch):
    calls = []
    def fetch(library, username, pin):
        calls.append((library,username,pin))
        return response()
    monkeypatch.setattr(bibliocommons, 'fetch', fetch)
    snapshot = fetch_snapshot('paloalto', Credentials('fake-card', 'fake-pin'))
    assert calls == [('paloalto','fake-card','fake-pin')]
    assert snapshot.complete and len(snapshot.items) == 2
    loan, hold = snapshot.items
    assert loan.kind == 'loan' and loan.due_date == date(2026,11,20)
    assert loan.item_id == 'loan-1' and loan.format == 'BOOK'
    assert loan.source_url == 'https://paloalto.bibliocommons.com/v2/checkedout'
    assert hold.kind == 'hold' and hold.pickup_deadline == date(2026,11,15)
    assert hold.pickup_location == 'Main' and hold.status == 'Ready For Pickup'
    assert hold.due_date is None and loan.pickup_deadline is None


@pytest.mark.parametrize('damage', ['missing-holds','partial','date','source','digital-kind','wrong-kind-date'])
def test_adapter_rejects_incomplete_or_invalid_response(monkeypatch, damage):
    data = response()
    if damage == 'missing-holds':
        del data['holds']
    elif damage == 'partial':
        data['complete'] = False
    elif damage == 'date':
        data['loans'][0]['due_date'] = '20261120'
    elif damage == 'source':
        data['holds'][0]['source_url'] = 'https://evil.invalid/?secret=bad'
    elif damage == 'digital-kind':
        data['loans'][0]['format'] = 'EBOOK'
    elif damage == 'wrong-kind-date':
        data['holds'][0]['due_date'] = '2026-11-20'
    monkeypatch.setattr(bibliocommons, 'fetch', lambda *_:data)
    with pytest.raises(InvalidSnapshot):
        fetch_snapshot('paloalto', Credentials('fake-card','fake-pin'))


def test_connector_failure_retains_snapshot_without_secret_messages(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state')
    store.set_credentials('paloalto', Credentials('fake-card', 'fake-pin'))
    SyncService(store, lambda *_: Snapshot((LibraryItem('loan','Saved','out'),))).sync('paloalto')
    def failure(*_):
        raise bibliocommons.ConnectorError('network_error')
    monkeypatch.setattr(bibliocommons, 'fetch', failure)
    report = SyncService(store).sync('paloalto')
    assert not report['paloalto']['ok']
    assert store.items()[0]['title'] == 'Saved'
    assert store.status()[0]['stale']
    assert report['paloalto']['error_code'] == 'ConnectorUnavailable'


@pytest.mark.parametrize('source', ['https://evil.invalid/x', {'bad': 'metadata'}, 'isbn=x&client=bad',
                                    'isbn=9780679405429/SC.GIF&client=sjpl&type=xw12&oclc='])
def test_sync_discards_bad_optional_cover_but_keeps_complete_snapshot(tmp_path, source):
    store = Store(tmp_path / 'state')
    store.set_credentials('paloalto', Credentials('fake-card', 'fake-pin'))
    old = Snapshot((LibraryItem('loan', 'Old', 'out', item_id='old'),))
    assert SyncService(store, lambda *_: old).sync('paloalto')['paloalto']['ok']
    new = Snapshot((LibraryItem('loan', 'New', 'out', item_id='new', format='DVD', cover_source=source),))
    assert SyncService(store, lambda *_: new).sync('paloalto')['paloalto']['ok']
    saved = store.items()
    assert len(saved) == 1 and saved[0]['title'] == 'New'
    assert saved[0]['item_id'] == 'new' and saved[0]['cover_source'] is None
    assert saved[0]['format'] == 'DVD' and saved[0]['material_scope'] == 'physical'


def test_bad_optional_cover_does_not_mask_invalid_snapshot(tmp_path):
    from hub.providers import validate_snapshot, IncompleteSnapshot
    invalid = LibraryItem('loan', '', 'out', cover_source={'bad': 'metadata'})
    with pytest.raises(InvalidSnapshot):
        validate_snapshot(Snapshot((invalid,)))
    with pytest.raises(IncompleteSnapshot):
        validate_snapshot(Snapshot((invalid,), complete=False))
