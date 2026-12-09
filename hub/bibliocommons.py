"""Strict, read-only BiblioCommons frontend adapter.

Initial contracts: research/REPORT.md and evidence.json, collected anonymously.
Authenticated fetches now verified for Palo Alto/San José physical loans and
empty holds; Sunnyvale, populated holds and live multi-page accounts remain
unverified. Raw authenticated fixtures are never saved. The only write is one
native login POST per explicit fetch. All other requests are allowlisted GETs;
no renew, cancel, pause, account switch, or logout exists here. Unknown schemas
fail closed.

Additional public app.main_fa15a6122f23d68a2374.js inspection established:
* module 80099 selects entities.users[auth.currentUserId], its numeric accounts,
  then entities.accounts whose id belongs to that user and libId == library.id;
* modules 71792/68857 declare numeric account/user ids and user.loggedIn;
* modules 48535/57593 declare bib.briefInfo with title/subtitle, authors as a
  list of strings, and format; module 95430 declares pickupLocation.code/name;
* module 45521 totals summary.status[status].PHYSICAL (DIGITAL is separate);
* the current-holds selector resolves list item IDs via entities.holds and metadataId
  via entities.bibs. No inline-list-object alternative is assumed.
These declarations are evidence of frontend expectations, not populated API
response guarantees. Account identity, pagination, summaries and every required
field must all validate before anything is returned.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from datetime import date
from html.parser import HTMLParser
import json
import logging
import math
import re
import time
from typing import Literal, overload
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import httpx

from .libraries import validate_catalog_id


_PRIVATE_HTTP_LOGS = ContextVar("library_hub_private_http_logs", default=False)


class _PrivateHTTPLogFilter(logging.Filter):
    """Drop token URLs and cookie/header traces only in connector contexts."""

    def filter(self, record):
        return not _PRIVATE_HTTP_LOGS.get()


# HTTPX INFO includes complete URLs, and HTTPCore DEBUG can include cookies.
# These are the logger names used by the locked HTTPX/HTTPCore dependencies.
# A context-local filter preserves unrelated requests and concurrent threads;
# never temporarily change process-wide logger levels or disabled flags.
_PRIVATE_HTTP_FILTER = _PrivateHTTPLogFilter()
for _logger_name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11",
                     "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_logger_name).addFilter(_PRIVATE_HTTP_FILTER)


_GATEWAY = "https://gateway.bibliocommons.com/v2"
_READ_ROUTES = frozenset({"/v2/checkedout", "/v2/holds", "/checkedout", "/holds", "/v2/sdk.js"})
_CHECKOUT_STATUSES = frozenset({"OUT", "COMING_DUE", "OVERDUE"})
_HOLD_STATUSES = frozenset({"NOT_YET_AVAILABLE", "NOT_READY", "IN_TRANSIT", "READY_SOON",
                            "READY_FOR_PICKUP", "SUSPENDED"})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_SDK_MARKER = re.compile(r"window\.BiblioCommonsSDK\s*=\s*\{\s*__initialState__\s*:\s*")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

# Only these catalog/client pairs have been established from public catalog
# metadata. Store the exact query, not the third-party URL, so generic JSON
# views cannot turn the source into a browser request. The image worker must
# revalidate and prepend the fixed origin/path before its own anonymous fetch.
_SYNDETICS_CLIENTS = {"paloalto": "paloaltocity", "sjpl": "sanjosepl", "sunnyvale": "sunnyvaleca"}


def syndetics_source(value, library_id):
    """Return a strictly validated exact query component, or None.

    No URL decoding or normalization: only the observed ASCII wire format is
    accepted, retaining the supplied parameter order for an exact later fetch.
    An empty ISBN is accepted only with a nonempty UPC, as observed on
    an anonymous music-CD record. Never throw on optional metadata.
    """
    if not isinstance(value, str) or len(value) > 512 or library_id not in _SYNDETICS_CLIENTS:
        return None
    prefix = "https://secure.syndetics.com/index.aspx?"
    if not value.startswith(prefix):
        return None
    query = value[len(prefix):]
    if not re.fullmatch(r"[A-Za-z0-9=/&.]+", query):
        return None
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=5)
    except ValueError:
        return None
    q = dict(pairs)
    if (len(q) != len(pairs) or not {"isbn", "client", "type", "oclc"} <= q.keys()
            or not q.keys() <= {"isbn", "client", "type", "oclc", "upc"}
            or q["client"] != _SYNDETICS_CLIENTS[library_id] or q["type"] != "xw12"
            or not re.fullmatch(r"(?:[0-9]{13}|[0-9]{9}[0-9Xx])?/SC\.GIF", q["isbn"])
            or not re.fullmatch(r"[0-9]{0,32}", q["oclc"])
            or not re.fullmatch(r"[0-9]{0,32}", q.get("upc", ""))
            or (q["isbn"] == "/SC.GIF" and not q.get("upc"))):
        return None
    return query


class ConnectorError(Exception):
    """A fixed, secret-free error code; never provider content or request URLs."""


def _catalog_id(value, error_code):
    # Raise outside the handler: do not retain a validator exception (or its
    # potentially private input) as the public connector error's context.
    try:
        return validate_catalog_id(value)
    except ValueError:
        pass
    raise ConnectorError(error_code)


def _mapping(value):
    if not isinstance(value, dict):
        raise ConnectorError("unsupported_schema")
    return value


@overload
def _text(value, *, optional: Literal[False] = False) -> str: ...


@overload
def _text(value, *, optional: Literal[True]) -> str | None: ...


def _text(value, *, optional=False):
    if value is None and optional:
        return None
    if (not isinstance(value, str) or not value.strip() or len(value) > 4096
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ConnectorError("unsupported_schema")
    return value


def _number(value, *, minimum=0, maximum=10000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConnectorError("unsupported_schema")
    return value


def _identity_number(value):
    return _number(value, minimum=1, maximum=2**63 - 1)


def _calendar_date(value):
    """Accept only exact local YYYY-MM-DD values; do not invent UTC semantics."""
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ConnectorError("invalid_date")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ConnectorError("invalid_date") from None


def _decode_json(text):
    # Duplicate keys (including pagination counts/IDs) cannot be trusted.
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ConnectorError("ambiguous_json")
            result[key] = value
        return result
    def invalid_constant(value):
        raise ConnectorError("invalid_json")
    try:
        return json.JSONDecoder(object_pairs_hook=pairs, parse_constant=invalid_constant).raw_decode(text.lstrip())
    except (ValueError, RecursionError):
        raise ConnectorError("invalid_json") from None


def _json_document(text):
    stripped = text.lstrip()
    value, end = _decode_json(stripped)
    if stripped[end:].strip():
        raise ConnectorError("invalid_json")
    return _mapping(value)


class _Document(HTMLParser):
    """Only collect the observed form/meta/state containers; never execute JS."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.metas = []
        self.state_scripts = []
        self.password = False
        self.challenge = False
        self._form = None
        self._script = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if len(attributes) != len(attrs):
            raise ConnectorError("ambiguous_html")
        classes = (attributes.get("class") or "").split()
        if ("data-sitekey" in attributes or "g-recaptcha" in classes or "h-captcha" in classes
                or attributes.get("id") == "challenge-form"
                or (tag == "iframe" and "captcha" in (attributes.get("src") or "").lower())
                or (tag == "script" and "/challenge-platform/" in (attributes.get("src") or ""))):
            self.challenge = True
        if tag == "form":
            if self._form is not None:
                raise ConnectorError("ambiguous_html")
            self._form = {"attributes": attributes, "inputs": []}
            self.forms.append(self._form)
        elif tag == "input":
            if (attributes.get("type") or "").lower() == "password":
                self.password = True
            if self._form is not None:
                self._form["inputs"].append(attributes)
        elif tag == "meta":
            self.metas.append(attributes)
        elif tag == "script":
            if attributes.get("type") == "application/json" and attributes.get("data-iso-key") == "_0":
                self._script = []
                self.state_scripts.append(self._script)

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "script":
            self._script = None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)

    def meta(self, name):
        return [m for m in self.metas if m.get("name") == name]


def _html(text):
    document = _Document()
    try:
        document.feed(text)
        document.close()
    except (ValueError, RecursionError):
        raise ConnectorError("unsupported_html") from None
    if document.challenge:
        raise ConnectorError("challenge_required")
    return document


def _state_from_text(text):
    document = _html(text)
    if document.password:
        raise ConnectorError("authentication_required")
    containers = document.state_scripts
    if len(containers) > 1:
        raise ConnectorError("unsupported_schema")
    if containers:
        return _json_document("".join(containers[0]))
    matches = list(_SDK_MARKER.finditer(text))
    if len(matches) > 1:
        raise ConnectorError("unsupported_schema")
    if matches:
        value, _ = _decode_json(text[matches[0].end():])
        return _mapping(value)
    return None


def _safe_join(base, target):
    try:
        return urljoin(base, target)
    except ValueError:
        raise ConnectorError("unsafe_redirect") from None


def _account_identity(state, library, base):
    app = _mapping(state.get("app"))
    if app.get("libraryDomain") != library or app.get("baseURL") != base:
        raise ConnectorError("account_identity_unverified")
    lib_id = _identity_number(_mapping(state.get("library")).get("id"))
    auth = _mapping(state.get("auth"))
    if auth.get("loginError") not in (None, False):
        raise ConnectorError("authentication_failed")
    current_id = _identity_number(auth.get("currentUserId"))
    session_id = _text(auth.get("sessionId"))
    auth_token = _text(auth.get("authToken"))
    if not session_id.isascii() or not auth_token.isascii():
        raise ConnectorError("unsupported_auth_material")
    entities = _mapping(state.get("entities"))
    users = _mapping(entities.get("users"))
    user = _mapping(users.get(str(current_id)))
    if _identity_number(user.get("id")) != current_id or user.get("loggedIn") is not True:
        raise ConnectorError("account_identity_unverified")
    owned = user.get("accounts")
    if not isinstance(owned, list) or not owned:
        raise ConnectorError("account_identity_unverified")
    owned_ids = [_identity_number(value) for value in owned]
    if len(set(owned_ids)) != len(owned_ids):
        raise ConnectorError("account_identity_unverified")
    accounts = _mapping(entities.get("accounts"))
    matches = []
    for account_id in owned_ids:
        account = _mapping(accounts.get(str(account_id)))
        if _identity_number(account.get("id")) != account_id:
            raise ConnectorError("account_identity_unverified")
        if _identity_number(account.get("libId")) == lib_id:
            matches.append(account_id)
    if len(matches) != 1:
        raise ConnectorError("account_identity_unverified")
    return matches[0], {"X-Session-Id": session_id, "X-Access-Token": auth_token,
                        "Accept": "application/json"}


def _physical_summary(borrowing, kind):
    key = "checkedout" if kind == "checkouts" else "holds"
    summary = _mapping(_mapping(borrowing.get("summaries")).get(key))
    statuses = _mapping(summary.get("status"))
    counts = {}
    for status, types in statuses.items():
        _text(status)
        if status not in (_HOLD_STATUSES if kind == "holds" else _CHECKOUT_STATUSES):
            raise ConnectorError("unsupported_status")
        types = _mapping(types)
        if not set(types) <= {"PHYSICAL", "DIGITAL"}:
            raise ConnectorError("unsupported_material_type")
        # The frontend's get(PHYSICAL, 0) default is not proof of a zero.
        counts[status] = _number(types.get("PHYSICAL"))
        if "DIGITAL" in types:
            _number(types["DIGITAL"])
    if sum(counts.values()) > 10000:
        raise ConnectorError("pagination_limit")
    return counts


def _row(reference, entities, kind, base):
    reference = _text(reference)
    row = _mapping(_mapping(entities.get(kind)).get(reference))
    id_key = "checkoutId" if kind == "checkouts" else "holdsId"
    if _text(row.get(id_key)) != reference:
        raise ConnectorError("unresolved_transaction")
    if row.get("materialType") != "PHYSICAL":
        raise ConnectorError("unsupported_material_type")
    metadata_id = _text(row.get("metadataId"))
    bib = _mapping(_mapping(entities.get("bibs")).get(metadata_id))
    brief = _mapping(bib.get("briefInfo"))
    title = _text(brief.get("title"))
    subtitle = brief.get("subtitle")
    if subtitle is not None and subtitle != "":
        title += ": " + _text(subtitle)
    authors = brief.get("authors")
    if authors is not None and not isinstance(authors, list):
        raise ConnectorError("unsupported_schema")
    author = "; ".join(_text(a) for a in authors) if authors else None
    if len(title) > 4096 or (author is not None and len(author) > 4096):
        raise ConnectorError("unsupported_schema")
    status = _text(row.get("status"))
    if status not in (_HOLD_STATUSES if kind == "holds" else _CHECKOUT_STATUSES):
        raise ConnectorError("unsupported_status")
    # Physical checkout rows can have format=null (observed live); use their
    # resolved bibliographic format, as the holds renderer already does.
    format_value = row.get("format") if kind == "checkouts" else None
    fmt = _text(brief.get("format") if format_value is None else format_value)
    due_date = None
    pickup_by = None
    pickup_location = None
    if kind == "checkouts":
        if "dueDate" not in row:
            raise ConnectorError("unsupported_schema")
        due_date = _calendar_date(row["dueDate"])
    else:
        pickup_by = _calendar_date(row.get("pickupByDate"))
        if status == "READY_FOR_PICKUP" and pickup_by is None:
            raise ConnectorError("pickup_deadline_unverified")
        location = row.get("pickupLocation")
        if location is not None:
            pickup_location = _text(_mapping(location).get("name"), optional=True)
    result = {"id": reference, "title": title, "author": author, "due_date": due_date,
            "pickup_by": pickup_by, "pickup_location": pickup_location, "status": status,
            "format": fmt, "source_url": base + ("/v2/checkedout" if kind == "checkouts" else "/v2/holds")}
    jacket = brief.get("jacket")
    if isinstance(jacket, dict) and jacket.get("type") == "SYNDETICS":
        # base has already been constructed from the validated catalog ID.
        library_id = urlsplit(base).hostname.removesuffix(".bibliocommons.com")
        source = syndetics_source(jacket.get("small"), library_id)
        if source is not None:
            result["cover_source"] = source
    return result


class _BudgetedStream(httpx.SyncByteStream):
    """Check raw chunks before HTTPX decoding can buffer a compressed trickle."""

    def __init__(self, source, check_deadline, maximum):
        self.source = source
        self.check_deadline = check_deadline
        self.maximum = maximum

    def __iter__(self):
        total = 0
        for chunk in self.source:
            self.check_deadline()
            total += len(chunk)
            if total > self.maximum:
                raise ConnectorError("response_too_large")
            yield chunk
            self.check_deadline()
        self.check_deadline()

    def close(self):
        self.source.close()


class BiblioCommonsClient:
    """Synchronous per-fetch in-memory sessions; injectable transport for tests.

    This is an unverified adapter, not a production-readiness declaration.
    Creating an instance performs no I/O. Calling fetch explicitly authorizes
    one login attempt at the selected validated catalog's exact HTTPS origin;
    this module never calls it automatically. App/store callers additionally
    require registry membership before invoking this low-level connector.
    """

    def __init__(self, *, transport: httpx.BaseTransport | None = None,
                 timeout: float = 20.0, page_size: int = 25, max_pages: int = 200,
                 max_response_bytes: int = 8 * 1024 * 1024, fetch_timeout: float = 60.0,
                 clock=time.monotonic, max_requests: int = 400):
        if type(timeout) not in (int, float) or not 0 < timeout <= 120:
            raise ConnectorError("invalid_configuration")
        self._page_size = _number(page_size, minimum=1, maximum=100)
        self._max_pages = _number(max_pages, minimum=1, maximum=200)
        self._max_bytes = _number(max_response_bytes, minimum=1024, maximum=16 * 1024 * 1024)
        self._timeout = timeout
        if type(fetch_timeout) not in (int, float) or not math.isfinite(fetch_timeout) or fetch_timeout <= 0:
            raise ConnectorError("invalid_configuration")
        if type(max_requests) is not int or not 1 <= max_requests <= 424:
            raise ConnectorError("invalid_configuration")
        self._transport = transport
        self._fetch_timeout = fetch_timeout
        self._clock = clock
        self._max_requests = max_requests
        self._deadline = None
        self._requests = 0

    @staticmethod
    def _catalog_url(url, base, *, allow_login, allow_sso=False):
        try:
            target, origin = urlsplit(url), urlsplit(base)
            if (target.scheme != "https" or target.hostname != origin.hostname
                    or target.username is not None or target.password is not None
                    or target.port not in (None, 443) or target.fragment):
                raise ConnectorError("unsafe_redirect")
            if target.path == "/user/login" and allow_login:
                if parse_qsl(target.query, keep_blank_values=True, strict_parsing=True) != [
                        ("destination", "/v2/checkedout")]:
                    raise ConnectorError("unsafe_login_destination")
            elif target.path == "/sso/web" and allow_sso:
                # Observed login bridge: one same-catalog GET immediately after
                # the sole credential POST. Never accept this on account reads.
                pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True)
                if (len(pairs) != 1 or pairs[0][0] != "token"
                        or not pairs[0][1] or len(target.query) > 8192
                        or not pairs[0][1].isascii()
                        or any(ord(c) < 33 or ord(c) == 127 for c in pairs[0][1])):
                    raise ConnectorError("unsafe_redirect")
            elif target.path not in _READ_ROUTES or target.query:
                raise ConnectorError("unsafe_redirect")
        except ValueError:
            raise ConnectorError("unsafe_redirect") from None
        return url

    @staticmethod
    def _gateway_url(url):
        try:
            # urlsplit strips raw tabs/newlines, which must not silently repair
            # a malformed catalog ID or route before validation.
            if any(ord(c) < 33 or ord(c) == 127 for c in url):
                raise ConnectorError("unsafe_gateway_route")
            target = urlsplit(url)
            route = re.fullmatch(
                r"/v2/libraries/([^/]+)/(checkouts|holds|borrowing/summaries)", target.path)
            if (target.scheme != "https" or target.hostname != "gateway.bibliocommons.com"
                    or target.username is not None or target.password is not None
                    or target.port not in (None, 443) or target.fragment
                    or route is None):
                raise ConnectorError("unsafe_gateway_route")
            _catalog_id(route[1], "unsafe_gateway_route")
            pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True)
            params = dict(pairs)
            if len(params) != len(pairs) or not re.fullmatch(r"[1-9][0-9]*", params.get("accountId", "")):
                raise ConnectorError("unsafe_gateway_route")
            if target.path.endswith("/borrowing/summaries"):
                if set(params) != {"accountId"}:
                    raise ConnectorError("unsafe_gateway_route")
            elif (not {"accountId", "page", "size", "materialType"} <= set(params)
                    or not set(params) <= {"accountId", "page", "size", "materialType", "sort"}
                    or params["materialType"] != "PHYSICAL"
                    or not re.fullmatch(r"[1-9][0-9]*", params["page"])
                    or not re.fullmatch(r"[1-9][0-9]*", params["size"])
                    or ("sort" in params and params["sort"] != "status")):
                raise ConnectorError("unsafe_gateway_route")
        except ValueError:
            raise ConnectorError("unsafe_gateway_route") from None

    def _request(self, client, method, url, *, base=None, allow_login=False, data=None, headers=None):
        # Gateway routes are constructed internally, never read from responses.
        self._check_deadline()
        allow_sso = False
        for redirects in range(6):
            self._check_deadline()
            if self._requests >= self._max_requests:
                raise ConnectorError("request_limit")
            self._requests += 1
            if base is not None:
                self._catalog_url(url, base, allow_login=allow_login, allow_sso=allow_sso)
                if method == "POST" and urlsplit(url).path != "/user/login":
                    raise ConnectorError("unsafe_login_destination")
            else:
                if method != "GET":
                    raise ConnectorError("unsafe_method")
                self._gateway_url(url)
            try:
                remaining = self._deadline - self._clock()
                if remaining <= 0:
                    raise ConnectorError("fetch_deadline_exceeded")
                op_timeout = min(self._timeout, remaining)
                with client.stream(method, url, data=data, headers=headers,
                                   timeout=httpx.Timeout(op_timeout)) as response:
                    status = response.status_code
                    if status in _REDIRECTS:
                        if base is None or redirects == 5 or (method == "POST" and status in (307, 308)):
                            raise ConnectorError("unsafe_redirect")
                        location = response.headers.get("location")
                        if not location:
                            raise ConnectorError("unsafe_redirect")
                        if allow_sso and method == "GET" and urlsplit(url).path == "/sso/web":
                            # This bridge establishes the catalog session, then
                            # offers website SSO. Do not forward its token to a
                            # second site. _fetch_impl verifies a fresh protected
                            # catalog page and account identity next; this is NOT
                            # evidence of successful login on its own.
                            return ""
                        was_post = method == "POST"
                        allow_sso = was_post
                        url = _safe_join(url, location)
                        # No POST replay, regardless of redirect semantics.
                        method, data = "GET", None
                        # After submitting credentials, never follow back to login.
                        if was_post or not allow_login or urlsplit(url).path != "/user/login":
                            allow_login = False
                        self._catalog_url(url, base, allow_login=allow_login, allow_sso=allow_sso)
                        continue
                    if status in (401, 403):
                        raise ConnectorError("authentication_required")
                    if status == 429:
                        raise ConnectorError("rate_limited")
                    if status != 200:
                        raise ConnectorError("provider_http_error")
                    content = bytearray()
                    if not response.is_stream_consumed:
                        response.stream = _BudgetedStream(
                            response.stream, self._check_deadline, self._max_bytes)
                    for chunk in response.iter_bytes():
                        self._check_deadline()
                        if len(content) + len(chunk) > self._max_bytes:
                            raise ConnectorError("response_too_large")
                        content.extend(chunk)
                        self._check_deadline()
                    self._check_deadline()
                    try:
                        return bytes(content).decode("utf-8")
                    except UnicodeError:
                        raise ConnectorError("unsupported_encoding") from None
            except (httpx.HTTPError, httpx.InvalidURL):
                if self._deadline is not None and self._clock() >= self._deadline:
                    raise ConnectorError("fetch_deadline_exceeded") from None
                raise ConnectorError("network_error") from None
        raise ConnectorError("unsafe_redirect")

    def _login(self, client, base, username, pin):
        url = base + "/user/login?" + urlencode({"destination": "/v2/checkedout"})
        document = _html(self._request(client, "GET", url, base=base, allow_login=True))
        self._check_deadline()
        forms = [f for f in document.forms if any(
            i.get("type") == "password" and i.get("name") == "user_pin" for i in f["inputs"])]
        if len(forms) != 1:
            raise ConnectorError("unsupported_login_form")
        form = forms[0]
        if str(form["attributes"].get("method", "")).lower() != "post":
            raise ConnectorError("unsupported_login_form")
        action = form["attributes"].get("action")
        if not isinstance(action, str) or not action:
            raise ConnectorError("unsupported_login_form")
        target = _safe_join(url, action)
        self._catalog_url(target, base, allow_login=True)
        if urlsplit(target).path != "/user/login":
            raise ConnectorError("unsafe_login_destination")
        fields = {}
        for name in ("utf8", "local", "authenticity_token", "name", "user_pin", "commit"):
            nodes = [i for i in form["inputs"] if i.get("name") == name]
            if len(nodes) != 1:
                raise ConnectorError("unsupported_login_form")
            fields[name] = nodes[0].get("value", "")
        metas = document.meta("csrf-token")
        params = document.meta("csrf-param")
        if (len(metas) != 1 or len(params) != 1
                or params[0].get("content") != "authenticity_token"
                or metas[0].get("content") != _text(fields["authenticity_token"])
                or fields["utf8"] != "✓" or fields["local"] != "false"
                or fields["commit"] != "Log In"):
            raise ConnectorError("unsupported_login_form")
        fields.update(name=username, user_pin=pin)
        # This is the ONLY POST site in this module, called at most once.
        result = self._request(client, "POST", target, base=base, allow_login=True, data=fields)
        if _html(result).password:
            raise ConnectorError("authentication_failed")

    def _collection(self, client, library, account_id, headers, kind, base):
        result, seen = [], set()
        baseline = None
        baseline_summary = None
        status_counts = {}
        for page in range(1, self._max_pages + 1):
            query = {"accountId": str(account_id), "materialType": "PHYSICAL",
                     "page": str(page), "size": str(self._page_size)}
            if kind == "checkouts":
                query["sort"] = "status"
            url = f"{_GATEWAY}/libraries/{library}/{kind}?{urlencode(query)}"
            body = _json_document(self._request(client, "GET", url, headers=headers))
            if body.get("error") is not None or body.get("errors"):
                raise ConnectorError("provider_error")
            borrowing = _mapping(body.get("borrowing"))
            collection = _mapping(borrowing.get(kind))
            pagination = _mapping(collection.get("pagination"))
            count = _number(pagination.get("count"))
            limit = _number(pagination.get("limit"), minimum=1, maximum=self._page_size)
            current = _number(pagination.get("page"), minimum=1, maximum=self._max_pages)
            pages = _number(pagination.get("pages"), maximum=self._max_pages)
            expected_pages = (count + limit - 1) // limit
            if (current != page or (count > 0 and pages != expected_pages)
                    or (count == 0 and pages not in (0, 1))):
                raise ConnectorError("pagination_mismatch")
            scope = (count, limit, pages)
            if baseline is not None and scope != baseline:
                raise ConnectorError("pagination_changed")
            baseline = scope
            summary = _physical_summary(borrowing, kind)
            if sum(summary.values()) != count:
                raise ConnectorError("summary_mismatch")
            if baseline_summary is not None and summary != baseline_summary:
                raise ConnectorError("summary_changed")
            baseline_summary = summary
            references = collection.get("items")
            if not isinstance(references, list) or len(references) != min(limit, max(0, count - (page - 1) * limit)):
                raise ConnectorError("partial_page")
            entities = _mapping(body.get("entities"))
            # The live gateway omits bibs for genuinely empty collections.
            # Identity, physical summary, explicit zero pagination, and empty
            # references have already been checked; never default missing data
            # for a nonempty collection or accept a malformed present map.
            _mapping(entities.get(kind))
            if count or "bibs" in entities:
                _mapping(entities.get("bibs"))
            for reference in references:
                item = _row(reference, entities, kind, base)
                if item["id"] in seen:
                    raise ConnectorError("duplicate_transaction")
                seen.add(item["id"])
                result.append(item)
                status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
            if page >= max(1, pages):
                if len(result) != count or any(status_counts.get(s, 0) != n for s, n in summary.items()):
                    raise ConnectorError("count_mismatch")
                if any(s not in summary for s in status_counts):
                    raise ConnectorError("summary_mismatch")
                return result
        raise ConnectorError("pagination_limit")

    def _check_deadline(self):
        if self._deadline is not None and self._clock() >= self._deadline:
            raise ConnectorError("fetch_deadline_exceeded")

    def fetch(self, library_id: str, username: str, pin: str) -> dict:
        logging_context = _PRIVATE_HTTP_LOGS.set(True)
        try:
            try:
                return self._fetch_impl(library_id, username, pin)
            except (UnicodeEncodeError, UnicodeDecodeError):
                failure = True
        finally:
            _PRIVATE_HTTP_LOGS.reset(logging_context)
        if failure:
            raise ConnectorError("unsupported_encoding")

    def _fetch_impl(self, library_id: str, username: str, pin: str) -> dict:
        library_id = _catalog_id(library_id, "unsupported_library")
        _text(username)
        _text(pin)
        self._deadline = self._clock() + self._fetch_timeout
        self._requests = 0
        base = f"https://{library_id}.bibliocommons.com"
        # No shared/persistent cookies, credentials, tokens, state, or raw dumps.
        with httpx.Client(transport=self._transport, timeout=self._timeout,
                          follow_redirects=False, trust_env=False) as client:
            try:
                self._login(client, base, username, pin)
                page = self._request(client, "GET", base + "/v2/checkedout", base=base)
                state = _state_from_text(page)
                if state is None:
                    sdk = self._request(client, "GET", base + "/v2/sdk.js", base=base)
                    state = _state_from_text(sdk)
                if state is None:
                    raise ConnectorError("authenticated_state_unavailable")
                account_id, headers = _account_identity(state, library_id, base)
                loans = self._collection(client, library_id, account_id, headers, "checkouts", base)
                holds = self._collection(client, library_id, account_id, headers, "holds", base)
                self._check_deadline()
                return {"loans": loans, "holds": holds}
            finally:
                client.cookies.clear()

    __call__ = fetch


def fetch(library_id: str, username: str, pin: str) -> dict:
    """Convenience entry point; no network is used until this is called."""
    return BiblioCommonsClient().fetch(library_id, username, pin)
