"""ASGI entrypoint: uvicorn hub.app:app --host 127.0.0.1 --port 8731."""
from contextlib import asynccontextmanager
from datetime import datetime
import hmac
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from hub.config import Settings
from hub.providers import LIBRARIES, LA, UnknownLibrary, require_library
from hub.store import Store
from hub.sync import SyncService, SyncBusy, SyncWorker

COOKIE = 'library_hub_session'
ASSETS = Path(__file__).parent
SECURITY_HEADERS = {
    'cache-control': 'no-store',
    'content-security-policy': "default-src 'self'; script-src 'none'; style-src 'self'; img-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    'x-content-type-options': 'nosniff',
    'x-frame-options': 'DENY',
    'referrer-policy': 'no-referrer',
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
                headers.extend((key.encode(), value.encode()) for key, value in SECURITY_HEADERS.items())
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
        worker = SyncWorker(application.state.sync_service, settings.sync_interval) if settings.worker_enabled else None
        if worker:
            worker.start()
        try:
            yield
        finally:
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

    def library_filter(request):
        selected = request.query_params.get('library') or None
        if selected:
            try:
                require_library(selected)
            except UnknownLibrary:
                raise HTTPException(400, 'Unsupported library') from None
        return selected

    @app.get('/healthz')
    def health():
        # Only liveness; never reveal configuration, account data or counts.
        return {'status':'ok'}

    @app.get('/assets/style.css')
    def stylesheet():
        return Response((ASSETS / 'static/style.css').read_text(), media_type='text/css')

    @app.get('/setup', response_class=HTMLResponse)
    def setup(request: Request):
        if db(request).has_admin():
            return RedirectResponse('/login', status_code=303)
        return render(request, 'setup.html')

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
        selected = library_filter(request)
        states = db(request).status()
        if selected:
            states = [state for state in states if state['library_id'] == selected]
        return render(request, 'dashboard.html', {
            'csrf_token':current['csrf'], 'items':db(request).items(selected), 'states':states,
            'libraries':LIBRARIES, 'selected':selected, 'today':datetime.now(LA).date().isoformat(),
            'has_snapshot':any(state['last_success'] for state in states),
            'notice':'Sync finished. Check each library’s status below.' if request.query_params.get('refreshed') == '1' else None,
        })

    @app.get('/api/items')
    def api_items(request: Request):
        authenticated(request)
        return {'items':db(request).items(library_filter(request))}

    @app.get('/api/status')
    def api_status(request: Request):
        authenticated(request)
        return {'libraries':db(request).status()}

    @app.post('/refresh')
    async def refresh(request: Request):
        current = authenticated(request)
        fields = await form(request)
        check_csrf(request, fields, current)
        if not db(request).rate_limit('refresh', 5, 60):
            raise HTTPException(429, 'Too many refreshes; try again later')
        try:
            await run_in_threadpool(request.app.state.sync_service.sync)
        except SyncBusy:
            raise HTTPException(409, 'A sync is already running') from None
        return RedirectResponse('/?refreshed=1', status_code=303)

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
