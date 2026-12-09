"""Synthetic completeness headers must never replace a last-good snapshot."""
from datetime import date

import httpx
import pytest

from hub import vega
from hub.providers import Credentials, LibraryItem, Snapshot
from hub.store import Store
from hub.sync import SyncService
from test_vega import SyntheticFlow


@pytest.mark.parametrize('header,value', [
    ('X-Total-Elements', '2'),
    ('X-Limit', '1'),
    ('X-Page-Size', '1'),
    ('X-Result-Count', '2'),
    ('X-Result-Count', '1'),
    ('X-Record-Count', '2'),
    ('X-Offset', '0'),
    ('X-Max-Items', '1'),
    ('X-Total-Records', '2'),
    ('X_Total_Elements', '2'),
    ('Pagination-Limit', '1'),
    ('X-PageSize', '1'),
    ('X-HasNext', 'true'),
    ('X-Has-Next', 'true'),
    ('X-TotalRecords', '2'),
    ('x-totalrecords', '2'),
    ('X-TOTALRECORDS', '2'),
    ('X-PageCount', '2'),
    ('x-pagecount', '2'),
    ('X-PAGECOUNT', '2'),
    ('X-MaxResults', '1'),
    ('x-maxresults', '1'),
    ('X-MAXRESULTS', '1'),
])
def test_unhandled_count_cap_or_page_header_preserves_snapshot(tmp_path, monkeypatch, header, value):
    store = Store(tmp_path/'synthetic-state')
    store.add_library('Synthetic Mountain View', vega.CATALOG)
    store.set_credentials('mountainview', Credentials('synthetic-card', 'synthetic-pin'))
    store.save_snapshot('mountainview', Snapshot((LibraryItem('loan', 'Synthetic previous snapshot', 'Checked Out',
        due_date=date(2028,2,29), item_id='previous-copy', format='Book', source_url=vega.CATALOG),)))
    before = store.items('mountainview')
    success = next(s for s in store.status() if s['library_id']=='mountainview')['last_success']
    flow = SyntheticFlow()
    def capped(request):
        response = flow(request)
        if request.url.path == vega.CHECKOUTS:
            response.headers[header] = value
        return response
    real_fetch = vega.fetch
    monkeypatch.setattr(vega, 'fetch', lambda card,pin,**kwargs:
        real_fetch(card,pin,transport=httpx.MockTransport(capped),**kwargs))
    result = SyncService(store).sync('mountainview')['mountainview']
    assert not result['ok']
    assert result['error_code'] == 'ConnectorUnavailable'
    assert store.items('mountainview') == before
    state = next(s for s in store.status() if s['library_id']=='mountainview')
    assert state['last_success'] == success and state['stale']
    assert 'synthetic-' not in str(result)


def test_rate_limits_are_not_collection_caps():
    flow = SyntheticFlow()
    def rate_headers(request):
        response = flow(request)
        if request.url.path == vega.CHECKOUTS:
            response.headers.update({'X-RateLimit-Limit':'100', 'RateLimit-Remaining':'99',
                                     'X-Rate-Limit-Request-Count':'1'})
        return response
    result = vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(rate_headers))
    assert result.complete and len(result.items) == 2


@pytest.mark.parametrize('words', [
    ('Total','Records'), ('Page','Count'), ('Max','Results'), ('Record','Count'),
    ('Has','Next'), ('Page','Size'), ('Result','Limit'), ('Continuation','Token'),
    ('Next','Link'), ('Content','Range'),
])
@pytest.mark.parametrize('separator', ['-', '_', ''])
@pytest.mark.parametrize('lettercase', ['lower', 'upper'])
def test_header_quantity_detection_is_separator_and_case_invariant(words, separator, lettercase):
    # HTTP/2 and HTTPX can erase camelCase boundaries before this code sees
    # headers. Test compact/lowercase names, not just original display casing.
    name = getattr('X'+separator+separator.join(words), lettercase)()
    session = vega._Session(None)
    session.request = lambda *a,**k: (200, httpx.Headers({'content-type':'application/json',name:'2'}), b'[{}]')
    with pytest.raises(vega.ConnectorError, match='incomplete_response'):
        session.json(vega.API+vega.CHECKOUTS, collection=True)


def test_nonquantity_account_metadata_is_not_mistaken_for_a_count():
    session = vega._Session(None)
    session.request = lambda *a,**k: (200, httpx.Headers({'content-type':'application/json',
        'X-Account-Id':'synthetic-opaque','X-RateLimit-Remaining':'99'}), b'[]')
    assert session.json(vega.API+vega.CHECKOUTS, collection=True) == []
