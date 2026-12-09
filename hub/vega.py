"""Mountain View's narrowly scoped Vega CAS/OIDC read-only connector.

Contracts: research/mountainview/{REPORT,login-evidence,config-evidence,
source-evidence}; research/mountainview-acceptance/REPORT.md records one successful
authorized staged read (zero loans, one waiting unclassified hold). Other populated
shapes remain unverified. MockTransport tests are synthetic, not live acceptance.
No password grant, refresh retry, linked patrons or circulation writes.

The frontend treats both collections as whole arrays, without paging arguments.
No independent authoritative count was discovered. We reject all pagination /
partial signals and reconcile any advertised total, but this is NOT proof of
server-side completeness or verified-empty behavior. Large-account/native-count,
mixed-vendor, actual dates and ready-pickup acceptance remain explicit live gates
before claiming compatibility or activating reminders; reviewed setup may be
exposed as experimental, and successful parser tests do not remove those gates.

Only reviewed unambiguous material mappings with gates are physical. User-approved
unresolved materials/vendors remain visible as Unclassified/Other with explicit
material_scope metadata; they are not safe inputs for physical-only reminders.
Malformed rows and dictionaries, known contradictions and partial reads still fail.
"""
from __future__ import annotations

import base64
from datetime import date, datetime
from html.parser import HTMLParser
import hashlib
import json
import math
import re
import secrets
import time
import unicodedata
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import httpx

from hub.bibliocommons import _PRIVATE_HTTP_LOGS
from hub.libraries import MOUNTAIN_VIEW_CATALOG, validate_catalog_spec
from hub.providers import LA, LibraryItem, Snapshot, validate_snapshot

CATALOG = MOUNTAIN_VIEW_CATALOG
CLASSIC = 'https://classiccatalog.mountainview.gov'
API = 'https://na5.iiivega.com'
AUTH = 'https://auth.na5.iiivega.com'
ISSUER = AUTH + '/auth/realms/mvpl'
AUTHORIZATION = ISSUER + '/protocol/openid-connect/auth'
TOKEN = ISSUER + '/protocol/openid-connect/token'
JWKS = ISSUER + '/protocol/openid-connect/certs'
DISCOVERY = ISSUER + '/.well-known/openid-configuration'
REDIRECT = CATALOG + '/'
CUSTOMER_ID = '71aa7a5e-992a-4a6a-8ff3-44bcd284c306'
ME = '/api/search-result/patrons/me'
CHECKOUTS = ME + '/checkouts'
HOLDS = ME + '/holds'
MATERIALS = '/api/customization/material-types'
LOCATIONS = '/api/search-result/customer/locations'
MAX_BODY = 8 * 1024 * 1024
MAX_TOTAL_BODY = 32 * 1024 * 1024
MAX_REQUESTS = 16
TOTAL_SECONDS = 90
OP_SECONDS = 15
MAX_ROWS = 10000
_STATUS = {'i':'Ready For Pickup', 'b':'Ready For Pickup', 'j':'Ready For Pickup',
           'r':'Ready To Borrow', 's':'Sent By Mail', 't':'In Transit', '0':'Waiting', '':'Pending'}
_DIGITAL_VENDORS = frozenset({'overdrive','hoopla','cloudlibrary','borrowbox','axis360','dibiost'})
# Exact public code -> (description, workType, formatGroup). Never classify an
# arbitrary gates row, or classify only by a suggestive icon/alwaysAvailable.
_MATERIAL_SCOPE = {
    '1':('eBook','Book','eBook'),
    '2':('eMagazine','Book','Other'),
    '3':('eAudiobook','Book','eAudiobook'),
    '4':('Digital Resource','Other','Other'),
    '5':('Streaming Video','Video','Streaming Video'),
    '6':('Streaming Music','Other','Other'),
    '8':('Book Club Kit','Other','Other'),
    '9':('Parks Pass','Other','Other'),
    'a':('On Order Book','Other','Other'),
    'c':('Blu-ray Disc','Video','Blu-ray'),
    'cbb':("Children's Board Book",'Other','Other'),
    'cef':("Children's Early Fiction",'Book','Book'),
    'cf':("Children's Fiction",'Book','Book'),
    'cff':("Children's First Fiction",'Book','Book'),
    'cgn':("Children's Graphic Novels",'Book','Book'),
    'cla':("Children's World Language",'Book','Book'),
    'cnf':("Children's Non-Fiction",'Book','Book'),
    'cpi':("Children's Picture Book",'Book','Book'),
    'd':('Adult Graphic Novel','Book','Book'),
    'e':('Adult Non-Fiction Book','Book','Book'),
    'f':('Adult Fiction Book','Book','Book'),
    'g':('DVD','Video','DVD'),
    'i':('Audiobook','Book','Audiobook'),
    'j':('Music CD','Other','Other'),
    'k':('Kit','Other','Other'),
    'l':('Adult Large Type','Book','Large Print'),
    'm':('Game','Other','Other'),
    'o':('Adult World Lang Book','Book','Book'),
    'p':('Magazine/Newspaper','Other','Other'),
    'q':('Device','Other','Other'),
    'x':('Government Publication','Other','Other'),
    'yf':('Teen Fiction','Book','Book'),
    'ygn':('Teen Graphic Novels','Book','Book'),
    'ynf':('Teen Non-Fiction','Book','Book'),
}
_DIGITAL_CODES = frozenset('123456')


class ConnectorError(Exception):
    """Contains a fixed safe error code only, never provider text or secrets."""
    def __init__(self, code='request_failed'):
        super().__init__(code if code in {'request_failed','invalid_credentials','unsafe_target',
            'invalid_authentication','invalid_response','incomplete_response','limit_exceeded',
            'unsupported_scope'} else 'request_failed')


def _fail(code='invalid_response'):
    raise ConnectorError(code) from None


def _text(value, *, maximum=2000, empty=False):
    if (not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip())
            or any(unicodedata.category(c).startswith('C') for c in value)):
        _fail()
    try:
        value.encode('utf-8', errors='strict')
    except UnicodeError:
        _fail()
    return value


def _credentials(card, pin):
    try:
        for value in (card, pin):
            _text(value, maximum=1024)
    except ConnectorError:
        _fail('invalid_credentials')


def _json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail()
            result[key] = value
        return result
    def nonfinite(_):
        _fail()
    try:
        return json.loads(raw.decode('utf-8', errors='strict'), object_pairs_hook=pairs,
                          parse_constant=nonfinite)
    except (ValueError, UnicodeError, RecursionError):
        _fail()


def _query(raw, required, optional=()):
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True,
                          encoding='utf-8', errors='strict', max_num_fields=20)
    except (ValueError, UnicodeError):
        _fail('unsafe_target')
    output = {}
    for key, value in pairs:
        if key in output or key not in set(required) | set(optional):
            _fail('unsafe_target')
        _text(value, maximum=12000, empty=(key == 'placedHoldIds'))
        output[key] = value
    if not set(required).issubset(output):
        _fail('unsafe_target')
    return output


def _target(url, origin, path, required=(), optional=(), *, fragment=False):
    _text(url, maximum=16000)
    if (not url.isascii() or any(c.isspace() for c in url) or '\\' in url
            or re.search(r'%(?![0-9a-fA-F]{2})',url)):
        _fail('unsafe_target')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc != urlsplit(origin).netloc
            or not url.startswith(origin + '/') or parts.path != path
            or parts.username is not None or parts.password is not None):
        _fail('unsafe_target')
    if fragment:
        if parts.query or '?' in url.split('#',1)[0]:
            _fail('unsafe_target')
        return _query(parts.fragment, required, optional)
    if parts.fragment or '#' in url:
        _fail('unsafe_target')
    if not required and not optional and '?' in url:
        _fail('unsafe_target')
    return _query(parts.query, required, optional) if required or optional else {}


def _partial_object(value):
    if not isinstance(value, dict):
        _fail()
    if any(k in value for k in ('error','errors','cause','hasMore','hasNext','next','nextPage','cursor',
                                'continuationToken','total','totalCount','totalElements','page','pages','pagination',
                                'has_more','has_next','next_page','next_page_token','nextCursor','truncated')):
        _fail('incomplete_response')
    if value.get('partial', False) is not False or value.get('complete', True) is not True:
        _fail('incomplete_response')
    return value


def calendar_date(value):
    """Only canonical dates or explicit offset instants; library day is LA."""
    if not isinstance(value, str):
        _fail()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value, re.ASCII):
            result = date.fromisoformat(value)
            if result.isoformat() != value:
                _fail()
            return result
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', value, re.ASCII):
            _fail()
        offset = value[-6:]
        if offset[0] in '+-' and (int(offset[1:3]) > 23 or int(offset[4:]) > 59):
            _fail()
        return datetime.fromisoformat(value).astimezone(LA).date()
    except (ValueError, OverflowError):
        _fail()


def _dictionary(rows, fields):
    if not isinstance(rows, list) or not rows or len(rows) > MAX_ROWS:
        _fail()
    output = {}
    for row in rows:
        _partial_object(row)
        code = _text(row.get('code'), maximum=100)
        if code in output:
            _fail()
        for field in fields:
            _text(row.get(field))
        for key in ('allowRequestsWithNoItems','alwaysAvailable','chosen'):
            if key in row and type(row[key]) is not bool:
                _fail()
        output[code] = row
    return output


def normalize_snapshot(loans, holds, material_types, locations, *, catalog_url=CATALOG):
    """Strict schema/deadline parser with explicit user-approved scope fallback."""
    validate_catalog_spec('mountainview', 'vega', catalog_url)
    materials = _dictionary(material_types, ('description','workType','formatGroup'))
    places = _dictionary(locations, ('name',))
    if not isinstance(loans, list) or not isinstance(holds, list) or len(loans)+len(holds) > MAX_ROWS:
        _fail('incomplete_response')
    items = []
    for kind, rows in (('loan', loans), ('hold', holds)):
        seen = set()
        for row in rows:
            _partial_object(row)
            transaction = _text(row.get('id'))
            if transaction in seen:
                _fail('incomplete_response')
            seen.add(transaction)
            vendor = _text(row.get('vendor'), maximum=100)
            resource = _partial_object(row.get('resource'))
            _text(resource.get('id'))
            _text(resource.get('type'))
            if 'instanceId' in resource:
                _text(resource['instanceId'])
            title = _text(resource.get('title'))
            code = _text(resource.get('materialType'), maximum=100)
            mapping = materials.get(code)
            reviewed = mapping is not None and code in _MATERIAL_SCOPE
            if reviewed and tuple(mapping[k] for k in ('description','workType','formatGroup')) != _MATERIAL_SCOPE[code]:
                # Dictionary drift for a reviewed signature is not an unknown
                # material. Do not hide a known digital/physical contradiction.
                _fail('unsupported_scope')
            known_digital = code in _DIGITAL_CODES
            if vendor in _DIGITAL_VENDORS and code in _MATERIAL_SCOPE and not known_digital:
                _fail('unsupported_scope')
            digital = reviewed and known_digital and vendor in {'gates'} | _DIGITAL_VENDORS
            physical = reviewed and not known_digital and vendor == 'gates'
            due = pickup = location = None
            if kind == 'loan':
                calendar_date(row.get('checkOutDate'))
                due = calendar_date(row.get('dueDate'))
                status = 'Checked Out'
            else:
                raw_status = row.get('status')
                if not isinstance(raw_status, str) or raw_status not in _STATUS or type(row.get('frozen')) is not bool:
                    _fail()
                if (raw_status == 'r' and physical) or (known_digital and raw_status in ('i','b','j')):
                    _fail('unsupported_scope')
                status = _STATUS[raw_status]
                if row['frozen']:
                    if raw_status in ('i','b','j'):
                        _fail()
                    status = 'Frozen - ' + status
                location_code = _text(row.get('location'), maximum=100)
                if location_code not in places:
                    _fail()
                location = places[location_code]['name']
                for key in ('expirationDate','neededBy'):
                    if key in row:
                        calendar_date(row[key])
                if raw_status in ('i','b','j'):
                    pickup = calendar_date(row.get('expirationDate'))
            # Validate rows before exclusion: unknown/null/malformed mixed vendor
            # results cannot turn a partial account into a successful empty result.
            if digital:
                continue
            # Vega groups some explicit formats (notably Music CD and board
            # books) under Other. Preserve their observed material description
            # rather than flattening them and breaking the shared media filter.
            fmt = 'Unclassified'
            if physical:
                fmt = mapping['formatGroup'] if mapping['formatGroup'] != 'Other' else mapping['description']
            items.append(LibraryItem(kind=kind, title=title, status=status, due_date=due,
                pickup_deadline=pickup, item_id=transaction, pickup_location=location,
                format=fmt, source_url=catalog_url,
                material_scope='physical' if physical else 'unclassified'))
    snapshot = Snapshot(tuple(items))
    validate_snapshot(snapshot)
    return snapshot


class _Form(HTMLParser):
    """Accept exactly the reviewed native CAS controls, preserving fresh values."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if len({key for key, _ in attrs}) != len(attrs):
            _fail('invalid_authentication')
        attrs = dict(attrs)
        if tag == 'form':
            if self.current is not None:
                _fail('invalid_authentication')
            self.current = {'attrs':attrs, 'fields':{}}
            self.forms.append(self.current)
        elif self.current is not None:
            if tag in ('button','select','textarea','iframe','script'):
                _fail('invalid_authentication')
            if tag == 'input':
                name = attrs.get('name')
                expected = {'code':'text','pin':'password','Log In':'submit','lt':'hidden','_eventId':'hidden'}
                if (name not in expected or name in self.current['fields']
                        or attrs.get('type','text').lower() != expected[name]
                        or 'disabled' in attrs or 'formaction' in attrs or 'form' in attrs):
                    _fail('invalid_authentication')
                self.current['fields'][name] = attrs.get('value','')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == 'form':
            if self.current is None:
                _fail('invalid_authentication')
            self.current = None

    def validated(self, html, cas_url, service):
        self.feed(html)
        self.close()
        if self.current is not None or len(self.forms) != 1:
            _fail('invalid_authentication')
        form = self.forms[0]
        attrs, fields = form['attrs'], form['fields']
        if (attrs.get('method','').upper() != 'POST' or set(fields) != {'code','pin','Log In','lt','_eventId'}
                or attrs.get('enctype','application/x-www-form-urlencoded') != 'application/x-www-form-urlencoded'):
            _fail('invalid_authentication')
        action = urljoin(cas_url, _text(attrs.get('action'), maximum=16000))
        path = urlsplit(action).path
        if not re.fullmatch(r'/iii/cas/login;jsessionid=[A-Za-z0-9._-]{1,256}', path, re.ASCII):
            _fail('invalid_authentication')
        query = _target(action, CLASSIC, path, ('service',))
        if query['service'] != service:
            _fail('invalid_authentication')
        for name in ('lt','_eventId'):
            _text(fields[name], maximum=4096)
        # The observed anonymous form has a blank submit value. It is not an
        # authentication token; preserve it while requiring fresh hidden fields.
        _text(fields['Log In'], maximum=4096, empty=True)
        # Pre-filled credential controls are an unexpected challenge/account flow.
        if fields['code'] or fields['pin']:
            _fail('invalid_authentication')
        return action, fields


def _b64decode(value):
    if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9_-]+',value,re.ASCII):
        _fail('invalid_authentication')
    try:
        return base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except ValueError:
        _fail('invalid_authentication')


def _b64(value):
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def _id_token(token, jwks, nonce, access_token):
    """Verify RS256 using only the fixed discovery-bound realm JWKS."""
    parts = _text(token, maximum=64000).split('.')
    if len(parts) != 3:
        _fail('invalid_authentication')
    header, claims = (_json(_b64decode(p)) for p in parts[:2])
    if (not isinstance(header, dict) or set(header) - {'alg','kid','typ'}
            or header.get('alg') != 'RS256' or header.get('typ','JWT') != 'JWT'
            or not isinstance(claims, dict)):
        _fail('invalid_authentication')
    kid = _text(header.get('kid'), maximum=200)
    if not isinstance(jwks, dict) or not isinstance(jwks.get('keys'), list) or not 1 <= len(jwks['keys']) <= 100:
        _fail('invalid_authentication')
    matches = [key for key in jwks['keys'] if isinstance(key, dict) and key.get('kid') == kid]
    if len(matches) != 1:
        _fail('invalid_authentication')
    key = matches[0]
    if (key.get('kty') != 'RSA' or key.get('use','sig') != 'sig' or key.get('alg','RS256') != 'RS256'
            or key.get('key_ops',['verify']) != ['verify'] or any(k in key for k in ('jku','x5u','d'))):
        _fail('invalid_authentication')
    _text(key.get('n'),maximum=700)
    _text(key.get('e'),maximum=12)
    n, e = (int.from_bytes(_b64decode(key.get(k)), 'big') for k in ('n','e'))
    if not 2048 <= n.bit_length() <= 4096 or e != 65537:
        _fail('invalid_authentication')
    try:
        rsa.RSAPublicNumbers(e, n).public_key().verify(_b64decode(parts[2]),
            (parts[0]+'.'+parts[1]).encode('ascii'), padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        _fail('invalid_authentication')
    aud = claims.get('aud')
    audiences = [aud] if isinstance(aud,str) else aud
    if (not isinstance(audiences,list) or not audiences or any(not isinstance(a,str) for a in audiences)
            or len(set(audiences)) != len(audiences) or 'convergence' not in audiences
            or claims.get('azp','convergence' if len(audiences)==1 else None) != 'convergence'
            or claims.get('iss') != ISSUER or claims.get('nonce') != nonce):
        _fail('invalid_authentication')
    _text(claims.get('sub'))
    now = time.time()
    for name in ('exp','iat'):
        value = claims.get(name)
        if type(value) not in (int,float) or not math.isfinite(value):
            _fail('invalid_authentication')
    if claims['exp'] <= now or not 0 < claims['iat'] <= now + 60 or claims['iat'] >= claims['exp']:
        _fail('invalid_authentication')
    if 'nbf' in claims and (type(claims['nbf']) not in (int,float) or not math.isfinite(claims['nbf']) or claims['nbf'] > now):
        _fail('invalid_authentication')
    if 'at_hash' in claims and claims['at_hash'] != _b64(hashlib.sha256(access_token.encode('ascii')).digest()[:16]):
        _fail('invalid_authentication')
    return claims['exp']


def _allow_request(method, url, data):
    """Defense-in-depth exact operation allowlist, independent of redirect logic."""
    parts = urlsplit(url)
    if method == 'GET' and data is None:
        if url in (DISCOVERY, JWKS):
            _target(url, AUTH, parts.path)
            return
        if url.startswith(AUTHORIZATION + '?'):
            query = _target(url, AUTH, '/auth/realms/mvpl/protocol/openid-connect/auth',
                ('client_id','redirect_uri','response_mode','response_type','scope','state','nonce',
                 'kc_idp_hint','code_challenge','code_challenge_method'))
            expected = {'client_id':'convergence','redirect_uri':REDIRECT,'response_mode':'fragment',
                        'response_type':'code','scope':'openid','kc_idp_hint':'cas','code_challenge_method':'S256'}
            if any(query[k] != v for k,v in expected.items()):
                _fail('unsafe_target')
            return
        if parts.path == '/auth/realms/mvpl/broker/cas/login':
            query = _target(url,AUTH,parts.path,('session_code','client_id','tab_id'))
            if query['client_id'] != 'convergence':
                _fail('unsafe_target')
            return
        if parts.path == '/iii/cas/login':
            query = _target(url,CLASSIC,parts.path,('service',))
            _target(query['service'],AUTH,'/auth/realms/mvpl/broker/cas/endpoint',('state',))
            return
        if parts.path == '/auth/realms/mvpl/broker/cas/endpoint':
            _target(url,AUTH,parts.path,('state','ticket'))
            return
        if parts.path in (ME, CHECKOUTS, HOLDS, MATERIALS, LOCATIONS):
            required = ('listsPrefetch','showcasesPrefetch') if parts.path == ME else ('placedHoldIds',) if parts.path == HOLDS else ()
            query = _target(url,API,parts.path,required)
            if (parts.path == ME and query != {'listsPrefetch':'10','showcasesPrefetch':'10'}) or (parts.path == HOLDS and query != {'placedHoldIds':''}):
                _fail('unsafe_target')
            return
    if method == 'POST' and isinstance(data,dict):
        if url == TOKEN:
            _target(url,AUTH,'/auth/realms/mvpl/protocol/openid-connect/token')
            if (set(data) != {'grant_type','client_id','redirect_uri','code','code_verifier'}
                    or data['grant_type'] != 'authorization_code' or data['client_id'] != 'convergence'
                    or data['redirect_uri'] != REDIRECT):
                _fail('unsafe_target')
            return
        if re.fullmatch(r'/iii/cas/login;jsessionid=[A-Za-z0-9._-]{1,256}',parts.path,re.ASCII):
            query = _target(url,CLASSIC,parts.path,('service',))
            _target(query['service'],AUTH,'/auth/realms/mvpl/broker/cas/endpoint',('state',))
            if set(data) != {'code','pin','lt','_eventId','Log In'}:
                _fail('unsafe_target')
            return
    _fail('unsafe_target')


class _Session:
    def __init__(self, client):
        self.client = client
        self.deadline = time.monotonic() + TOTAL_SECONDS
        self.requests = 0
        self.bytes = 0

    def check(self):
        if time.monotonic() >= self.deadline:
            _fail('limit_exceeded')

    def request(self, method, url, *, headers=None, data=None):
        # Phase-specific state/form binding is checked by the caller as well.
        # No automatic redirects, retries, environment proxies or shared cookies.
        _allow_request(method,url,data)
        self.check()
        if urlsplit(url).netloc == urlsplit(API).netloc:
            if not hasattr(self, 'token_expiry') or time.monotonic() >= self.token_expiry:
                _fail('invalid_authentication')
        self.requests += 1
        if self.requests > MAX_REQUESTS:
            _fail('limit_exceeded')
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.netloc not in {urlsplit(o).netloc for o in (AUTH,CLASSIC,API)}:
            _fail('unsafe_target')
        with self.client.stream(method, url, headers=headers, data=data,
                                timeout=min(OP_SECONDS, max(.001,self.deadline-time.monotonic()))) as response:
            length = response.headers.get('content-length')
            if length is not None and (not re.fullmatch(r'[0-9]+',length) or int(length) > MAX_BODY):
                _fail('limit_exceeded')
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                self.check()
                self.bytes += len(chunk)
                if len(body)+len(chunk) > MAX_BODY or self.bytes > MAX_TOTAL_BODY:
                    _fail('limit_exceeded')
                body.extend(chunk)
            self.check()
            if length is not None and not response.headers.get('content-encoding') and len(body) != int(length):
                _fail('incomplete_response')
            return response.status_code, response.headers, bytes(body)

    def json(self, url, *, headers=None, method='GET', data=None, collection=False):
        status, response_headers, body = self.request(method,url,headers=headers,data=data)
        if status != 200 or response_headers.get('content-type','').split(';')[0].strip().lower() != 'application/json':
            _fail()
        result = _json(body)
        for key, value in response_headers.items():
            lower = key.lower().replace('_', '-')
            if lower in {'x-total-count','x-total-results','total-count'}:
                if not collection or not isinstance(result,list) or not re.fullmatch(r'[0-9]+',value) or int(value)!=len(result):
                    _fail('incomplete_response')
                continue
            # Header names are case-insensitive, and HTTPX/HTTP2 may already
            # lowercase them. Compact separators as well as case: CamelCase
            # tokenization alone would still miss x-totalrecords on the wire.
            compact = lower.replace('-', '')
            quota = compact[1:] if compact.startswith('x') else compact
            if quota in {'ratelimit','ratelimitlimit','ratelimitremaining',
                          'ratelimitreset','ratelimitpolicy','ratelimitrequestcount'}:
                continue
            # Account-ID metadata is not a count; AccountCount still is.
            signal = compact.replace('account', '')
            if (compact in {'link','range'} or compact.endswith('contentrange')
                    or any(word in signal for word in (
                        'total','count','limit','offset','page','size','items',
                        'records','results','rows','entries','elements','paginat',
                        'cursor','truncat','partial','hasnext','hasmore',
                        'nextlink','prevlink','continuation','remaining'))):
                _fail('incomplete_response')
        if collection and (not isinstance(result,list) or len(result)>MAX_ROWS):
            _fail('incomplete_response')
        return result

    def redirect(self, status, headers):
        if status not in (302,303) or 'location' not in headers:
            _fail('invalid_authentication')
        return _text(headers['location'], maximum=16000)

    def authenticate(self, card, pin):
        _target(DISCOVERY, AUTH, '/auth/realms/mvpl/.well-known/openid-configuration')
        discovery = self.json(DISCOVERY)
        if (not isinstance(discovery,dict) or discovery.get('issuer') != ISSUER
                or discovery.get('authorization_endpoint') != AUTHORIZATION
                or discovery.get('token_endpoint') != TOKEN or discovery.get('jwks_uri') != JWKS
                or not isinstance(discovery.get('code_challenge_methods_supported'),list)
                or 'S256' not in discovery['code_challenge_methods_supported']
                or not isinstance(discovery.get('id_token_signing_alg_values_supported'),list)
                or 'RS256' not in discovery['id_token_signing_alg_values_supported']):
            _fail('invalid_authentication')
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        auth_url = AUTHORIZATION+'?'+urlencode({'client_id':'convergence','redirect_uri':REDIRECT,
            'response_mode':'fragment','response_type':'code','scope':'openid','state':state,'nonce':nonce,
            'kc_idp_hint':'cas','code_challenge':_b64(hashlib.sha256(verifier.encode('ascii')).digest()),
            'code_challenge_method':'S256'})
        status, headers, _ = self.request('GET',auth_url)
        broker = self.redirect(status,headers)
        query = _target(broker, AUTH, '/auth/realms/mvpl/broker/cas/login',('session_code','client_id','tab_id'))
        if query['client_id'] != 'convergence':
            _fail('invalid_authentication')
        status, headers, _ = self.request('GET',broker)
        cas_url = self.redirect(status,headers)
        query = _target(cas_url, CLASSIC, '/iii/cas/login',('service',))
        service = query['service']
        cas_state = _target(service,AUTH,'/auth/realms/mvpl/broker/cas/endpoint',('state',))['state']
        status, headers, body = self.request('GET',cas_url)
        if status != 200 or headers.get('content-type','').split(';')[0].lower() != 'text/html':
            _fail('invalid_authentication')
        try:
            html = body.decode('utf-8',errors='strict')
        except UnicodeError:
            _fail('invalid_authentication')
        action, fields = _Form().validated(html,cas_url,service)
        fields['code'], fields['pin'] = card, pin
        # Exactly one PIN-bearing submission per fetch; never resubmit or retry.
        status, headers, _ = self.request('POST',action,data=fields)
        callback = self.redirect(status,headers)
        query = _target(callback,AUTH,'/auth/realms/mvpl/broker/cas/endpoint',('state','ticket'))
        if query['state'] != cas_state:
            _fail('invalid_authentication')
        status, headers, _ = self.request('GET',callback)
        final = self.redirect(status,headers)
        query = _target(final,CATALOG,'/',('state','code'),('session_state','iss'),fragment=True)
        if query['state'] != state or ('iss' in query and query['iss'] != ISSUER):
            _fail('invalid_authentication')
        # Consume the code locally; NEVER fetch the code-bearing catalog redirect.
        tokens = self.json(TOKEN,method='POST',data={'grant_type':'authorization_code',
            'client_id':'convergence','redirect_uri':REDIRECT,'code':query['code'],'code_verifier':verifier})
        if (not isinstance(tokens,dict) or tokens.get('token_type') != 'Bearer'
                or type(tokens.get('expires_in')) is not int or not 0 < tokens['expires_in'] <= 86400):
            _fail('invalid_authentication')
        access = _text(tokens.get('access_token'),maximum=64000)
        if not re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', access, re.ASCII):
            _fail('invalid_authentication')
        # Start access lifetime at token receipt, not after a slow JWKS fetch.
        self.token_expiry = time.monotonic()+tokens['expires_in']
        jwks = self.json(JWKS)
        id_expiry = _id_token(tokens.get('id_token'),jwks,nonce,access)
        self.token_expiry = min(self.token_expiry,time.monotonic()+id_expiry-time.time())
        self.check()
        return access

    def account(self, access, catalog_url):
        headers = {'iii-customer-domain':'mvpl.na5.iiivega.com',
                   'iii-host-domain':'librarycatalog.mountainview.gov','api-version':'2',
                   'Authorization':'Bearer '+access}
        identity = _partial_object(self.json(API+ME+'?listsPrefetch=10&showcasesPrefetch=10',headers=headers))
        _text(identity.get('id'))
        # /me is the server-owned patron endpoint in the validated mvpl realm.
        # Do not compare Keycloak sub with Sierra patron ID: different namespaces.
        if 'customerId' in identity and identity['customerId'] != CUSTOMER_ID:
            _fail('invalid_authentication')
        headers['api-version'] = '1'
        if 'homeLibraryCode' in identity:
            headers['iii-user-home-library-code'] = _text(identity['homeLibraryCode'],maximum=100)
        loans = self.json(API+CHECKOUTS,headers=headers,collection=True)
        holds = self.json(API+HOLDS+'?placedHoldIds=',headers=headers,collection=True)
        materials = self.json(API+MATERIALS,headers=headers,collection=True)
        locations = self.json(API+LOCATIONS,headers=headers,collection=True)
        if time.monotonic() >= self.token_expiry:
            _fail('invalid_authentication')
        snapshot = normalize_snapshot(loans,holds,materials,locations,catalog_url=catalog_url)
        self.check()
        return snapshot


def fetch(card_number, pin, *, catalog_url=CATALOG, transport=None):
    """Real bounded transport; tests inject MockTransport, never real credentials.

    New isolated cookie jar and S256 OIDC transaction on every call. All errors
    are secret-free, including invalid UTF-8 before any network is attempted.
    """
    _credentials(card_number,pin)
    try:
        validate_catalog_spec('mountainview','vega',catalog_url)
    except ValueError:
        _fail('unsafe_target')
    marker = _PRIVATE_HTTP_LOGS.set(True)
    try:
        with httpx.Client(trust_env=False,follow_redirects=False,transport=transport,
                          timeout=OP_SECONDS,limits=httpx.Limits(max_connections=1,max_keepalive_connections=1)) as client:
            session = _Session(client)
            access = session.authenticate(card_number,pin)
            return session.account(access,catalog_url)
    except ConnectorError:
        raise
    except Exception:
        raise ConnectorError('request_failed') from None
    finally:
        _PRIVATE_HTTP_LOGS.reset(marker)
