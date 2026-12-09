"""UNIT-TEST-ONLY synthetic responses, not authenticated provider fixtures.

Network access is impossible: every connector request uses MockTransport. The
hypothetical populated records exercise fail-closed parsing; passing tests do
not establish login success or production schema compatibility.
"""
import json
import gzip
from urllib.parse import parse_qs

import httpx
import pytest

from hub.bibliocommons import BiblioCommonsClient, ConnectorError

HOST = "https://paloalto.bibliocommons.com"
LOGIN = "/user/login?destination=%2Fv2%2Fcheckedout"


def login_form(action=HOST + LOGIN, token="unit-csrf"):
    return f'''<meta name="csrf-param" content="authenticity_token">
    <meta name="csrf-token" content="{token}">
    <form method="post" action="{action}">
    <input type="hidden" name="utf8" value="✓">
    <input type="hidden" name="local" value="false">
    <input type="hidden" name="authenticity_token" value="{token}">
    <input type="text" name="name"><input type="password" name="user_pin">
    <input type="submit" name="commit" value="Log In"></form>'''


def state():
    return {
        "app": {"libraryDomain": "paloalto", "baseURL": HOST},
        "library": {"id": 7},
        "auth": {"currentUserId": 101, "sessionId": "unit-session",
                 "authToken": "unit-access", "loginError": None},
        "entities": {"users": {"101": {"id": 101, "loggedIn": True, "accounts": [201]}},
                     "accounts": {"201": {"id": 201, "libId": 7}}},
    }


def state_html(value):
    return '<script type="application/json" data-iso-key="_0">' + json.dumps(value) + '</script>'


def loan(identifier="loan-1", **changes):
    return dict(checkoutId=identifier, metadataId="bib-1", dueDate="2026-12-03",
                materialType="PHYSICAL", format="BOOK", status="OUT", **changes)


def hold(identifier="hold-1", **changes):
    row = dict(holdsId=identifier, metadataId="bib-1", pickupByDate="2026-11-20",
               expiryDate="2027-01-01", materialType="PHYSICAL",
               pickupLocation={"code": "MAIN", "name": "Main Library"},
               status="READY_FOR_PICKUP")
    row.update(changes)
    return row


def payload(kind, rows=(), *, page=1, limit=25, count=None, pages=None):
    count = len(rows) if count is None else count
    pages = max(1, (count + limit - 1) // limit) if pages is None else pages
    field = "checkoutId" if kind == "checkouts" else "holdsId"
    summary_key = "checkedout" if kind == "checkouts" else "holds"
    # Synthetic summary for all pages, not just page-local rows.
    status = rows[0]["status"] if rows else ("OUT" if kind == "checkouts" else "NOT_READY")
    return {"borrowing": {
        kind: {"items": [r[field] for r in rows],
               "pagination": {"count": count, "limit": limit, "page": page, "pages": pages}},
        "summaries": {summary_key: {"status": {status: {"PHYSICAL": count, "DIGITAL": 4}}}}},
        "entities": {kind: {r[field]: r for r in rows},
                     "bibs": {"bib-1": {"id": "bib-1", "briefInfo": {
                         "title": "Synthetic title", "subtitle": "Unit tests only",
                         "authors": ["Example, A.", "Example, B."], "format": "BOOK"}}}}}


class Site:
    def __init__(self, library="paloalto"):
        self.library = library
        self.base = f"https://{library}.bibliocommons.com"
        self.requests = []
        self.login_html = login_form(self.base + LOGIN)
        self.account_state = state()
        self.account_state["app"].update(libraryDomain=library, baseURL=self.base)
        self.account_html: str | None = None
        self.sdk: str | None = None
        self.post_response: httpx.Response | None = None
        self.gateway = {}
        self.responses = {}
        self.checkouts = payload("checkouts", [loan()])
        self.holds = payload("holds", [hold()])

    def handle(self, request):
        self.requests.append(request)
        key = (request.method, request.url.host, request.url.path)
        if key in self.responses:
            return self.responses[key](request)
        if request.url.host == "gateway.bibliocommons.com":
            assert request.method == "GET"
            assert request.url.path in {
                f"/v2/libraries/{self.library}/checkouts",
                f"/v2/libraries/{self.library}/holds",
            }
            assert request.headers["X-Session-Id"] == "unit-session"
            assert request.headers["X-Access-Token"] == "unit-access"
            assert request.url.params["accountId"] == "201"
            assert request.url.params["materialType"] == "PHYSICAL"
            assert "status" not in request.url.params
            kind = request.url.path.rsplit("/", 1)[-1]
            page = int(request.url.params["page"])
            body = self.gateway.get((kind, page), getattr(self, kind))
            if isinstance(body, httpx.Response):
                return body
            return httpx.Response(200, json=body)
        assert request.url.host == f"{self.library}.bibliocommons.com"
        if request.method == "POST":
            assert request.url.path == "/user/login"
            assert dict(request.url.params) == {"destination": "/v2/checkedout"}
            form = parse_qs(request.content.decode())
            assert form == {"name": ["unit-user"], "user_pin": ["unit-pin"],
                            "authenticity_token": ["unit-csrf"], "utf8": ["✓"],
                            "local": ["false"], "commit": ["Log In"]}
            return self.post_response or httpx.Response(302, headers={"location": "/v2/checkedout"})
        if request.url.path == "/user/login":
            return httpx.Response(200, text=self.login_html)
        if request.url.path == "/v2/sdk.js":
            assert self.sdk is not None
            return httpx.Response(200, text=self.sdk)
        assert request.url.path in ("/v2/checkedout", "/v2/holds", "/checkedout", "/holds")
        return httpx.Response(200, text=self.account_html if self.account_html is not None else state_html(self.account_state))

    def fetch(self, **options):
        return BiblioCommonsClient(transport=httpx.MockTransport(self.handle), **options).fetch(
            self.library, "unit-user", "unit-pin")


def test_catalog_sso_bridge_sets_session_without_following_website_token():
    site = Site()
    site.post_response = httpx.Response(302, headers={"location":"/sso/web?token=unit-sso-token"})
    def bridge(request):
        assert request.method == 'GET' and not request.content
        assert dict(request.url.params) == {'token':'unit-sso-token'}
        return httpx.Response(302, headers={
            'set-cookie':'catalog_auth=unit-cookie; Path=/; Secure; HttpOnly',
            'location':'https://library.cityofpaloalto.org/core/sso?token=unit-site-token'})
    site.responses[('GET','paloalto.bibliocommons.com','/sso/web')] = bridge
    def account(request):
        assert 'catalog_auth=unit-cookie' in request.headers.get('cookie','')
        return httpx.Response(200,text=state_html(site.account_state))
    site.responses[('GET','paloalto.bibliocommons.com','/v2/checkedout')] = account
    assert len(site.fetch()['loans']) == 1
    assert sum(r.method == 'POST' for r in site.requests) == 1
    assert all(r.url.host in ('paloalto.bibliocommons.com','gateway.bibliocommons.com') for r in site.requests)
    assert not any('unit-site-token' in str(r.url) for r in site.requests)
    assert all(not r.content for r in site.requests if r.method == 'GET')


@pytest.mark.parametrize('target',[
    '/sso/web', '/sso/web?token=', '/sso/web?token=a&token=b',
    '/sso/web?token=a&destination=/user/logout', '/sso/web?token=%0A',
    '/sso/web?token='+'a'*8193,
    'http://paloalto.bibliocommons.com/sso/web?token=a',
    'https://evil.example/sso/web?token=a',
    'https://sjpl.bibliocommons.com/sso/web?token=a',
    '/sso/web?token=a#fragment',
])
def test_sso_bridge_redirect_is_exact_and_bounded(target):
    site=Site()
    site.post_response=httpx.Response(302,headers={'location':target})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 2


@pytest.mark.parametrize('initial_path',['/user/login','/v2/checkedout'])
def test_sso_bridge_is_not_allowed_from_arbitrary_gets(initial_path):
    site=Site()
    site.responses[('GET','paloalto.bibliocommons.com',initial_path)] = lambda request: httpx.Response(302,headers={'location':'/sso/web?token=unit-token'})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert not any(r.url.path == '/sso/web' for r in site.requests)


def test_sso_bridge_does_not_prove_authentication():
    site=Site()
    site.post_response=httpx.Response(302,headers={'location':'/sso/web?token=unit-token'})
    site.responses[('GET','paloalto.bibliocommons.com','/sso/web')] = lambda request: httpx.Response(302,headers={'location':'https://evil.example/never-follow'})
    site.account_state['auth']['currentUserId']=None
    with pytest.raises(ConnectorError):
        site.fetch()
    assert all(r.url.host == 'paloalto.bibliocommons.com' for r in site.requests)


@pytest.mark.parametrize('missing',[False,True])
def test_checkout_null_or_missing_format_uses_resolved_bibliographic_format(missing):
    site=Site()
    row=site.checkouts['entities']['checkouts']['loan-1']
    if missing:
        del row['format']
    else:
        row['format']=None
    site.checkouts['entities']['bibs']['bib-1']['briefInfo']['format']='NONSTANDARD_VIDEO'
    assert site.fetch()['loans'][0]['format']=='NONSTANDARD_VIDEO'


@pytest.mark.parametrize('kind',['checkouts','holds'])
def test_verified_empty_collection_can_omit_bib_map(kind):
    site=Site()
    empty=payload(kind)
    del empty['entities']['bibs']
    setattr(site,kind,empty)
    assert site.fetch()['loans' if kind=='checkouts' else 'holds']==[]


@pytest.mark.parametrize('kind',['checkouts','holds'])
def test_nonempty_collection_cannot_omit_bib_map(kind):
    site=Site()
    del getattr(site,kind)['entities']['bibs']
    with pytest.raises(ConnectorError):
        site.fetch()


@pytest.mark.parametrize('kind',['checkouts','holds'])
def test_empty_collection_cannot_have_malformed_present_bib_map(kind):
    site=Site()
    empty=payload(kind)
    empty['entities']['bibs']=None
    setattr(site,kind,empty)
    with pytest.raises(ConnectorError):
        site.fetch()


@pytest.mark.parametrize('bridge_status',[302,403])
def test_sso_and_transport_secrets_never_reach_logs(caplog,bridge_status):
    import logging
    import threading
    loggers=('httpx','httpcore','httpcore.connection','httpcore.http11',
             'httpcore.http2','httpcore.proxy','httpcore.socks')
    for name in loggers:
        caplog.set_level(logging.DEBUG,logger=name)
    site=Site()
    site.post_response=httpx.Response(302,headers={'location':'/sso/web?token=unit-private-bridge-token'})
    def bridge(request):
        for name in loggers:
            logging.getLogger(name).debug('headers contain %s','unit-private-cookie')
        thread=threading.Thread(target=lambda: logging.getLogger('httpx').info('unrelated-concurrent-event'))
        thread.start()
        thread.join()
        return httpx.Response(bridge_status,headers={'location':'https://library.cityofpaloalto.org/core/sso?token=unit-private-site-token'})
    site.responses[('GET','paloalto.bibliocommons.com','/sso/web')]=bridge
    if bridge_status==302:
        site.fetch()
    else:
        with pytest.raises(ConnectorError):
            site.fetch()
    logging.getLogger('httpx').info('unrelated-after-fetch')
    assert 'unrelated-concurrent-event' in caplog.text
    assert 'unrelated-after-fetch' in caplog.text
    for secret in ('unit-private-bridge-token','unit-private-site-token','unit-private-cookie',
                   'unit-user','unit-pin','unit-session','unit-access'):
        assert secret not in caplog.text
    assert 'HTTP Request:' not in caplog.text


def test_post_then_account_get_cannot_reenter_sso_bridge():
    site=Site()
    site.post_response=httpx.Response(302,headers={'location':'/v2/holds'})
    site.responses[('GET','paloalto.bibliocommons.com','/v2/holds')]=lambda request: httpx.Response(302,headers={'location':'/sso/web?token=unit-token'})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests)==3
    assert not any(r.url.path=='/sso/web' for r in site.requests)


@pytest.mark.parametrize('failure',['missing-state','password-form','wrong-library','wrong-account','logged-out','no-token'])
def test_sso_bridge_requires_fresh_authenticated_owned_account(failure):
    site=Site()
    site.post_response=httpx.Response(302,headers={'location':'/sso/web?token=unit-token'})
    site.responses[('GET','paloalto.bibliocommons.com','/sso/web')]=lambda request: httpx.Response(302,headers={'location':'https://library.cityofpaloalto.org/core/sso?token=unit-site-token'})
    if failure=='missing-state':
        site.account_html='<html>No state</html>'
        site.sdk='No state here either'
    elif failure=='password-form':
        site.account_html=login_form()
    elif failure=='wrong-library':
        site.account_state['app']['libraryDomain']='sjpl'
    elif failure=='wrong-account':
        site.account_state['entities']['accounts']['201']['libId']=8
    elif failure=='logged-out':
        site.account_state['entities']['users']['101']['loggedIn']=False
    else:
        del site.account_state['auth']['authToken']
    with pytest.raises(ConnectorError):
        site.fetch()
    assert all(r.url.host=='paloalto.bibliocommons.com' for r in site.requests)


@pytest.mark.parametrize('value',['',{},[],123])
def test_malformed_explicit_checkout_format_does_not_fall_back(value):
    site=Site()
    site.checkouts['entities']['checkouts']['loan-1']['format']=value
    with pytest.raises(ConnectorError):
        site.fetch()


def test_valid_explicit_checkout_format_takes_precedence():
    site=Site()
    site.checkouts['entities']['bibs']['bib-1']['briefInfo']['format']='DVD'
    assert site.fetch()['loans'][0]['format']=='BOOK'


@pytest.mark.parametrize('kind',['checkouts','holds'])
@pytest.mark.parametrize('failure',['missing-summary','summary-mismatch','missing-pagination','nonzero-count','wrong-page','nonempty-references','missing-collection-entities'])
def test_empty_without_bibs_still_requires_complete_zero_evidence(kind,failure):
    site=Site()
    empty=payload(kind)
    del empty['entities']['bibs']
    summary_key='checkedout' if kind=='checkouts' else 'holds'
    if failure=='missing-summary':
        del empty['borrowing']['summaries']
    elif failure=='summary-mismatch':
        status=next(iter(empty['borrowing']['summaries'][summary_key]['status']))
        empty['borrowing']['summaries'][summary_key]['status'][status]['PHYSICAL']=1
    elif failure=='missing-pagination':
        del empty['borrowing'][kind]['pagination']
    elif failure=='nonzero-count':
        empty['borrowing'][kind]['pagination']['count']=1
    elif failure=='wrong-page':
        empty['borrowing'][kind]['pagination']['page']=2
    elif failure=='nonempty-references':
        empty['borrowing'][kind]['items']=['unit-unresolved-reference']
    else:
        del empty['entities'][kind]
    setattr(site,kind,empty)
    with pytest.raises(ConnectorError):
        site.fetch()


def test_normalizes_complete_physical_snapshot_and_ready_deadline():
    site = Site()
    result = site.fetch()
    assert set(result) == {"loans", "holds"}
    assert result["loans"] == [{"id": "loan-1", "title": "Synthetic title: Unit tests only",
        "author": "Example, A.; Example, B.", "due_date": "2026-12-03",
        "pickup_by": None, "pickup_location": None, "status": "OUT", "format": "BOOK",
        "source_url": HOST + "/v2/checkedout"}]
    assert result["holds"][0]["pickup_by"] == "2026-11-20"
    assert result["holds"][0]["pickup_location"] == "Main Library"
    assert all(r.method in ("GET", "POST") for r in site.requests)
    assert sum(r.method == "POST" for r in site.requests) == 1


@pytest.mark.parametrize("target", ["https://evil.example/user/login", "http://paloalto.bibliocommons.com/user/login",
    HOST + "/user/logout", HOST + "/user/login?destination=https://evil.example",
    HOST + "/user/login?destination=%2Fv2%2Fholds", HOST + LOGIN + "&destination=%2Fv2%2Fcheckedout",
    HOST + LOGIN + "&extra=1", "https://unit-user@paloalto.bibliocommons.com" + LOGIN])
def test_untrusted_form_action_never_receives_credentials(target):
    site = Site()
    site.login_html = login_form(target)
    with pytest.raises(ConnectorError):
        site.fetch()
    assert all(r.method == "GET" for r in site.requests)


@pytest.mark.parametrize("target", ["https://evil.example/v2/checkedout", HOST + "/user/logout",
    "http://paloalto.bibliocommons.com/v2/checkedout", HOST + "/v2/checkedout?next=evil",
    HOST + "/v2/checkedout/renew", "https://paloalto.bibliocommons.com:444/v2/checkedout"])
def test_login_redirect_allowlist(target):
    site = Site()
    site.post_response = httpx.Response(302, headers={"location": target})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 2


def test_307_never_replays_credentials():
    site = Site()
    site.post_response = httpx.Response(307, headers={"location": "/v2/checkedout"})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 2


def test_redirect_loop_is_bounded():
    site = Site()
    site.responses[("GET", "paloalto.bibliocommons.com", "/user/login")] = lambda r: httpx.Response(
        302, headers={"location": LOGIN})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 6


def test_expired_session_is_not_false_empty_and_no_reauthentication():
    site = Site()
    site.responses[("GET", "paloalto.bibliocommons.com", "/v2/checkedout")] = lambda r: httpx.Response(
        302, headers={"location": LOGIN})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert sum(r.method == "POST" for r in site.requests) == 1
    assert not any(r.url.host == "gateway.bibliocommons.com" for r in site.requests)


@pytest.mark.parametrize("change", ["anonymous", "wrong-library", "wrong-account", "ambiguous", "logged-out", "no-token", "auth-error", "no-users"])
def test_rejects_unproven_identity(change):
    site = Site()
    s = site.account_state
    if change == "anonymous":
        s["auth"]["currentUserId"] = None
    elif change == "wrong-library":
        s["app"]["libraryDomain"] = "sjpl"
    elif change == "wrong-account":
        s["entities"]["accounts"]["201"]["libId"] = 8
    elif change == "ambiguous":
        s["entities"]["users"]["101"]["accounts"].append(202)
        s["entities"]["accounts"]["202"] = {"id": 202, "libId": 7}
    elif change == "logged-out":
        s["entities"]["users"]["101"]["loggedIn"] = False
    elif change == "no-token":
        del s["auth"]["authToken"]
    elif change == "auth-error":
        s["auth"]["loginError"] = {"secret": "unit-pin"}
    else:
        del s["entities"]["users"]
    with pytest.raises(ConnectorError):
        site.fetch()


def test_sdk_json_decode_without_executing_javascript():
    site = Site()
    site.account_html = "<html>Account page</html>"
    site.sdk = "window.BiblioCommonsSDK = {\n __initialState__: " + json.dumps(state()) + ", evil: throwSecret()};"
    assert len(site.fetch()["loans"]) == 1


@pytest.mark.parametrize("material", ["DIGITAL", "UNKNOWN", None, "physical"])
def test_unexpected_material_type_fails_instead_of_silently_dropping(material):
    site = Site()
    site.checkouts["entities"]["checkouts"]["loan-1"]["materialType"] = material
    with pytest.raises(ConnectorError):
        site.fetch()


def test_complete_paging_and_repeated_title_copies_survive():
    site = Site()
    site.gateway[("checkouts", 1)] = payload("checkouts", [loan("copy-1")], limit=1, count=2)
    site.gateway[("checkouts", 2)] = payload("checkouts", [loan("copy-2")], page=2, limit=1, count=2)
    site.holds = payload("holds", [hold()], limit=1)
    result = site.fetch(page_size=1)
    assert [r["id"] for r in result["loans"]] == ["copy-1", "copy-2"]
    assert len([r for r in site.requests if r.url.path.endswith("/checkouts")]) == 2


@pytest.mark.parametrize("failure", ["short-page", "duplicate", "changed-count", "wrong-page", "wrong-pages", "unresolved", "wrong-id", "missing-pagination", "missing-summary", "summary-mismatch", "page-failure"])
def test_pagination_and_schema_fail_closed(failure):
    site = Site()
    one = payload("checkouts", [loan("copy-1")], limit=1, count=2)
    two = payload("checkouts", [loan("copy-2")], page=2, limit=1, count=2)
    if failure == "short-page":
        one["borrowing"]["checkouts"]["items"] = []
    elif failure == "duplicate":
        two = payload("checkouts", [loan("copy-1")], page=2, limit=1, count=2)
    elif failure == "changed-count":
        two["borrowing"]["checkouts"]["pagination"]["count"] = 3
    elif failure == "wrong-page":
        two["borrowing"]["checkouts"]["pagination"]["page"] = 1
    elif failure == "wrong-pages":
        one["borrowing"]["checkouts"]["pagination"]["pages"] = 1
    elif failure == "unresolved":
        one["entities"]["checkouts"] = {}
    elif failure == "wrong-id":
        one["entities"]["checkouts"]["copy-1"]["checkoutId"] = "other"
    elif failure == "missing-pagination":
        one["borrowing"]["checkouts"]["pagination"] = {}
    elif failure == "missing-summary":
        del one["borrowing"]["summaries"]
    elif failure == "summary-mismatch":
        one["borrowing"]["summaries"]["checkedout"]["status"]["OUT"]["PHYSICAL"] = 3
    else:
        two = httpx.Response(503, text="unit-secret-provider-body")
    site.gateway[("checkouts", 1)] = one
    site.gateway[("checkouts", 2)] = two
    with pytest.raises(ConnectorError):
        site.fetch(page_size=1)


def test_paused_holds_are_included_with_no_inferred_deadline():
    site = Site()
    site.holds = payload("holds", [hold(status="SUSPENDED", pickupByDate=None)])
    result = site.fetch()["holds"]
    assert result[0]["status"] == "SUSPENDED"
    assert result[0]["pickup_by"] is None


@pytest.mark.parametrize("value", ["2026-02-30", "12/03/2026", "2026-12-03T00:00:00Z", "20261203", "", 0])
def test_invalid_or_ambiguous_dates_are_not_coerced(value):
    site = Site()
    site.checkouts["entities"]["checkouts"]["loan-1"]["dueDate"] = value
    with pytest.raises(ConnectorError):
        site.fetch()


def test_ready_hold_missing_pickup_date_does_not_use_expiry():
    site = Site()
    del site.holds["entities"]["holds"]["hold-1"]["pickupByDate"]
    with pytest.raises(ConnectorError):
        site.fetch()


def test_optional_author_and_branch_are_null():
    site = Site()
    del site.holds["entities"]["bibs"]["bib-1"]["briefInfo"]["authors"]
    del site.holds["entities"]["holds"]["hold-1"]["pickupLocation"]
    row = site.fetch()["holds"][0]
    assert row["author"] is None
    assert row["pickup_location"] is None


@pytest.mark.parametrize("change", ["no-title", "author-object", "no-bib", "inline-items", "no-due-date", "no-format", "old-hold-id", "inactive-hold"])
def test_unknown_schema_is_explicit_error(change):
    site = Site()
    if change == "no-title":
        del site.checkouts["entities"]["bibs"]["bib-1"]["briefInfo"]["title"]
    elif change == "author-object":
        site.checkouts["entities"]["bibs"]["bib-1"]["briefInfo"]["authors"] = [{"name": "Unknown shape"}]
    elif change == "no-bib":
        site.checkouts["entities"]["bibs"] = {}
    elif change == "inline-items":
        site.checkouts["borrowing"]["checkouts"]["items"] = [loan()]
    elif change == "no-due-date":
        del site.checkouts["entities"]["checkouts"]["loan-1"]["dueDate"]
    elif change == "no-format":
        del site.checkouts["entities"]["checkouts"]["loan-1"]["format"]
        del site.checkouts["entities"]["bibs"]["bib-1"]["briefInfo"]["format"]
    elif change == "old-hold-id":
        row = site.holds["entities"]["holds"]["hold-1"]
        row["holdId"] = row.pop("holdsId")
    else:
        site.holds = payload("holds", [hold(status="CANCELLED")])
    with pytest.raises(ConnectorError):
        site.fetch()


def test_authenticated_explicit_empty_pages_can_succeed():
    site = Site()
    site.checkouts = payload("checkouts")
    site.holds = payload("holds", pages=0)
    assert site.fetch() == {"loans": [], "holds": []}


def test_errors_and_network_exceptions_do_not_expose_secrets():
    site = Site()
    site.responses[("POST", "paloalto.bibliocommons.com", "/user/login")] = lambda r: (_ for _ in ()).throw(
        httpx.ConnectError("unit-pin unit-access https://secret.example/?token=unit-csrf", request=r))
    with pytest.raises(ConnectorError) as error:
        site.fetch()
    assert str(error.value) == "network_error"
    assert error.value.__cause__ is None
    assert "unit-" not in str(error.value)


def test_gateway_redirect_never_receives_auth_headers():
    site = Site()
    site.gateway[("checkouts", 1)] = httpx.Response(302, headers={"location": "https://evil.example"})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert not any(r.url.host == "evil.example" for r in site.requests)


def test_fresh_cookie_jar_and_csrf_on_each_fetch():
    site = Site()
    seen = []
    def first_login(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, text=login_form(), headers={"set-cookie": "unit-cookie=one; Path=/; Secure"})
    site.responses[("GET", "paloalto.bibliocommons.com", "/user/login")] = first_login
    client = BiblioCommonsClient(transport=httpx.MockTransport(site.handle))
    for _ in range(2):
        client.fetch("paloalto", "unit-user", "unit-pin")
    assert seen == [None, None]


def test_challenge_never_submits_credentials():
    site = Site()
    site.login_html += '<div class="g-recaptcha" data-sitekey="unit-challenge"></div>'
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 1


def test_response_size_is_bounded():
    site = Site()
    site.login_html = "x" * 4097
    with pytest.raises(ConnectorError):
        site.fetch(max_response_bytes=4096)


def test_invalid_library_rejected_before_network():
    site = Site()
    client = BiblioCommonsClient(transport=httpx.MockTransport(site.handle))
    with pytest.raises(ConnectorError):
        client.fetch("paloalto.bibliocommons.com", "unit-user", "unit-pin")
    assert site.requests == []


@pytest.mark.parametrize("library", ["paloalto", "sjpl", "sunnyvale", "seattle", "other", "north-west2", "a", "a" * 63])
def test_all_library_routes_use_the_explicit_domain(library):
    site = Site(library)
    snapshot = site.fetch()
    assert snapshot["holds"][0]["source_url"] == site.base + "/v2/holds"
    gateway = [r for r in site.requests if r.url.host == "gateway.bibliocommons.com"]
    assert {r.url.path for r in gateway} == {
        f"/v2/libraries/{library}/checkouts", f"/v2/libraries/{library}/holds"}


@pytest.mark.parametrize("change", ["missing", "mismatch", "duplicate", "wrong-local", "wrong-method"])
def test_bad_csrf_or_native_form_contract_never_submits(change):
    site = Site()
    if change == "missing":
        site.login_html = site.login_html.replace('name="authenticity_token"', 'name="not-csrf"')
    elif change == "mismatch":
        site.login_html = site.login_html.replace('name="csrf-token" content="unit-csrf"',
                                                  'name="csrf-token" content="wrong"')
    elif change == "duplicate":
        site.login_html = site.login_html.replace("</form>", '<input name="authenticity_token" value="duplicate"></form>')
    elif change == "wrong-local":
        site.login_html = site.login_html.replace('value="false"', 'value="true"')
    else:
        site.login_html = site.login_html.replace('method="post"', 'method="get"')
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 1


@pytest.mark.parametrize("status", [401, 403, 422, 429, 500])
def test_gateway_http_failures_never_return_partial_loans(status):
    site = Site()
    site.gateway[("holds", 1)] = httpx.Response(status, text="unit-pin provider-secret")
    with pytest.raises(ConnectorError) as error:
        site.fetch()
    assert "unit-pin" not in str(error.value)
    assert "provider-secret" not in str(error.value)


def test_login_200_form_is_failure_not_a_success_or_retry():
    site = Site()
    site.post_response = httpx.Response(200, text=login_form())
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 2


def test_login_redirect_back_to_login_is_rejected():
    site = Site()
    site.post_response = httpx.Response(302, headers={"location": LOGIN})
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 2


@pytest.mark.parametrize("body", [{"error": {"message": "unit-pin"}}, {"errors": ["unit-pin"]}, {}, []])
def test_gateway_200_error_or_unknown_schema_is_not_false_empty(body):
    site = Site()
    site.gateway[("checkouts", 1)] = httpx.Response(200, json=body)
    with pytest.raises(ConnectorError):
        site.fetch()


def test_json_duplicate_keys_are_rejected():
    site = Site()
    site.gateway[("checkouts", 1)] = httpx.Response(200, text='{"borrowing": {}, "borrowing": {}}')
    with pytest.raises(ConnectorError):
        site.fetch()


def test_physical_hold_check_is_not_limited_to_loans():
    site = Site()
    site.holds["entities"]["holds"]["hold-1"]["materialType"] = "DIGITAL"
    with pytest.raises(ConnectorError):
        site.fetch()


def test_pagination_limit_is_checked_before_fetching_unbounded_pages():
    site = Site()
    site.checkouts = payload("checkouts", [loan()], count=100, limit=1)
    with pytest.raises(ConnectorError):
        site.fetch(page_size=1, max_pages=2)
    assert len([r for r in site.requests if r.url.path.endswith("/checkouts")]) == 1


@pytest.mark.parametrize("target", ["https://[", "https://paloalto.bibliocommons.com:invalid" + LOGIN])
def test_malformed_urls_raise_safe_connector_error(target):
    site = Site()
    site.login_html = login_form(target)
    with pytest.raises(ConnectorError):
        site.fetch()
    assert len(site.requests) == 1


def test_post_redirect_read_pages_never_receive_the_pin_again():
    site = Site()
    site.fetch()
    for request in site.requests:
        if request.method == "GET":
            assert request.content == b""
            assert "unit-pin" not in str(request.url)
            assert "x-access-token" not in request.headers or request.url.host == "gateway.bibliocommons.com"


@pytest.mark.parametrize("route", ["https://evil.example/v2/libraries/paloalto/holds?accountId=201",
    "https://gateway.bibliocommons.com/v2/libraries/paloalto/holds/cancel?accountId=201",
    "https://gateway.bibliocommons.com/v2/libraries/sjpl/holds?accountId=201&materialType=DIGITAL&page=1&size=25",
    "https://gateway.bibliocommons.com/v2/libraries/paloalto/holds?accountId=201&materialType=PHYSICAL&page=1&size=25&status=READY_FOR_PICKUP"])
def test_gateway_enforces_read_only_physical_allowlist_at_network_boundary(route):
    with pytest.raises(ConnectorError):
        BiblioCommonsClient._gateway_url(route)


def test_nullable_due_date_is_preserved_not_invented():
    site = Site()
    site.checkouts["entities"]["checkouts"]["loan-1"]["dueDate"] = None
    assert site.fetch()["loans"][0]["due_date"] is None


# Official app.main_fa15a6122f23d68a2374.js module 3564 declares exactly
# OUT, COMING_DUE, OVERDUE. These remain synthetic, not patron fixtures.
@pytest.mark.parametrize("status", ["OUT", "COMING_DUE", "OVERDUE"])
def test_observed_checkout_statuses_are_supported(status):
    site = Site()
    row = loan()
    row["status"] = status
    site.checkouts = payload("checkouts", [row])
    assert site.fetch()["loans"][0]["status"] == status


@pytest.mark.parametrize("kind", ["checkouts", "holds"])
@pytest.mark.parametrize("where", ["summary", "zero-summary", "row", "both"])
@pytest.mark.parametrize("status", ["UNKNOWN", "DUE_SOON", "out", "CANCELLED"])
def test_unknown_status_fails_closed_in_summary_and_rows(kind, where, status):
    site = Site()
    body = getattr(site, kind)
    summary_key = "checkedout" if kind == "checkouts" else kind
    if where in ("summary", "both"):
        body["borrowing"]["summaries"][summary_key]["status"] = {status: {"PHYSICAL": 1}}
    elif where == "zero-summary":
        body["borrowing"]["summaries"][summary_key]["status"][status] = {"PHYSICAL": 0}
    if where in ("row", "both"):
        next(iter(body["entities"][kind].values()))["status"] = status
    with pytest.raises(ConnectorError, match="^unsupported_status$"):
        site.fetch()


@pytest.mark.parametrize("field", ["username", "pin"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
def test_unencodable_credentials_fail_before_any_io(field, surrogate):
    site = Site()
    credentials = {"username": "unit-user", "pin": "unit-pin"}
    credentials[field] += surrogate
    client = BiblioCommonsClient(transport=httpx.MockTransport(site.handle))
    with pytest.raises(ConnectorError, match="^unsupported_schema$") as error:
        client.fetch("paloalto", **credentials)
    assert error.value.__context__ is None
    assert error.value.__cause__ is None
    assert site.requests == []


def test_unencodable_provider_text_is_not_exported():
    site = Site()
    site.checkouts["entities"]["bibs"]["bib-1"]["briefInfo"]["title"] = "title\ud800"
    # A real provider can send a JSON-escaped surrogate on an otherwise valid
    # UTF-8 wire. Avoid failing inside MockTransport's JSON encoder instead.
    site.gateway[("checkouts", 1)] = httpx.Response(
        200, content=json.dumps(site.checkouts, ensure_ascii=True).encode("utf-8"),
        headers={"content-type": "application/json"})
    with pytest.raises(ConnectorError, match="^unsupported_schema$"):
        site.fetch()


@pytest.mark.parametrize("failure", [
    UnicodeEncodeError("utf-8", "unit-pin\ud800", 8, 9, "secret"),
    UnicodeDecodeError("utf-8", b"unit-pin\xff", 8, 9, "secret"),
])
def test_encoding_exceptions_are_secret_free_without_retained_context(failure):
    site = Site()
    def fail(request):
        raise failure
    site.responses[("POST", "paloalto.bibliocommons.com", "/user/login")] = fail
    with pytest.raises(ConnectorError, match="^unsupported_encoding$") as error:
        site.fetch()
    assert error.value.__context__ is None
    assert error.value.__cause__ is None
    assert len(site.requests) == 2


def test_valid_unicode_credentials_are_not_ascii_restricted():
    site = Site()
    def post(request):
        fields = parse_qs(request.content.decode())
        assert fields["name"] == ["unit-usér😀"]
        assert fields["user_pin"] == ["unit-pín😀"]
        return httpx.Response(302, headers={"location": "/v2/checkedout"})
    site.responses[("POST", "paloalto.bibliocommons.com", "/user/login")] = post
    client = BiblioCommonsClient(transport=httpx.MockTransport(site.handle))
    assert len(client.fetch("paloalto", "unit-usér😀", "unit-pín😀")["loans"]) == 1


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Trickle(httpx.SyncByteStream):
    def __init__(self, clock, chunks, step=0.4):
        self.clock = clock
        self.chunks = chunks
        self.step = step
        self.reads = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.clock.now += self.step
            self.reads += 1
            yield chunk

    def close(self):
        self.closed = True


@pytest.mark.parametrize("encoding", [None, "gzip", "empty-chunks"])
def test_deadline_stops_trickle_and_closes_stream_even_before_decoded_output(encoding):
    site, clock = Site(), Clock()
    if encoding == "gzip":
        wire = gzip.compress(login_form().encode())
        chunks = [bytes([byte]) for byte in wire]
    elif encoding == "empty-chunks":
        chunks = [b""] * 100
    else:
        chunks = [b"x"] * 100
    stream = Trickle(clock, chunks)
    site.responses[("GET", "paloalto.bibliocommons.com", "/user/login")] = lambda r: httpx.Response(
        200, stream=stream, headers={"content-encoding": encoding} if encoding == "gzip" else {})
    with pytest.raises(ConnectorError, match="^fetch_deadline_exceeded$"):
        site.fetch(fetch_timeout=1, timeout=20, clock=clock)
    assert stream.reads == 3
    assert stream.closed
    assert len(site.requests) == 1
    assert site.requests[0].extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 1)


def test_fetch_deadline_spans_requests_redirects_and_clamps_each_operation():
    site, clock = Site(), Clock()
    def handle(request):
        clock.now += 0.25
        return site.handle(request)
    client = BiblioCommonsClient(transport=httpx.MockTransport(handle), timeout=20,
                                fetch_timeout=1, clock=clock)
    with pytest.raises(ConnectorError, match="^fetch_deadline_exceeded$"):
        client.fetch("paloalto", "unit-user", "unit-pin")
    assert len(site.requests) == 4
    assert sum(r.method == "POST" for r in site.requests) == 1
    assert [r.extensions["timeout"]["read"] for r in site.requests] == [1, 0.75, 0.5, 0.25]
    assert not any(r.url.host == "gateway.bibliocommons.com" for r in site.requests)


def test_deadline_spans_all_collection_pages_and_never_returns_partial_loans():
    site, clock = Site(), Clock()
    site.gateway[("holds", 1)] = payload("holds", [hold("hold-1")], limit=1, count=2)
    site.gateway[("holds", 2)] = payload("holds", [hold("hold-2")], limit=1, count=2, page=2)
    site.checkouts = payload("checkouts", [loan()], limit=1)
    def handle(request):
        if request.url.host == "gateway.bibliocommons.com":
            clock.now += 0.4
        return site.handle(request)
    client = BiblioCommonsClient(transport=httpx.MockTransport(handle), fetch_timeout=1,
                                clock=clock, page_size=1)
    with pytest.raises(ConnectorError, match="^fetch_deadline_exceeded$"):
        client.fetch("paloalto", "unit-user", "unit-pin")
    pages = [r for r in site.requests if r.url.host == "gateway.bibliocommons.com"]
    assert [(r.url.path.rsplit("/", 1)[-1], r.url.params["page"]) for r in pages] == [
        ("checkouts", "1"), ("holds", "1"), ("holds", "2")]


def test_deadline_checked_after_last_page_normalization(monkeypatch):
    import hub.bibliocommons as connector
    site, clock = Site(), Clock()
    original = connector._row
    def row(*args):
        result = original(*args)
        if result["id"] == "hold-1":
            clock.now = 1
        return result
    monkeypatch.setattr(connector, "_row", row)
    with pytest.raises(ConnectorError, match="^fetch_deadline_exceeded$"):
        site.fetch(fetch_timeout=1, clock=clock)


@pytest.mark.parametrize("expired", [True, False])
def test_network_timeout_after_elapsed_deadline_uses_fixed_deadline_error(expired):
    site, clock = Site(), Clock()
    def fail(request):
        clock.now = 1 if expired else 0.5
        raise httpx.ReadTimeout("unit-pin provider secret", request=request)
    site.responses[("GET", "paloalto.bibliocommons.com", "/user/login")] = fail
    code = "fetch_deadline_exceeded" if expired else "network_error"
    with pytest.raises(ConnectorError, match=f"^{code}$"):
        site.fetch(fetch_timeout=1, clock=clock)
    assert len(site.requests) == 1


@pytest.mark.parametrize("max_requests", [1, 2, 5])
def test_total_request_budget_includes_login_redirects_and_gateway(max_requests):
    site = Site()
    with pytest.raises(ConnectorError, match="^request_limit$"):
        site.fetch(max_requests=max_requests)
    assert len(site.requests) == max_requests
    assert sum(r.method == "POST" for r in site.requests) <= 1


def test_deadline_and_request_budget_are_fresh_on_each_fetch():
    site, clock = Site(), Clock()
    def handle(request):
        clock.now += 0.125
        return site.handle(request)
    client = BiblioCommonsClient(transport=httpx.MockTransport(handle), fetch_timeout=1,
                                clock=clock, max_requests=6)
    for _ in range(2):
        assert len(client.fetch("paloalto", "unit-user", "unit-pin")["loans"]) == 1
    assert len(site.requests) == 12


@pytest.mark.parametrize("value", [0, -1, True, None, "1", float("nan"), float("inf")])
def test_invalid_deadline_configuration_fails_before_network(value):
    with pytest.raises(ConnectorError, match="^invalid_configuration$"):
        BiblioCommonsClient(fetch_timeout=value)


@pytest.mark.parametrize("value", [0, -1, True, None, 1.5, 425])
def test_invalid_request_budget_configuration(value):
    with pytest.raises(ConnectorError):
        BiblioCommonsClient(max_requests=value)


# Catalog IDs are explicit low-level selections, not arbitrary credential URLs.
# All identity numbers below remain synthetic, including for the fourth catalog.
_RESERVED_CATALOG_IDS = (
    "gateway", "api", "www", "secure", "auth", "sso", "assets", "cdn",
    "help", "support", "login",
)
_MALFORMED_CATALOG_IDS = (
    "", "Seattle", "SEATTLE", " seattle", "seattle ", "seattle\n", "seat\tle",
    "sea\rt tle", "séattle", "ｓｅａｔｔｌｅ", "sea\x00ttle", "sea\ud800ttle",
    "-seattle", "seattle-", "1seattle", "sea_ttle", "a" * 64,
    "seattle.bibliocommons.com", "https://seattle.bibliocommons.com",
    "seattle/holds", "seattle?token=unit-private", "seattle#fragment",
    "seattle@evil.example", "seattle:443", "seattle%2fholds", "seattle%252fholds",
    "seattle\\holds", ".", "..",
)


@pytest.mark.parametrize("library", _RESERVED_CATALOG_IDS + _MALFORMED_CATALOG_IDS + (
    None, 123, True, [], {}, b"seattle",
))
def test_invalid_selected_catalog_is_secret_free_and_rejected_before_network(library):
    site = Site()
    client = BiblioCommonsClient(transport=httpx.MockTransport(site.handle))
    with pytest.raises(ConnectorError, match="^unsupported_library$") as error:
        client.fetch(library, "unit-user", "unit-pin")
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert site.requests == []


@pytest.mark.parametrize("sso", [False, True])
def test_fourth_catalog_complete_snapshot_including_sso_and_all_physical_pages(sso):
    site = Site("seattle")
    first = loan("copy-1")
    first["format"] = None
    site.gateway[("checkouts", 1)] = payload("checkouts", [first], limit=1, count=2)
    site.gateway[("checkouts", 2)] = payload("checkouts", [loan("copy-2")], limit=1, count=2, page=2)
    site.gateway[("holds", 1)] = payload("holds", [hold("hold-1")], limit=1, count=2)
    site.gateway[("holds", 2)] = payload("holds", [hold("hold-2")], limit=1, count=2, page=2)
    protected_reads = []
    if sso:
        site.post_response = httpx.Response(302, headers={"location": "/sso/web?token=unit-bridge-token"})
        def bridge(request):
            assert request.method == "GET" and not request.content
            assert dict(request.url.params) == {"token": "unit-bridge-token"}
            return httpx.Response(302, headers={
                "set-cookie": "catalog_auth=unit-cookie; Path=/; Secure; HttpOnly",
                "location": "https://website.example/sso?token=unit-website-token",
            })
        def account(request):
            assert "catalog_auth=unit-cookie" in request.headers.get("cookie", "")
            protected_reads.append(request)
            return httpx.Response(200, text=state_html(site.account_state))
        site.responses[("GET", "seattle.bibliocommons.com", "/sso/web")] = bridge
        site.responses[("GET", "seattle.bibliocommons.com", "/v2/checkedout")] = account
    snapshot = site.fetch(page_size=1)
    expected_loan = {
        "title": "Synthetic title: Unit tests only", "author": "Example, A.; Example, B.",
        "due_date": "2026-12-03", "pickup_by": None, "pickup_location": None,
        "status": "OUT", "format": "BOOK", "source_url": site.base + "/v2/checkedout",
    }
    expected_hold = dict(expected_loan, due_date=None, pickup_by="2026-11-20",
                         pickup_location="Main Library", status="READY_FOR_PICKUP",
                         source_url=site.base + "/v2/holds")
    assert snapshot == {
        "loans": [dict(expected_loan, id="copy-1"), dict(expected_loan, id="copy-2")],
        "holds": [dict(expected_hold, id="hold-1"), dict(expected_hold, id="hold-2")],
    }
    assert site.account_state["app"] == {"libraryDomain": "seattle", "baseURL": site.base}
    assert sum(r.method == "POST" for r in site.requests) == 1
    assert all(r.url.host in {"seattle.bibliocommons.com", "gateway.bibliocommons.com"}
               for r in site.requests)
    assert not any("unit-website-token" in str(r.url) for r in site.requests)
    assert all(not r.content for r in site.requests if r.method == "GET")
    gateway = [r for r in site.requests if r.url.host == "gateway.bibliocommons.com"]
    assert [(r.url.path, r.url.params["page"]) for r in gateway] == [
        ("/v2/libraries/seattle/checkouts", "1"), ("/v2/libraries/seattle/checkouts", "2"),
        ("/v2/libraries/seattle/holds", "1"), ("/v2/libraries/seattle/holds", "2"),
    ]
    if sso:
        assert len(protected_reads) == 1
        assert sum(r.url.path == "/sso/web" for r in site.requests) == 1


@pytest.mark.parametrize("stage", ["form", "post-read", "post-sso", "protected-read"])
@pytest.mark.parametrize("origin", [
    "https://paloalto.bibliocommons.com", "https://sjpl.bibliocommons.com",
    "https://seattle.bibliocommons.com.evil.example", "https://evilseattle.bibliocommons.com",
    "https://seattle-other.bibliocommons.com", "https://evil.example",
])
def test_fourth_catalog_rejects_cross_catalog_forms_and_redirects(stage, origin):
    site = Site("seattle")
    if stage == "form":
        site.login_html = login_form(origin + LOGIN)
    elif stage == "protected-read":
        site.responses[("GET", "seattle.bibliocommons.com", "/v2/checkedout")] = lambda r: httpx.Response(
            302, headers={"location": origin + "/v2/checkedout"})
    else:
        route = "/sso/web?token=unit-bridge-token" if stage == "post-sso" else "/v2/checkedout"
        site.post_response = httpx.Response(302, headers={"location": origin + route})
    with pytest.raises(ConnectorError, match="^unsafe_redirect$"):
        site.fetch()
    assert all(r.url.host == "seattle.bibliocommons.com" for r in site.requests)
    assert sum(r.method == "POST" for r in site.requests) == (stage != "form")
    assert not any(r.url.path == "/sso/web" for r in site.requests)


@pytest.mark.parametrize("field,value", [
    ("libraryDomain", "paloalto"), ("libraryDomain", "seattle-other"),
    ("baseURL", HOST), ("baseURL", "https://seattle.bibliocommons.com.evil.example"),
])
def test_fourth_catalog_requires_exact_app_identity_before_gateway(field, value):
    site = Site("seattle")
    site.account_state["app"][field] = value
    with pytest.raises(ConnectorError, match="^account_identity_unverified$"):
        site.fetch()
    assert all(r.url.host == "seattle.bibliocommons.com" for r in site.requests)


@pytest.mark.parametrize("library", ["paloalto", "sjpl", "sunnyvale", "seattle", "other", "north-west2", "a", "a" * 63])
@pytest.mark.parametrize("route", ["checkouts", "holds", "borrowing/summaries"])
def test_gateway_accepts_exact_validated_catalog_read_routes(library, route):
    query = "accountId=201"
    if route != "borrowing/summaries":
        query += "&materialType=PHYSICAL&page=1&size=25&sort=status"
    BiblioCommonsClient._gateway_url(
        f"https://gateway.bibliocommons.com/v2/libraries/{library}/{route}?{query}")


@pytest.mark.parametrize("library", _RESERVED_CATALOG_IDS + _MALFORMED_CATALOG_IDS + (
    "seattle%2Fholds", "seattle%5Cholds", "seattle%3Ftoken=unit-private", "sea%74tle",
))
def test_gateway_rejects_reserved_malformed_and_encoded_catalog_ids(library):
    with pytest.raises(ConnectorError, match="^unsafe_gateway_route$") as error:
        BiblioCommonsClient._gateway_url(
            f"https://gateway.bibliocommons.com/v2/libraries/{library}/holds"
            "?accountId=201&materialType=PHYSICAL&page=1&size=25")
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ or error.value.__context__ is None


@pytest.mark.parametrize("origin", [
    "http://gateway.bibliocommons.com", "https://evil.example",
    "https://gateway.bibliocommons.com.evil.example", "https://evilgateway.bibliocommons.com",
    "https://gateway-other.bibliocommons.com", "https://unit-user@gateway.bibliocommons.com",
    "https://unit-user:unit-pin@gateway.bibliocommons.com", "https://gateway.bibliocommons.com:444",
    "https://gateway.bibliocommons.com:invalid", "https://[",
])
def test_gateway_rejects_foreign_prefix_suffix_and_malformed_origins(origin):
    with pytest.raises(ConnectorError, match="^unsafe_gateway_route$"):
        BiblioCommonsClient._gateway_url(
            origin + "/v2/libraries/seattle/holds?accountId=201&materialType=PHYSICAL&page=1&size=25")


@pytest.mark.parametrize("path", [
    "/v2/libraries/seattle/holds/cancel", "/v2/libraries/seattle/checkouts/renew",
    "/v2/libraries/seattle/holds/", "/v2/libraries/seattle/borrowing",
    "/v2/libraries/seattle/borrowing/summaries/extra", "/v2/libraries/seattle//holds",
    "/prefix/v2/libraries/seattle/holds", "/v2/libraries/seattle/holdssuffix",
    "/v2/libraries/seattle/%68olds", "/v2/libraries/seattle/borrowing%2Fsummaries",
    "/v2/libraries/seattle/../holds", "/v2/libraries/seattle/holds%3FaccountId=201",
])
def test_gateway_rejects_unlisted_mutating_and_encoded_routes(path):
    with pytest.raises(ConnectorError, match="^unsafe_gateway_route$"):
        BiblioCommonsClient._gateway_url(
            "https://gateway.bibliocommons.com" + path
            + "?accountId=201&materialType=PHYSICAL&page=1&size=25")


@pytest.mark.parametrize("query", [
    "", "accountId=0", "accountId=-1", "accountId=201&accountId=202",
    "accountId=201&materialType=DIGITAL&page=1&size=25",
    "accountId=201&materialType=PHYSICAL&page=0&size=25",
    "accountId=201&materialType=PHYSICAL&page=1&size=0",
    "accountId=201&materialType=PHYSICAL&page=1&size=25&sort=title",
    "accountId=201&materialType=PHYSICAL&page=1&size=25&status=OUT",
    "accountId=201&materialType=PHYSICAL&page=1&size=25#fragment",
])
def test_fourth_catalog_gateway_still_requires_exact_physical_account_query(query):
    with pytest.raises(ConnectorError, match="^unsafe_gateway_route$"):
        BiblioCommonsClient._gateway_url(
            "https://gateway.bibliocommons.com/v2/libraries/seattle/holds?" + query)


@pytest.mark.parametrize("query", [
    "", "accountId=0", "accountId=201&accountId=202", "accountId=201&extra=1",
    "accountId=201&materialType=PHYSICAL&page=1&size=25",
])
def test_fourth_catalog_gateway_summary_allows_only_account_id(query):
    with pytest.raises(ConnectorError, match="^unsafe_gateway_route$"):
        BiblioCommonsClient._gateway_url(
            "https://gateway.bibliocommons.com/v2/libraries/seattle/borrowing/summaries?" + query)


@pytest.mark.parametrize("target", [
    "https://evil.example/never", "/v2/libraries/seattle/holds?accountId=201",
    "https://gateway.bibliocommons.com/v2/libraries/paloalto/holds?accountId=201",
])
def test_fourth_catalog_gateway_never_follows_even_same_gateway_redirects(target):
    site = Site("seattle")
    site.gateway[("checkouts", 1)] = httpx.Response(302, headers={"location": target})
    with pytest.raises(ConnectorError, match="^unsafe_redirect$"):
        site.fetch()
    gateway = [r for r in site.requests if r.url.host == "gateway.bibliocommons.com"]
    assert len(gateway) == 1
    assert gateway[0].url.path == "/v2/libraries/seattle/checkouts"
    assert all(r.url.host in {"seattle.bibliocommons.com", "gateway.bibliocommons.com"}
               for r in site.requests)
