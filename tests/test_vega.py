"""SYNTHETIC CAS/OIDC/collection fixtures, NOT live account verification.

Public dictionary values come from saved anonymous evidence. Populated patron,
JWT, callback and collection wire shapes below are deliberately synthetic.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date
import hashlib
import json
import logging
from pathlib import Path
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import httpx
import pytest

from hub import vega


def b64(value):
    return base64.urlsafe_b64encode(value).decode().rstrip('=')


def dictionaries():
    source = json.loads((Path(__file__).parents[1] / 'research/mountainview/source-evidence.json').read_text())
    return deepcopy(source['public_dictionaries'])


def loan(identifier='synthetic-loan-1'):
    return {'id':identifier, 'vendor':'gates', 'checkOutDate':'2026-11-01', 'dueDate':'2026-11-14',
            'resource':{'id':'synthetic-bib-1', 'instanceId':'synthetic-instance-1',
                        'type':'synthetic-instance', 'title':'Synthetic physical book', 'materialType':'f'}}


def hold(status='i'):
    return {'id':'synthetic-hold-1', 'vendor':'gates', 'status':status, 'frozen':False,
            'location':'m', 'expirationDate':'2026-11-16', 'neededBy':'2026-12-31',
            'resource':{'id':'synthetic-bib-1','type':'synthetic-instance','title':'Synthetic ready book','materialType':'f'}}


def normalize(loans=None, holds=None, **kwargs):
    d = dictionaries()
    return vega.normalize_snapshot([loan()] if loans is None else loans, [hold()] if holds is None else holds,
                                   d['material-types'], d['locations'], **kwargs)


def test_synthetic_normalization_transaction_ids_and_pickup_mapping():
    result = normalize([loan('transaction-1'), loan('transaction-2')])
    assert result.complete and len(result.items) == 3
    assert [x.item_id for x in result.items[:2]] == ['transaction-1','transaction-2']
    assert result.items[0].due_date == date(2026,11,14)
    assert result.items[2].pickup_deadline == date(2026,11,16)  # NOT neededBy
    assert result.items[2].pickup_location == 'Library'
    assert all(x.source_url == vega.CATALOG for x in result.items)
    assert all(x.author is None for x in result.items)


@pytest.mark.parametrize(('status','expected'), [('i','Ready For Pickup'),('b','Ready For Pickup'),
    ('j','Ready For Pickup'),('s','Sent By Mail'),('t','In Transit'),('0','Waiting'),('','Pending')])
def test_synthetic_hold_statuses(status, expected):
    row = hold(status)
    result = normalize([], [row]).items[0]
    assert result.status == expected
    assert result.pickup_deadline == (date(2026,11,16) if status in 'ibj' and status else None)
    row['frozen'] = True
    if status in ('i','b','j'):
        with pytest.raises(vega.ConnectorError):
            normalize([], [row])
    else:
        assert 'Frozen' in normalize([], [row]).items[0].status


@pytest.mark.parametrize('damage', ['mixed-digital','null-resource','title',
    'missing-id','due-null','due-ambiguous','checkOutDate','partial','duplicate','unknown-status',
    'frozen-null','pickup-null','location','neededBy-ambiguous','resource-type','resource-id'])
def test_synthetic_unknown_or_partial_collections_fail_closed(damage):
    loans, holds = [loan()], [hold()]
    if damage == 'mixed-digital': loans[0]['vendor'] = 'overdrive'
    elif damage == 'null-resource': loans[0]['resource'] = None
    elif damage == 'title': del loans[0]['resource']['title']
    elif damage == 'missing-id': del loans[0]['id']
    elif damage == 'due-null': loans[0]['dueDate'] = None
    elif damage == 'due-ambiguous': loans[0]['dueDate'] = '11/14/2026'
    elif damage == 'checkOutDate': del loans[0]['checkOutDate']
    elif damage == 'partial': loans[0]['partial'] = True
    elif damage == 'duplicate': loans.append(deepcopy(loans[0]))
    elif damage == 'unknown-status': holds[0]['status'] = 'new'
    elif damage == 'frozen-null': holds[0]['frozen'] = None
    elif damage == 'pickup-null': holds[0]['expirationDate'] = None
    elif damage == 'location': holds[0]['location'] = 'unknown'
    elif damage == 'neededBy-ambiguous': holds[0]['neededBy'] = '11/30/2026'
    elif damage == 'resource-type': del loans[0]['resource']['type']
    elif damage == 'resource-id': del loans[0]['resource']['id']
    with pytest.raises(vega.ConnectorError):
        normalize(loans, holds)


def test_source_backed_digital_scope_and_dictionary_drift():
    digital = loan('synthetic-digital')
    digital['vendor'] = 'overdrive'
    digital['resource']['materialType'] = '1'
    assert normalize([digital], []).items == ()
    d = dictionaries()
    next(x for x in d['material-types'] if x['code']=='f')['formatGroup'] = 'eBook'
    with pytest.raises(vega.ConnectorError):
        vega.normalize_snapshot([loan()], [], d['material-types'], d['locations'])


@pytest.mark.parametrize(('value','expected'), [('2026-11-14',date(2026,11,14)),
    ('2026-11-14T01:00:00Z',date(2026,11,13)),
    ('2026-07-14T01:00:00+00:00',date(2026,7,13)),
    ('2026-11-14T00:00:00-08:00',date(2026,11,14))])
def test_explicit_dates_only(value, expected):
    assert vega.calendar_date(value) == expected


@pytest.mark.parametrize('value', ['20261114','2026-11-14T00:00:00','2026-11-14Z',
    '2026-02-30','2026-11-14 10:00:00Z', 1790000000, None, '2026-11-14T00:00:00+99:00'])
def test_ambiguous_date_rejected(value):
    with pytest.raises(vega.ConnectorError):
        vega.calendar_date(value)


@pytest.mark.parametrize('damage', ['empty-submit', 'missing-submit-value'])
def test_observed_anonymous_form_allows_empty_submit_control_only(damage):
    # Actual anonymous CAS form has a blank Log In submit control. Fresh lt and
    # _eventId must still be present/nonempty; no security token is relaxed.
    flow = SyntheticFlow(damage)
    result = vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(flow))
    assert result.complete
    assert len([r for r in flow.requests if r.method=='POST' and r.url.host=='classiccatalog.mountainview.gov']) == 1


class SyntheticFlow:
    """Mocked, assumed successful CAS continuation, never an observed live login."""
    def __init__(self, damage=None):
        self.damage = damage
        self.requests = []
        self.state = self.nonce = self.challenge = None
        self.key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        self.service = vega.ISSUER + '/broker/cas/endpoint?state=synthetic-cas-binding'
        self.cas = vega.CLASSIC + '/iii/cas/login?' + urlencode({'service':self.service})
        self.action = vega.CLASSIC + '/iii/cas/login;jsessionid=synthetic-session?' + urlencode({'service':self.service})

    def jwt(self):
        now = int(time.time())
        claims = {'iss':vega.ISSUER,'aud':'convergence','azp':'convergence',
                  'sub':'synthetic-keycloak-sub-NOT-SIERRA-ID', 'iat':now, 'exp':now+300,'nonce':self.nonce}
        if self.damage in ('nonce','issuer','audience','expired','future'):
            claims[{'nonce':'nonce','issuer':'iss','audience':'aud','expired':'exp','future':'iat'}[self.damage]] = {
                'nonce':'other','issuer':'https://evil.invalid','audience':'other','expired':now-1,'future':now+3600}[self.damage]
        header = {'alg':'RS256','kid':'synthetic-key'}
        if self.damage == 'jku': header['jku'] = 'https://evil.invalid/jwks'
        if self.damage == 'alg': header['alg'] = 'none'
        parts = b64(json.dumps(header).encode()) + '.' + b64(json.dumps(claims).encode())
        signature = self.key.sign(parts.encode(),padding.PKCS1v15(),hashes.SHA256())
        if self.damage == 'signature': signature = b'x' * len(signature)
        return parts + '.' + b64(signature)

    def __call__(self, request):
        self.requests.append(request)
        # These would be unsafe upstream logs without the context-local filter.
        logging.getLogger('httpx').info('synthetic-private-url %s', request.url)
        logging.getLogger('httpcore.http11').debug('synthetic-private-body %s', request.content)
        if len(self.requests) == 1:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(logging.getLogger('httpx').info, 'unrelated-concurrent-visible').result()
        url = str(request.url)
        path = request.url.path
        if path.endswith('/.well-known/openid-configuration'):
            return httpx.Response(200,json={'issuer':vega.ISSUER,'authorization_endpoint':vega.AUTHORIZATION,
                'token_endpoint':vega.TOKEN,'jwks_uri':('https://evil.invalid/jwks' if self.damage=='discovery' else vega.JWKS),
                'code_challenge_methods_supported':['plain','S256'], 'id_token_signing_alg_values_supported':['RS256']})
        if path.endswith('/openid-connect/auth'):
            query = parse_qs(request.url.query.decode())
            assert query['client_id'] == ['convergence'] and query['response_mode'] == ['fragment']
            assert query['redirect_uri'] == [vega.CATALOG+'/'] and query['code_challenge_method'] == ['S256']
            self.state,self.nonce,self.challenge = query['state'][0],query['nonce'][0],query['code_challenge'][0]
            broker = vega.ISSUER+'/broker/cas/login?session_code=synthetic-session-code&client_id=convergence&tab_id=synthetic-tab'
            if self.damage == 'broker': broker = 'https://evil.invalid/steal'
            return httpx.Response(303,headers={'Location':broker,'Set-Cookie':'synthetic_auth=owned; Path=/; Secure'})
        if path.endswith('/broker/cas/login'):
            assert request.headers.get('cookie') == 'synthetic_auth=owned'
            return httpx.Response(303,headers={'Location':self.cas})
        if request.method == 'GET' and path == '/iii/cas/login':
            action = self.action if self.damage != 'form-action' else self.action.replace('synthetic-cas-binding','other-binding')
            html = ('<form method="POST" action="'+action.replace('&','&amp;')+'">'
                    '<input name="code" type="text"><input name="pin" type="password">'
                    '<input name="Log In" type="submit" value="Log In">'
                    '<input name="lt" type="hidden" value="synthetic-fresh-lt">'
                    '<input name="_eventId" type="hidden" value="submit">'
                    + ('<input name="captcha" type="text">' if self.damage=='challenge' else '')+'</form>')
            if self.damage == 'empty-submit':
                html = html.replace('value="Log In"', 'value=""')
            elif self.damage == 'missing-submit-value':
                html = html.replace(' value="Log In"', '')
            return httpx.Response(200,text=html,headers={'content-type':'text/html;charset=UTF-8','set-cookie':'synthetic_cas=owned; Path=/; Secure'})
        if request.method == 'POST' and path.startswith('/iii/cas/login;jsessionid='):
            fields = parse_qs(request.content.decode(), keep_blank_values=True)
            submit = '' if self.damage in ('empty-submit','missing-submit-value') else 'Log In'
            assert fields == {'code':['synthetic-card'],'pin':['synthetic-pin'],'Log In':[submit],
                              'lt':['synthetic-fresh-lt'],'_eventId':['submit']}
            assert request.headers['cookie'] == 'synthetic_cas=owned'
            if self.damage == 'wrong-pin': return httpx.Response(200,text='<form>wrong PIN</form>')
            target = self.service + '&ticket=synthetic-one-use-ticket'
            if self.damage == 'callback-binding': target = target.replace('synthetic-cas-binding','other')
            return httpx.Response(303,headers={'Location':target})
        if path.endswith('/broker/cas/endpoint'):
            assert parse_qs(request.url.query.decode())['ticket'] == ['synthetic-one-use-ticket']
            fields = {'state':self.state, 'code':'synthetic-auth-code', 'session_state':'synthetic-session', 'iss':vega.ISSUER}
            if self.damage == 'state': fields['state'] = 'other'
            if self.damage == 'callback-issuer': fields['iss'] = 'https://evil.invalid'
            target = vega.CATALOG+'/#'+urlencode(fields)
            if self.damage == 'catalog-target': target = target.replace(vega.CATALOG,'https://evil.invalid')
            return httpx.Response(303,headers={'Location':target})
        if path.endswith('/openid-connect/token'):
            fields = parse_qs(request.content.decode())
            assert set(fields) == {'grant_type','client_id','redirect_uri','code','code_verifier'}
            assert fields['grant_type'] == ['authorization_code']
            assert fields['code'] == ['synthetic-auth-code']
            assert fields['redirect_uri'] == [vega.CATALOG+'/']
            assert b64(hashlib.sha256(fields['code_verifier'][0].encode()).digest()) == self.challenge
            return httpx.Response(200,json={'access_token':'synthetic-owned-access-token','id_token':self.jwt(),
                                            'token_type':'Bearer','expires_in':300})
        if path.endswith('/openid-connect/certs'):
            numbers = self.key.public_key().public_numbers()
            integer = lambda n: b64(n.to_bytes((n.bit_length()+7)//8,'big'))
            return httpx.Response(200,json={'keys':[{'kty':'RSA','kid':'synthetic-key','alg':'RS256','use':'sig',
                                                   'n':integer(numbers.n),'e':integer(numbers.e)}]})
        assert request.method == 'GET' and url.startswith(vega.API+'/api/')
        assert request.headers['iii-customer-domain'] == 'mvpl.na5.iiivega.com'
        assert request.headers['iii-host-domain'] == 'librarycatalog.mountainview.gov'
        assert request.headers['authorization'] == 'Bearer synthetic-owned-access-token'
        if path == '/api/search-result/patrons/me':
            assert request.headers['api-version'] == '2'
            assert parse_qs(request.url.query.decode()) == {'listsPrefetch':['10'],'showcasesPrefetch':['10']}
            body = {'id':'synthetic-SIERRA-ID','homeLibraryCode':'m'}
            if self.damage == 'identity': body['id'] = ''
            if self.damage == 'tenant': body['customerId'] = 'other-tenant'
            return httpx.Response(200,json=body)
        assert request.headers['api-version'] == '1'
        if path.endswith('/checkouts'):
            body = [loan()]
            headers = {}
            if self.damage == 'pagination': headers['Link'] = '<https://evil.invalid>; rel=next'
            if self.damage == 'total': headers['X-Total-Count'] = '2'
            if self.damage == 'truncation': headers['X-Truncated'] = 'true'
            if self.damage == 'object-array': body = {'items':body,'total':1}
            if self.damage == 'invalid-json': return httpx.Response(200,content=b'{"secret":',headers={'content-type':'application/json'})
            return httpx.Response(200,json=body,headers=headers)
        if path.endswith('/holds'):
            assert request.url.query == b'placedHoldIds='
            if self.damage == 'holds-fail': return httpx.Response(500,json={'message':'synthetic-private-error'})
            return httpx.Response(200,json=[hold()])
        d = dictionaries()
        if path == '/api/customization/material-types': return httpx.Response(200,json=d['material-types'])
        if path == '/api/search-result/customer/locations': return httpx.Response(200,json=d['locations'])
        raise AssertionError('Unallowlisted synthetic test request')


def test_synthetic_complete_mocktransport_flow(caplog):
    caplog.set_level(logging.DEBUG)
    flow = SyntheticFlow()
    result = vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(flow))
    assert result == normalize()
    assert len([r for r in flow.requests if r.method=='POST' and 'cas/login' in str(r.url)]) == 1
    assert all(not str(r.url).startswith(vega.CATALOG) for r in flow.requests)
    assert 'unrelated-concurrent-visible' in caplog.text
    assert 'synthetic-private-' not in caplog.text
    logging.getLogger('httpx').info('unrelated-after-visible')
    assert 'unrelated-after-visible' in caplog.text


@pytest.mark.parametrize('damage', ['discovery','broker','form-action','challenge','wrong-pin','callback-binding',
    'state','callback-issuer','catalog-target','signature','alg','jku','nonce','issuer','audience','expired','future',
    'identity','tenant','pagination','total','truncation','object-array','invalid-json','holds-fail'])
def test_synthetic_auth_and_collection_failures_are_closed_and_secret_free(damage, caplog):
    caplog.set_level(logging.DEBUG)
    flow = SyntheticFlow(damage)
    with pytest.raises(vega.ConnectorError) as error:
        vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(flow))
    assert 'synthetic-' not in str(error.value)
    assert 'synthetic-private-' not in caplog.text
    assert len([r for r in flow.requests if r.method=='POST' and 'cas/login' in str(r.url)]) <= 1
    assert all(urlsplit(str(r.url)).hostname in ('auth.na5.iiivega.com','classiccatalog.mountainview.gov','na5.iiivega.com') for r in flow.requests)
    logging.getLogger('httpcore.http11').debug('outside-visible')
    assert 'outside-visible' in caplog.text


@pytest.mark.parametrize(('card','pin'), [('', 'pin'),('card',''),('card','\ud800'),('\ud800','pin'),
    ('card','x\n'),('x'*1025,'pin'),(None,'pin'),('card', 1)])
def test_bad_credentials_do_not_reach_network(card, pin):
    calls = []
    with pytest.raises(vega.ConnectorError) as error:
        vega.fetch(card,pin,transport=httpx.MockTransport(lambda r:calls.append(r)))
    assert calls == []
    assert '\ud800' not in str(error.value)


def test_fresh_transactions_and_cookie_jars():
    flows = [SyntheticFlow(), SyntheticFlow()]
    for flow in flows:
        vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(flow))
        assert 'cookie' not in flow.requests[0].headers
    assert flows[0].state != flows[1].state and flows[0].nonce != flows[1].nonce
    assert flows[0].challenge != flows[1].challenge


@pytest.mark.parametrize('url', [
    vega.API+'/api/staff/users/me', vega.API+'/api/search-result/patrons/by-patron-id/1',
    vega.API+'/api/search-result/patrons/me/fines', vega.API+vega.CHECKOUTS+'?page=1',
    vega.API+vega.HOLDS+'?placedHoldIds=guessed-id', vega.API+vega.CHECKOUTS+'#fragment',
    vega.API+vega.CHECKOUTS+'?', vega.API.replace('https:','http:')+vega.CHECKOUTS,
    vega.API+':443'+vega.CHECKOUTS, vega.API+':444'+vega.CHECKOUTS,
    vega.API.replace('https://','https://user@')+vega.CHECKOUTS,
    vega.API+'.evil.invalid'+vega.CHECKOUTS, vega.CATALOG+'/#code=secret',
    vega.AUTH+'/auth/realms/other/protocol/openid-connect/certs',
])
def test_explicit_operation_allowlist_rejects_unreviewed_reads(url):
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda r:calls.append(r))) as client:
        session = vega._Session(client)
        with pytest.raises(vega.ConnectorError):
            session.request('GET',url)
    assert not calls


@pytest.mark.parametrize(('method','url','data'), [
    ('POST',vega.API+vega.CHECKOUTS,{}),('DELETE',vega.API+vega.HOLDS,None),
    ('POST',vega.TOKEN,{'grant_type':'password','username':'synthetic-card','password':'synthetic-pin'}),
    ('GET',vega.TOKEN,None),('POST',vega.CLASSIC+'/iii/cas/login',{'code':'synthetic-card','pin':'synthetic-pin'}),
])
def test_no_password_grants_or_account_mutations(method,url,data):
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda r:calls.append(r))) as client:
        with pytest.raises(vega.ConnectorError):
            vega._Session(client).request(method,url,data=data)
    assert not calls


@pytest.mark.parametrize('damage', ['body-limit','content-length','aggregate-limit','deadline','request-limit',
                                    'network-error','duplicate-json','invalid-utf8'])
def test_bounded_operations_and_safe_error_chains(damage,monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        if damage == 'body-limit': return httpx.Response(200,content=b'x'*100)
        if damage == 'aggregate-limit': return httpx.Response(200,content=b'x'*10)
        if damage == 'content-length': return httpx.Response(200,content=b'x',headers={'content-length':'100'})
        if damage == 'network-error': raise httpx.ReadError('synthetic-secret-network-error')
        if damage == 'duplicate-json': return httpx.Response(200,content=b'{"id":"synthetic-secret","id":"duplicate"}',headers={'content-type':'application/json'})
        if damage == 'invalid-utf8': return httpx.Response(200,content=b'\xffsynthetic-private',headers={'content-type':'application/json'})
        return httpx.Response(200,json={})
    if damage == 'body-limit': monkeypatch.setattr(vega,'MAX_BODY',20)
    if damage == 'aggregate-limit': monkeypatch.setattr(vega,'MAX_TOTAL_BODY',5)
    if damage == 'content-length': monkeypatch.setattr(vega,'MAX_BODY',20)
    if damage == 'deadline': monkeypatch.setattr(vega,'TOTAL_SECONDS',0)
    if damage == 'request-limit': monkeypatch.setattr(vega,'MAX_REQUESTS',0)
    with pytest.raises(vega.ConnectorError) as caught:
        vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(handler))
    assert 'synthetic' not in str(caught.value)
    assert caught.value.__suppress_context__
    if damage in ('deadline','request-limit'): assert not calls


@pytest.mark.parametrize('damage', ['identity','nonce','issuer','audience','signature'])
def test_own_identity_and_verified_token_precede_collections(damage):
    flow = SyntheticFlow(damage)
    with pytest.raises(vega.ConnectorError):
        vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(flow))
    assert not any(r.url.path.endswith(('/checkouts','/holds')) for r in flow.requests)


def test_synthetic_empty_arrays_require_owned_identity():
    flow = SyntheticFlow()
    def empty(request):
        response = flow(request)
        if request.url.path in (vega.CHECKOUTS,vega.HOLDS):
            return httpx.Response(200,json=[])
        return response
    result = vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(empty))
    assert result.items == ()  # Synthetic zero only; native zero semantics LIVE UNVERIFIED.


def test_all_array_count_is_not_independent_proof():
    flow = SyntheticFlow()
    def count(request):
        response = flow(request)
        if request.url.path == vega.CHECKOUTS:
            response.headers['X-Total-Count'] = '1'
        return response
    assert vega.fetch('synthetic-card','synthetic-pin',transport=httpx.MockTransport(count)) == normalize()
