"""ASGI entrypoint: uvicorn hub.app:app --host 127.0.0.1 --port 8731."""
from contextlib import asynccontextmanager
from datetime import date, datetime
import hmac
import hashlib
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from hub.calendar_view import build_calendar
from hub.library_info import build_groups as build_library_info_groups, local_today, WEEKDAYS
from hub.config import Settings
from hub.covers import CoverService, artwork_plan
from hub.providers import LA, Credentials, NotConfigured, UnknownLibrary
from hub.media import MEDIA_TYPES, is_explicit_audiobook, media_category
from hub.sale_sources import read_listings
from hub.sales import build_sales
from hub.store import Store, UnknownCard
from hub.sync import SyncService, SyncBusy, SyncWorker

COOKIE = 'library_hub_session'
ASSETS = Path(__file__).parent
SECURITY_HEADERS = {
    'cache-control': 'no-store',
    'content-security-policy': "default-src 'self'; script-src 'none'; style-src 'self'; img-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    'x-content-type-options': 'nosniff',
    'x-frame-options': 'DENY',
    # Keep native form POST Origins intact, but send no cross-origin referrers.
    'referrer-policy': 'same-origin',
    'permissions-policy': 'camera=(), microphone=(), geolocation=()',
    'strict-transport-security': 'max-age=31536000',
}


class SecurityMiddleware:
    """Bound HTTP bodies including chunked input before any form parsing."""
    def __init__(self, app, settings, state):
        self.app, self.settings, self.state = app, settings, state

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        async def safe_send(message):
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers', []))
                security = SECURITY_HEADERS.copy()
                if scope.get('path') == '/' and parse_qs(scope.get('query_string', b'').decode('latin1')).get('view') == ['grid']:
                    security['content-security-policy'] = security['content-security-policy'].replace("script-src 'none'", "script-src 'self'").replace("img-src 'self'", "img-src 'self' blob:")
                headers.extend((key.encode(), value.encode()) for key, value in security.items())
                message = {**message, 'headers':headers}
            await send(message)

        async def reject(code, text):
            await Response(text, status_code=code)(scope, receive, safe_send)

        headers = dict(scope['headers'])
        if len(scope.get('query_string', b'')) > 2048 or sum(len(k)+len(v) for k,v in scope['headers']) > 16384:
            return await reject(413, 'Request too large')
        try:
            declared = int(headers.get(b'content-length', b'0'))
        except ValueError:
            return await reject(400, 'Invalid request size')
        if declared < 0 or declared > self.settings.max_request_bytes:
            return await reject(413, 'Request too large')
        chunks, size = [], 0
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            if message['type'] != 'http.request':
                continue
            data = message.get('body', b'')
            size += len(data)
            if size > self.settings.max_request_bytes:
                return await reject(413, 'Request too large')
            chunks.append(data)
            if not message.get('more_body', False):
                break
        store = self.state.store
        client_ip = (scope.get('client') or ('unknown',))[0]
        if not await run_in_threadpool(store.rate_limit, 'http:global', 600, 60) or not await run_in_threadpool(store.rate_limit, 'http:'+client_ip, 120, 60):
            return await reject(429, 'Too many requests; try again later')
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type':'http.request', 'body':b''.join(chunks), 'more_body':False}
            return await receive()

        await self.app(scope, replay, safe_send)


def create_app(settings=None, *, store=None, connector=None):
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application):
        application.state.store = store or Store(settings.data_dir)
        application.state.sync_service = SyncService(application.state.store, connector)
        application.state.covers = CoverService(application.state.store.directory, application.state.store)
        worker = SyncWorker(application.state.sync_service, settings.sync_interval) if settings.worker_enabled else None
        if worker:
            worker.start()
        try:
            yield
        finally:
            await run_in_threadpool(application.state.covers.stop)
            if worker:
                await run_in_threadpool(worker.stop)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, debug=False)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    app.add_middleware(SecurityMiddleware, settings=settings, state=app.state)
    templates = Jinja2Templates(directory=str(ASSETS / 'templates'))

    def db(request):
        return request.app.state.store

    def session(request):
        return db(request).session(request.cookies.get(COOKIE))

    def authenticated(request):
        value = session(request)
        if not value or not value['authenticated'] or not db(request).has_admin():
            raise HTTPException(401, 'Authentication required')
        return value

    def set_cookie(response, value, seconds):
        response.set_cookie(COOKIE, value, max_age=seconds, secure=True, httponly=True, samesite='strict', path='/')

    def render(request, name, context=None, status_code=200):
        return templates.TemplateResponse(request=request, name=name, context=context or {}, status_code=status_code)

    async def form(request):
        if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
            raise HTTPException(415, 'Only URL-encoded forms are accepted')
        try:
            fields = parse_qs((await request.body()).decode('utf-8'), keep_blank_values=True, max_num_fields=10)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, 'Invalid form') from None
        if any(len(values) != 1 for values in fields.values()):
            raise HTTPException(400, 'Duplicate form fields')
        return {key: values[0] for key,values in fields.items()}

    def check_csrf(request, fields, current):
        origin = request.headers.get('origin')
        submitted = fields.get('csrf_token', '')
        if origin not in settings.trusted_origins or not current or not submitted or len(submitted) > 128 or not submitted.isascii() or not hmac.compare_digest(submitted, current['csrf']):
            raise HTTPException(403, 'Invalid origin or CSRF token')

    def media_filter(request):
        selected = request.query_params.get('media') or None
        if selected is not None and selected not in MEDIA_TYPES:
            raise HTTPException(400, 'Unsupported media filter')
        return selected

    def item_category(item):
        # Scope is authoritative even if a future provider supplies a familiar
        # format label for an item whose physical/digital identity is uncertain.
        return 'other' if item.get('material_scope') == 'unclassified' else media_category(item.get('format'))

    def cover_eligible(item):
        return artwork_plan(item) is not None

    def filter_items(items, selected_media):
        return [item for item in items if not selected_media or item_category(item) == selected_media]

    def require_fields(fields, expected):
        if set(fields) != set(expected) | {'csrf_token'}:
            raise HTTPException(400, 'Invalid form fields')

    def require_registered(request, library_id):
        try:
            db(request).require_library(library_id, include_disabled=True)
        except UnknownLibrary:
            raise HTTPException(400, 'Unsupported library') from None

    def busy_error():
        return HTTPException(409, 'A sync or settings update is running. Please try again shortly.')

    def registered_card(request, card_id):
        # Resolve the actual mapping, including paused cards. Never infer a
        # library/account key from a user-supplied identifier.
        card = next((card for card in db(request).cards(include_disabled=True)
                     if card['card_id'] == card_id), None)
        if card is None:
            raise HTTPException(400, 'Unsupported card')
        return card

    def settings_rate_limit(request):
        ip = request.client.host if request.client else 'unknown'
        if (not db(request).rate_limit('settings:global', 60, 60) or
                not db(request).rate_limit('settings:'+ip, 30, 60)):
            raise HTTPException(429, 'Too many settings updates; try again later')

    async def replacement_credentials(request, card_id, fields):
        number, pin = fields['card_number'], fields['pin']
        if (not number and not pin) or len(number) > 1024 or len(pin) > 1024:
            raise HTTPException(400, 'Enter at least one updated credential, at most 1024 characters each')
        # Blank fields are merged with the current values inside the store's
        # locked transaction, not with a potentially stale read here.
        return Credentials(number, pin)

    @app.get('/healthz')
    def health():
        # Only liveness; never reveal configuration, account data or counts.
        return {'status':'ok'}

    @app.get('/assets/style.css')
    def stylesheet():
        return Response((ASSETS / 'static/style.css').read_text(), media_type='text/css')

    @app.get('/assets/covers.js')
    def cover_script():
        return Response((ASSETS / 'static/covers.js').read_text(), media_type='application/javascript')

    @app.get('/covers/{token}')
    def cover(request: Request, token: str):
        authenticated(request)
        if len(token) != 32 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in token):
            raise HTTPException(404, 'Not found')
        ip = request.client.host if request.client else 'unknown'
        if not db(request).rate_limit('covers:'+ip, 600, 60):
            return Response(status_code=429, headers={'cache-control': 'no-store'})
        state, image = request.app.state.covers.get(token, db(request).session_hash(request.cookies.get(COOKIE)))
        if state != 'ready':
            return Response(status_code=204 if state == 'pending' else 404, headers={'cache-control': 'no-store'})
        return Response(image, media_type='image/jpeg', headers={
            'cache-control': 'private, no-store', 'x-cover-digest': hashlib.sha256(image).hexdigest()})

    @app.post('/covers/{token}/decode-error')
    async def cover_decode_error(request: Request, token: str):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'digest'})
        digest = fields['digest']
        if (len(token) != 32 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in token)
                or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)):
            raise HTTPException(400, 'Invalid cover report')
        ip = request.client.host if request.client else 'unknown'
        if not db(request).rate_limit('cover-errors:'+ip, 120, 60):
            return Response(status_code=429, headers={'cache-control': 'no-store'})
        success = await run_in_threadpool(request.app.state.covers.report_decode_error, token,
                                db(request).session_hash(request.cookies.get(COOKIE)), digest)
        return Response(status_code=204 if success else 503, headers={'cache-control': 'no-store'})

    @app.get('/setup', response_class=HTMLResponse)
    def setup(request: Request):
        if db(request).has_admin():
            return RedirectResponse('/login', status_code=303)
        current = session(request)
        new_token = None
        if not current:
            new_token, csrf = db(request).new_session()
        else:
            csrf = current['csrf']
        response = render(request, 'setup.html', {'csrf_token':csrf, 'error':None})
        if new_token:
            set_cookie(response, new_token, 900)
        return response

    @app.post('/setup')
    async def setup_submit(request: Request):
        if db(request).has_admin():
            return RedirectResponse('/login', status_code=303)
        fields = await form(request)
        current = session(request)
        check_csrf(request, fields, current)
        ip = request.client.host if request.client else 'unknown'
        if not db(request).rate_limit('setup:global', 20, 60) or not db(request).rate_limit('setup:'+ip, 8, 60):
            raise HTTPException(429, 'Too many setup attempts; try again later')
        password, confirmation = fields.get('password', ''), fields.get('confirm_password', '')
        if not 14 <= len(password) <= 1024 or password != confirmation:
            return render(request, 'setup.html', {'csrf_token':current['csrf'], 'error':'Use matching passwords of at least 14 characters.'}, 400)
        try:
            await run_in_threadpool(db(request).create_first_admin, password)
        except Exception:
            if db(request).has_admin():
                return RedirectResponse('/login', status_code=303)
            return render(request, 'setup.html', {'csrf_token':current['csrf'], 'error':'Setup could not be completed.'}, 500)
        db(request).delete_session(request.cookies.get(COOKIE))
        new_token, _ = db(request).new_session(authenticated=True, seconds=settings.session_seconds)
        response = RedirectResponse('/', status_code=303)
        set_cookie(response, new_token, settings.session_seconds)
        return response

    @app.get('/login', response_class=HTMLResponse)
    def login_page(request: Request):
        if not db(request).has_admin():
            return RedirectResponse('/setup', status_code=303)
        current = session(request)
        if current and current['authenticated']:
            return RedirectResponse('/', status_code=303)
        new_token = None
        if not current:
            new_token, csrf = db(request).new_session()
        else:
            csrf = current['csrf']
        response = render(request, 'login.html', {'csrf_token':csrf, 'error':None})
        if new_token:
            set_cookie(response, new_token, 900)
        return response

    @app.post('/login')
    async def login_submit(request: Request):
        fields = await form(request)
        current = session(request)
        check_csrf(request, fields, current)
        ip = request.client.host if request.client else 'unknown'
        if not db(request).rate_limit('login:global', 20, 60) or not db(request).rate_limit('login:'+ip, 8, 60):
            raise HTTPException(429, 'Too many login attempts; try again later')
        valid = await run_in_threadpool(db(request).verify_admin_password, fields.get('password', ''))
        if not valid:
            return render(request, 'login.html', {'csrf_token':current['csrf'], 'error':'Sign-in failed.'}, 401)
        db(request).delete_session(request.cookies.get(COOKIE))
        new_token, _ = db(request).new_session(authenticated=True, seconds=settings.session_seconds)
        response = RedirectResponse('/', status_code=303)
        set_cookie(response, new_token, settings.session_seconds)
        return response

    @app.get('/', response_class=HTMLResponse)
    def dashboard(request: Request):
        try:
            current = authenticated(request)
        except HTTPException:
            return RedirectResponse('/login' if db(request).has_admin() else '/setup', status_code=303)
        tab = request.query_params.get('tab') or 'loans'
        view = request.query_params.get('view') or 'list'
        if tab not in ('loans', 'holds'):
            raise HTTPException(400, 'Unsupported collection tab')
        if view not in ('list', 'grid'):
            raise HTTPException(400, 'Unsupported collection view')
        context = collection_context(request, current, tab=tab, view=view)
        kind = 'loan' if tab == 'loans' else 'hold'
        context['items'] = [item for item in context['items'] if item['kind'] == kind]
        context['has_unclassified'] = any(item.get('material_scope') == 'unclassified'
                                          for item in context['items'])
        context['kind_label'] = 'Loans' if tab == 'loans' else 'Holds'
        if view == 'grid':
            store = db(request)
            session_hash = store.session_hash(request.cookies.get(COOKIE))

            def validator(item):
                # Capture immutable membership fields, not a mutable snapshot.
                identity = (item['card_id'], item['library_id'], item['kind'],
                            item.get('item_id'), item.get('format'), item['title'], item.get('author'), item.get('material_scope'), artwork_plan(item),
                            item_category(item) if item.get('cover_source') else None)
                def valid():
                    with store.connection() as con:
                        row = con.execute('SELECT authenticated, expires FROM sessions WHERE token_hash=?',
                                          (session_hash,)).fetchone()
                    if not row or not row['authenticated'] or row['expires'] <= time.time():
                        return False
                    return any((v['card_id'], v['library_id'], v['kind'], v.get('item_id'), v.get('format'), v['title'], v.get('author'),
                                v.get('material_scope'), artwork_plan(v),
                                item_category(v) if v.get('cover_source') else None) == identity
                               and cover_eligible(v)
                               for v in store.read_snapshot()['items'])
                return valid

            candidates = [item for item in context['items'] if item.get('item_id') and cover_eligible(item)]
            # Include membership and ordering so reused slots always refer to the
            # same item, including when the same title appears on multiple cards.
            identities = tuple((i['card_id'], i['library_id'], i['kind'], i.get('item_id'), i['title'], i.get('author'),
                                item_category(i), i.get('format'), i.get('material_scope'), i.get('cover_source'))
                               for i in candidates[:request.app.state.covers.PAGE_SIZE])
            fingerprint = hashlib.sha256(repr(identities).encode()).digest()
            page = request.app.state.covers.new_page(session_hash, fingerprint) if candidates else None
            context['cover_handles'] = {
                id(item): request.app.state.covers.register(item, page, session_hash, validator(item), slot)
                for slot, item in enumerate(candidates)
            }
            context['item_identity'] = id
        context['notice'] = ('Sync finished. Check each library’s status below.'
                             if request.query_params.get('refreshed') == '1' else None)
        return render(request, 'dashboard.html', context)

    def selected_snapshot(request):
        """Validate membership and filter records against one coherent read."""
        selected = request.query_params.get('library') or None
        selected_card = request.query_params.get('card') or None
        selected_media = media_filter(request)
        snapshot = db(request).read_snapshot()
        libraries = {state['library_id']: state['name'] for state in snapshot['libraries']}
        cards = {card['card_id']: card for card in snapshot['cards']}
        if selected and selected not in libraries:
            raise HTTPException(400, 'Unsupported library')
        if selected_card and (selected_card not in cards or
                              (selected and cards[selected_card]['library_id'] != selected)):
            raise HTTPException(400, 'Unsupported card filter')
        items = [item for item in snapshot['items']
                 if (not selected or item['library_id'] == selected)
                 and (not selected_card or item['card_id'] == selected_card)]
        return snapshot, libraries, selected, selected_card, selected_media, filter_items(items, selected_media)

    def collection_context(request, current, *, tab, view='list'):
        snapshot, libraries, selected, selected_card, selected_media, items = selected_snapshot(request)
        selected_card_library = next((card['library_id'] for card in snapshot['cards']
                                      if card['card_id'] == selected_card), None)
        states = [state for state in snapshot['libraries']
                  if (not selected or state['library_id'] == selected)
                  and (not selected_card or state['library_id'] == selected_card_library)]
        cards = [card for card in snapshot['cards'] if not selected or card['library_id'] == selected]
        visible_cards = [card for card in cards if not selected_card or card['card_id'] == selected_card]
        health = visible_cards if selected_card else states
        today = datetime.now(LA).date()

        def collection_url(target=tab, *, library=None, media=None, card=None, view=view, month=None):
            # None preserves a filter; an empty string explicitly clears it.
            target_library = selected if library is None else library
            target_card = selected_card if card is None else card
            card_map = {member['card_id']: member for member in snapshot['cards']}
            # Generated library-switch links clear an incompatible card. Direct
            # mismatched query parameters are rejected by selected_snapshot.
            if target_card and target_library and card_map.get(target_card, {}).get('library_id') != target_library:
                target_card = None
            query = {'library': target_library, 'card': target_card,
                     'media': selected_media if media is None else media}
            path = '/calendar' if target == 'calendar' else '/'
            if target == 'calendar':
                query['month'] = month
            else:
                query['tab'] = 'holds' if target == 'holds' else None
                query['view'] = 'grid' if view == 'grid' else None
            encoded = urlencode({key: value for key, value in query.items() if value})
            return path + ('?' + encoded if encoded else '')

        def filter_url(library=None, media=None, card=None):
            return collection_url(library=library, media=media, card=card,
                                  month=request.query_params.get('month') if tab == 'calendar' else None)

        return {
            'csrf_token': current['csrf'], 'items': items, 'states': states,
            'libraries': libraries, 'selected': selected, 'today': today.isoformat(),
            'cards': cards, 'visible_cards': visible_cards, 'selected_card': selected_card,
            'media_types': MEDIA_TYPES, 'item_category': item_category,
            'selected_media': selected_media, 'filter_url': filter_url,
            'collection_url': collection_url, 'tab': tab, 'view': view,
            'summary_counts': {kind: sum(item['kind'] == kind for item in items)
                               for kind in ('loan', 'hold')},
            'has_unclassified': any(item.get('material_scope') == 'unclassified' for item in items),
            'any_attention': any(not state['last_success'] or state['stale'] or state['error'] for state in health),
            'has_snapshot': any(state['last_success'] for state in health),
        }

    @app.get('/calendar', response_class=HTMLResponse)
    def calendar_page(request: Request):
        try:
            current = authenticated(request)
        except HTTPException:
            return RedirectResponse('/login' if db(request).has_admin() else '/setup', status_code=303)
        context = collection_context(request, current, tab='calendar')
        try:
            context['calendar'] = build_calendar(context['items'], request.query_params.get('month'),
                                                 date.fromisoformat(context['today']))
        except ValueError:
            raise HTTPException(400, 'Invalid calendar month') from None
        return render(request, 'calendar.html', context)

    @app.get('/library-info', response_class=HTMLResponse)
    def library_info_page(request: Request):
        try:
            authenticated(request)
        except HTTPException:
            return RedirectResponse('/login' if db(request).has_admin() else '/setup', status_code=303)
        management = db(request).card_management()
        groups = build_library_info_groups(management['libraries'])
        return render(request, 'library_info.html', {
            'groups': groups,
            'today': local_today(datetime.now(LA)),
            'weekdays': WEEKDAYS,
        })

    @app.get('/sales', response_class=HTMLResponse)
    def sales_page(request: Request):
        try:
            authenticated(request)
        except HTTPException:
            return RedirectResponse('/login' if db(request).has_admin() else '/setup', status_code=303)
        store = db(request)
        # Sales are public facts, but the enabled-library selection is private.
        # A request reads local listings only; source refresh runs separately.
        libraries = store.library_definitions(include_disabled=False)
        now = datetime.now(LA)
        sales = build_sales(libraries, read_listings(store.directory), now.date(), now=now)
        return render(request, 'sales.html', {'sales': sales, 'tab': 'sales'})

    @app.get('/settings', response_class=HTMLResponse)
    def settings_page(request: Request):
        try:
            current = authenticated(request)
        except HTTPException:
            return RedirectResponse('/login' if db(request).has_admin() else '/setup', status_code=303)
        management = db(request).card_management()
        # Cards, masks, definitions, and names MUST come from this single read.
        states = {state['library_id']: state for state in management['libraries']}
        definitions = [{'library_id': key, 'name': state['name'],
                        'catalog_url': state['catalog_url'],
                        'enabled': state['enabled']} for key, state in states.items()]
        groups = {key: [card for card in management['cards'] if card['library_id'] == key]
                  for key in states}
        return render(request, 'settings.html', {
            'csrf_token': current['csrf'], 'libraries': {key: state['name'] for key, state in states.items()},
            'definitions': definitions, 'states': states, 'card_groups': groups,
        })

    @app.post('/settings/libraries/add')
    async def add_library(request: Request):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'name', 'catalog_url'})
        settings_rate_limit(request)
        try:
            await run_in_threadpool(db(request).add_library, fields['name'], fields['catalog_url'])
        except SyncBusy:
            raise busy_error() from None
        except ValueError as error:
            # Only fixed backend error codes are mapped; never echo form data.
            if str(error) == 'Library is already registered':
                message = 'This catalog is already registered. Edit the existing library in Settings; nothing was replaced.'
            elif str(error) == 'Library registry limit reached':
                message = 'The limit of 100 libraries has been reached. Manage existing libraries in Settings.'
            else:
                message = 'Use a nonblank, control-free name of at most 120 characters and a supported HTTPS catalog URL. Check Settings for supported catalogs.'
            raise HTTPException(400, message) from None
        return RedirectResponse('/settings?added=1', status_code=303)

    @app.post('/settings/libraries/{library_id}')
    async def update_library(request: Request, library_id: str):
        current = authenticated(request)
        require_registered(request, library_id)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'name', 'enabled'})
        settings_rate_limit(request)
        if fields['enabled'] not in ('true', 'false'):
            raise HTTPException(400, 'Choose shown and synced or hidden and paused')
        try:
            await run_in_threadpool(db(request).update_library, library_id, fields['name'], fields['enabled'] == 'true')
        except SyncBusy:
            raise busy_error() from None
        except UnknownLibrary:
            raise HTTPException(400, 'Unsupported library') from None
        except ValueError:
            raise HTTPException(400, 'Use a nonblank, control-free name of at most 120 characters') from None
        return RedirectResponse('/settings?updated=1', status_code=303)

    @app.post('/settings/libraries/{library_id}/cards')
    async def add_card(request: Request, library_id: str):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'label', 'card_number', 'pin'})
        require_registered(request, library_id)
        settings_rate_limit(request)
        if not fields['card_number'] or not fields['pin']:
            raise HTTPException(400, 'A new card requires its own card number and PIN')
        try:
            await run_in_threadpool(db(request).add_card, library_id, fields['label'],
                                    Credentials(fields['card_number'], fields['pin']))
        except SyncBusy:
            raise busy_error() from None
        except ValueError:
            raise HTTPException(400, 'Card not added. Use a valid label and credentials not already saved for this library; card limits also apply.') from None
        return RedirectResponse('/settings?card_added=1', status_code=303)

    @app.post('/settings/cards/{card_id}')
    async def update_card(request: Request, card_id: str):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'label', 'enabled'})
        registered_card(request, card_id)
        settings_rate_limit(request)
        if fields['enabled'] not in ('true', 'false'):
            raise HTTPException(400, 'Choose shown and synced or hidden and paused')
        try:
            await run_in_threadpool(db(request).update_card, card_id, fields['label'], fields['enabled'] == 'true')
        except SyncBusy:
            raise busy_error() from None
        except ValueError:
            raise HTTPException(400, 'Use a valid card label of at most 120 characters') from None
        return RedirectResponse('/settings?card_updated=1', status_code=303)

    @app.post('/settings/cards/{card_id}/credentials')
    async def save_card_credentials(request: Request, card_id: str):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'card_number', 'pin'})
        registered_card(request, card_id)
        settings_rate_limit(request)
        credentials = await replacement_credentials(request, card_id, fields)
        try:
            await run_in_threadpool(db(request).set_card_credentials, card_id, credentials, True)
        except SyncBusy:
            raise busy_error() from None
        except ValueError:
            raise HTTPException(400, 'Invalid or duplicate account details; nothing was replaced') from None
        return RedirectResponse('/settings?saved=1', status_code=303)

    @app.post('/settings/cards/{card_id}/reveal', response_class=HTMLResponse)
    async def reveal_card_credentials(request: Request, card_id: str):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'dashboard_password'})
        if request.query_params:
            raise HTTPException(400, 'Invalid reveal request')
        ip = request.client.host if request.client else 'unknown'
        if (not db(request).rate_limit('reveal:global', 20, 60) or
                not db(request).rate_limit('reveal:'+ip, 5, 60)):
            raise HTTPException(429, 'Too many reveal attempts; try again later')
        password = fields['dashboard_password']
        try:
            password.encode('utf-8')
        except UnicodeEncodeError:
            raise HTTPException(401, 'Reauthentication failed') from None
        if not password or len(password) > 1024:
            raise HTTPException(401, 'Reauthentication failed')
        valid = await run_in_threadpool(db(request).verify_admin_password, password)
        if not valid:
            raise HTTPException(401, 'Reauthentication failed')
        card = registered_card(request, card_id)
        try:
            credentials = await run_in_threadpool(db(request).get_card_credentials, card_id)
        except (UnknownCard, NotConfigured):
            raise HTTPException(400, 'Saved credentials are not available') from None
        return render(request, 'credentials_reveal.html', {'card': card, 'credentials': credentials})

    @app.post('/settings/{library_id}')
    async def save_library(request: Request, library_id: str):
        # Preserve the original primary-card endpoint for existing forms/clients.
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, {'card_number', 'pin'})
        require_registered(request, library_id)
        primary = next((card for card in db(request).cards(library_id, include_disabled=True)
                        if card['is_default']), None)
        if primary is None:
            raise HTTPException(400, 'Unsupported card')
        settings_rate_limit(request)
        credentials = await replacement_credentials(request, primary['card_id'], fields)
        try:
            await run_in_threadpool(db(request).set_card_credentials, primary['card_id'], credentials, True)
        except SyncBusy:
            raise busy_error() from None
        except ValueError:
            raise HTTPException(400, 'Invalid or duplicate account details; nothing was replaced') from None
        return RedirectResponse('/settings?saved=1', status_code=303)

    @app.get('/api/items')
    def api_items(request: Request):
        authenticated(request)
        _, _, _, _, _, items = selected_snapshot(request)
        return {'items': [{k: v for k, v in item.items() if k != 'cover_source'} for item in items]}

    @app.get('/api/status')
    def api_status(request: Request):
        authenticated(request)
        snapshot = db(request).read_snapshot()
        return {'libraries': snapshot['libraries'], 'cards': snapshot['cards']}

    @app.post('/refresh')
    async def refresh(request: Request):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        require_fields(fields, set())
        returns = request.query_params.getlist('return_to')
        if returns and returns != ['settings']:
            raise HTTPException(400, 'Unsupported refresh destination')
        if not db(request).rate_limit('refresh', 5, 60):
            raise HTTPException(429, 'Too many refreshes; try again later')
        try:
            await run_in_threadpool(request.app.state.sync_service.sync)
        except SyncBusy:
            raise HTTPException(409, 'A sync is already running') from None
        return RedirectResponse('/settings?refreshed=1' if returns else '/?refreshed=1', status_code=303)

    @app.post('/logout')
    async def logout(request: Request):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        db(request).delete_session(request.cookies.get(COOKIE))
        response = RedirectResponse('/login', status_code=303)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite='strict', path='/')
        return response

    return app


# No filesystem writes or network activity until ASGI lifespan startup.
app = create_app()
