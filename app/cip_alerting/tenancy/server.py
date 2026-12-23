"""Multi-tenant HTTP server: tenant pages, the platform console and the JSON API (standard library only).

Pages
-----
/<url-id>/login, /<url-id>/...   a tenant's sign-in page and app (url id: 12 random lower-case letters/digits)
/platform                        platform console (Tenant Admin)
/static/...                      fonts and default Encytics logos shipped in the image
Anything else (unknown, disabled or reserved ids included) gets the same generic "not found" page.

API (relative /api, so the same build works on any host)
---
Public, before sign-in:
  GET  /api/public/tenants/<url-id>              branding and theme for the sign-in page
  GET  /api/public/tenants/<url-id>/logo/<slot>  a logo (slots: main, dark, icon, signin, report)
  POST /api/auth/login                           {urlId, username, password} -> tenant token
  POST /api/platform/login                       {username, password} -> platform token
Tenant token (Authorization: Bearer ...): the tenant comes from the token's signed ``tid`` claim, never the URL.
  GET  /api/auth/me
  every CIP route of api.py (/api/status, /api/overview, /api/alerts/<id>, ... POST acknowledge / targets / replay)
  GET|POST /api/users, PATCH|DELETE /api/users/<id>, POST /api/users/<id>/status|password   (Tenant Admin role)
Gateway token: POST /api/readings, GET /api/readings/schema
Platform token: /api/platform/... (tenants, branding, logos, data files, URL ids, gateway tokens)
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ..api import WEB_DIR, ApiError, CipHandler
from ..models import json_safe
from . import auth
from .db import Database, IsolationError, request_tenant
from .engines import Engines, NotReady
from .datastore import DataStore
from .files import IMAGE_TYPES, MAX_DATA_BYTES
from .platform import (DEFAULT_LOGOS, LOGO_LABELS, LOGO_SLOTS, RESERVED_IDS, SIDEBARS, TENANT_ROLES, THEME_PRESETS, WRITE_ROLES,
                       Platform, PlatformError, Tenant, public_view, user_view)

logger = logging.getLogger(__name__)

STATIC_DIR = WEB_DIR / 'static'
STATIC_TYPES = {'.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.woff2': 'font/woff2',
                '.png': 'image/png', '.svg': 'image/svg+xml', '.ico': 'image/x-icon'}
PAGE_HEADERS = {
    'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',   # the sign-in URL id never leaks to other sites
}
IMAGE_HEADERS = {'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                 'X-Content-Type-Options': 'nosniff'}
NOT_FOUND_PAGE = b"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Not found</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:#111418;background:#f6f7f8}
h1{font-size:22px;margin:0 0 6px}p{margin:0;color:#4f565f}</style></head><body><div><h1>Page not found</h1><p>Check the link you were given.</p></div></body></html>"""
MAX_JSON = 64 * 1024
MAX_UPLOAD_JSON = MAX_DATA_BYTES * 4 // 3 + 64 * 1024
GENERIC_LOGIN_ERROR = 'Wrong username or password'


def refresh_seconds(name: str = 'UI_REFRESH_SECONDS', default: int = 15) -> int:
    """How often an open page asks for new figures: $UI_REFRESH_SECONDS normally (default 15) and
    $REPLAY_REFRESH_SECONDS while a replay plays (default 1). 1 to 3600 seconds."""
    raw = os.environ.get(name, '').strip()
    try:
        return min(max(int(raw or default), 1), 3600)
    except ValueError:
        logger.warning('%s must be a whole number, not %r; using %d', name, raw, default)
        return default


class App:
    def __init__(self, db: Database, data: DataStore, platform: Platform, engines: Engines, signer: auth.Signer,
                 web_dir: Path = WEB_DIR):
        self.db, self.data, self.platform, self.engines, self.signer = db, data, platform, engines, signer
        self.web_dir = web_dir
        self.refresh_seconds = refresh_seconds()
        self.replay_refresh_seconds = refresh_seconds('REPLAY_REFRESH_SECONDS', 1)
        self.throttle = auth.LoginThrottle()


def _b64(data, field: str = 'data') -> bytes:
    if not isinstance(data, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, f'"{field}" must be base64 text')
    if data.startswith('data:'):
        data = data.split(',', 1)[-1]
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(HTTPStatus.BAD_REQUEST, f'"{field}" is not valid base64') from None


def make_handler(app: App):
    class Handler(CipHandler):
        server_version = 'Rinsewise/1.0'
        ALLOW = 'GET, HEAD, POST, PATCH, DELETE'
        web_dir = app.web_dir

        tenant: Tenant | None = None
        user: dict | None = None
        platform_user: dict | None = None
        _ctx = None

        # ------------------------------------------------------------ plumbing
        def _signed_in_actor(self) -> str | None:
            return self.user['display_name'] if self.user else None

        def _run(self, route):
            def wrapped():
                try:
                    route()
                except PlatformError as err:
                    raise ApiError(err.status, err.message) from None
                except IsolationError:
                    logger.exception('Isolation check failed for %s %s', self.command, self.path)
                    raise ApiError(HTTPStatus.FORBIDDEN, 'Forbidden') from None
                finally:
                    if self._ctx is not None:
                        request_tenant.reset(self._ctx)
                        self._ctx = None
            self._guarded(wrapped)

        def do_GET(self):
            self._run(self._route_get)

        def do_HEAD(self):
            self.head_only = True
            self._run(self._route_get)

        def do_POST(self):
            self._run(lambda: self._route_write('POST'))

        def do_PATCH(self):
            self._run(lambda: self._route_write('PATCH'))

        def do_DELETE(self):
            self._run(lambda: self._route_write('DELETE'))

        def _parts(self) -> tuple[list[str], dict]:
            url = urlsplit(self.path)
            from urllib.parse import parse_qs
            query = {key: values[-1] for key, values in parse_qs(url.query).items()}
            return [unquote(p) for p in url.path.strip('/').split('/') if p], query

        def _page(self, body: bytes, status=HTTPStatus.OK):
            self._send(status, body, 'text/html; charset=utf-8', PAGE_HEADERS)

        def _not_found_page(self):
            self._page(NOT_FOUND_PAGE, HTTPStatus.NOT_FOUND)

        def _body(self, limit: int = MAX_JSON) -> dict:
            body = self._read_json(limit)
            if body is None:
                return {}
            if not isinstance(body, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, 'Body must be a JSON object')
            return body

        def _client(self) -> str:
            return self.headers.get('X-Forwarded-For', '').split(',')[0].strip() or self.client_address[0]

        # ------------------------------------------------------------ authentication
        def _claims(self, *kinds: str) -> dict:
            scheme, _, token = (self.headers.get('Authorization') or '').partition(' ')
            if scheme.lower() != 'bearer' or not token.strip():
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'Sign in required', headers={'WWW-Authenticate': 'Bearer'})
            try:
                claims = app.signer.verify(token.strip())
            except auth.TokenError:
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'Session expired; sign in again') from None
            if claims.get('knd') not in kinds:
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'This sign-in cannot be used here')
            return claims

        def _tenant_auth(self, *kinds: str) -> dict:
            """Tenant (or gateway) token -> self.tenant, self.user; pins the request to the tenant's schema."""
            claims = self._claims(*kinds)
            try:
                tenant = app.platform.tenant(claims.get('tid'))
            except PlatformError:
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'Session expired; sign in again') from None
            if not tenant.active:
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'Session expired; sign in again')
            self._ctx = request_tenant.set(tenant.schema)
            self.tenant = tenant
            if claims['knd'] == 'gateway':
                if claims.get('ver') != tenant.gateway_key:
                    raise ApiError(HTTPStatus.UNAUTHORIZED, 'Gateway token revoked')
                return claims
            user = app.platform.user_row(tenant, claims.get('sub'))
            if user is None or user['status'] != 'active' or user['token_version'] != claims.get('ver'):
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'Session expired; sign in again')
            self.user = user
            return claims

        def _require_role(self, *roles: str) -> None:
            if self.user is None or self.user['role'] not in roles:
                raise ApiError(HTTPStatus.FORBIDDEN, 'Your role does not allow this')

        def _platform_auth(self) -> None:
            claims = self._claims('platform')
            user = app.platform.platform_user(claims.get('sub'))
            if (user is None or user['status'] != 'active' or user['token_version'] != claims.get('ver')
                    or user['role'] != 'tenant_admin'):
                raise ApiError(HTTPStatus.UNAUTHORIZED, 'Session expired; sign in again')
            self.platform_user = user

        def _engine(self):
            try:
                self.svc = app.engines.get(self.tenant.id)
            except NotReady as exc:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE,
                               'The plant data could not be loaded: ' + exc.error if exc.error else
                               'The plant data is still loading', extra={'starting': not exc.error},
                               headers={'Retry-After': '2'}) from None

        # ------------------------------------------------------------ GET
        def _route_get(self):
            parts, query = self._parts()
            if parts == ['healthz']:
                return self._json({'ok': True})
            if parts[:1] == ['static']:
                return self._static(parts[1:])
            if not parts:   # bare host: send people to the console rather than a dead end
                return self._send(HTTPStatus.FOUND, b'', 'text/plain', {'Location': '/platform'})
            if parts[:1] == ['platform']:
                return self._page((app.web_dir / 'platform.html').read_bytes())
            if len(parts) >= 2 and parts[0] in RESERVED_IDS and parts[1] == 'login':
                return self._not_found_page()   # /api/login, /login/login: same as any unknown sign-in link
            if parts[:1] != ['api']:
                return self._tenant_page(parts)
            if parts[:3] == ['api', 'public', 'tenants'] and len(parts) in (4, 6):
                tenant = app.platform.tenant_by_url(parts[3])
                if tenant is None:
                    return self._error(HTTPStatus.NOT_FOUND, 'Not found')
                if len(parts) == 4:
                    return self._json(public_view(tenant))
                if parts[4] == 'logo' and parts[5] in LOGO_SLOTS:
                    return self._logo(tenant, parts[5], public=True)
                return self._error(HTTPStatus.NOT_FOUND, 'Not found')
            if parts[:2] == ['api', 'platform']:
                return self._platform_get(parts[2:], query)
            if parts == ['api', 'auth', 'me']:
                self._tenant_auth('tenant')
                return self._json({'user': user_view(self.user), 'tenant': public_view(self.tenant)})
            if parts == ['api', 'readings', 'schema']:
                self._tenant_auth('tenant', 'gateway')
                return CipHandler._get(self)
            self._tenant_auth('tenant')
            if parts == ['api', 'users']:
                self._require_role('admin')
                return self._json({'users': app.platform.users(self.tenant), 'roles': TENANT_ROLES})
            self._engine()
            return CipHandler._get(self)

        def _tenant_page(self, parts: list[str]):
            tenant = app.platform.tenant_by_url(parts[0]) if parts else None
            if tenant is None:
                return self._not_found_page()
            html = (app.web_dir / 'index.html').read_text(encoding='utf-8')
            boot = json.dumps(public_view(tenant), ensure_ascii=False).replace('</', '<\\/')
            html = html.replace('/*__REFRESH__*/15', str(app.refresh_seconds), 1)
            html = html.replace('/*__REPLAY_REFRESH__*/1', str(app.replay_refresh_seconds), 1)
            html = html.replace('/*__TENANT__*/null', boot, 1)
            return self._page(html.encode('utf-8'))

        def _static(self, rest: list[str]):
            root = STATIC_DIR.resolve()
            target = root.joinpath(*rest).resolve() if rest else root
            if root not in target.parents or not target.is_file() or target.suffix not in STATIC_TYPES:
                return self._error(HTTPStatus.NOT_FOUND, 'Not found')
            body = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', STATIC_TYPES[target.suffix])
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'public, max-age=86400')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            if not self.head_only:
                self.wfile.write(body)

        def _logo(self, tenant: Tenant, slot: str, public: bool):
            data = app.platform.logo_file(tenant, slot)
            if data is None:   # not uploaded (or missing from the database): the Encytics default
                path = STATIC_DIR / DEFAULT_LOGOS[slot].removeprefix('/static/')
                data, ext = path.read_bytes(), path.suffix.lstrip('.')
            else:
                ext = tenant.branding['logos'][slot].rsplit('.', 1)[-1]
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', IMAGE_TYPES.get(ext, 'application/octet-stream'))
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'public, max-age=300' if public else 'private, no-store')
            for key, value in IMAGE_HEADERS.items():
                self.send_header(key, value)
            self.end_headers()
            if not self.head_only:
                self.wfile.write(data)

        # ------------------------------------------------------------ POST / PATCH / DELETE
        def _route_write(self, method: str):
            parts, _ = self._parts()
            if parts == ['api', 'auth', 'login'] and method == 'POST':
                return self._tenant_login()
            if parts == ['api', 'platform', 'login'] and method == 'POST':
                return self._platform_login()
            if parts[:2] == ['api', 'platform']:
                return self._platform_write(method, parts[2:])
            if parts == ['api', 'readings'] and method == 'POST':
                self._tenant_auth('gateway', 'tenant')
                if self.user is not None:
                    raise ApiError(HTTPStatus.FORBIDDEN, 'Readings are pushed with a gateway token')
                self._engine()
                return CipHandler._post(self)
            self._tenant_auth('tenant')
            if parts[:2] == ['api', 'users']:
                self._require_role('admin')
                return self._users_write(method, parts[2:])
            if method != 'POST':
                return self._not_allowed()
            self._require_role(*WRITE_ROLES)
            self._engine()
            return CipHandler._post(self)

        def _tenant_login(self):
            body = self._body()
            url_id, username, password = (str(body.get(k) or '') for k in ('urlId', 'username', 'password'))
            key = ('tenant', url_id, self._client(), username.strip().lower())
            if app.throttle.blocked(key):
                raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, 'Too many attempts; try again in 15 minutes')
            tenant = app.platform.tenant_by_url(url_id)
            row = None
            if tenant is None:
                auth.burn_time(password)
            else:
                self._ctx = request_tenant.set(tenant.schema)
                row = app.platform.tenant_login(tenant, username, password)
            if row is None:
                app.throttle.failed(key)
                raise ApiError(HTTPStatus.UNAUTHORIZED, GENERIC_LOGIN_ERROR)
            app.throttle.succeeded(key)
            token = app.signer.sign({'knd': 'tenant', 'tid': tenant.id, 'sub': str(row['id']), 'rol': row['role'],
                                     'ver': row['token_version']})
            return self._json({'token': token, 'user': user_view(row), 'tenant': public_view(tenant)})

        def _platform_login(self):
            body = self._body()
            username, password = str(body.get('username') or ''), str(body.get('password') or '')
            key = ('platform', self._client(), username.strip().lower())
            if app.throttle.blocked(key):
                raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, 'Too many attempts; try again in 15 minutes')
            row = app.platform.platform_login(username, password)
            if row is None:
                app.throttle.failed(key)
                raise ApiError(HTTPStatus.UNAUTHORIZED, GENERIC_LOGIN_ERROR)
            app.throttle.succeeded(key)
            token = app.signer.sign({'knd': 'platform', 'sub': str(row['id']), 'rol': row['role'],
                                     'ver': row['token_version']})
            return self._json({'token': token, 'user': self._platform_user_view(row)})

        @staticmethod
        def _platform_user_view(row: dict) -> dict:
            return {'id': row['id'], 'username': row['username'], 'displayName': row['display_name'],
                    'role': row['role'], 'roleLabel': 'Tenant Admin'}

        def _users_write(self, method: str, rest: list[str]):
            platform, tenant, actor = app.platform, self.tenant, self.user['id']
            if method == 'POST' and not rest:
                return self._json(platform.create_user(tenant, self._body()), HTTPStatus.CREATED)
            if len(rest) == 1 and method == 'PATCH':
                return self._json(platform.update_user(tenant, actor, rest[0], self._body()))
            if len(rest) == 1 and method == 'DELETE':
                platform.delete_user(tenant, actor, rest[0])
                return self._json({'deleted': True})
            if len(rest) == 2 and method == 'POST' and rest[1] == 'status':
                return self._json(platform.set_user_status(tenant, actor, rest[0], self._body().get('status')))
            if len(rest) == 2 and method == 'POST' and rest[1] == 'password':
                user, generated = platform.reset_password(tenant, rest[0], self._body().get('password'))
                return self._json({'user': user, 'password': generated})
            return self._error(HTTPStatus.NOT_FOUND, 'Not found')

        # ------------------------------------------------------------ platform console API
        def _platform_get(self, rest: list[str], query: dict):
            self._platform_auth()
            platform = app.platform
            if rest == ['me']:
                return self._json({'user': self._platform_user_view(self.platform_user)})
            if rest == ['themes']:
                return self._json({'presets': THEME_PRESETS, 'sidebars': SIDEBARS, 'defaultLogos': DEFAULT_LOGOS,
                                   'slots': [{'id': s, 'label': LOGO_LABELS[s]} for s in LOGO_SLOTS]})
            if rest == ['tenants']:
                return self._json({'tenants': [self._tenant_view(t) for t in platform.tenants()]})
            if len(rest) >= 2 and rest[0] == 'tenants':
                tenant = platform.tenant(rest[1])
                if len(rest) == 2:
                    return self._json(self._tenant_view(tenant))
                if len(rest) == 4 and rest[2] == 'logo' and rest[3] in LOGO_SLOTS:
                    return self._logo(tenant, rest[3], public=False)
                if rest[2:] == ['files']:
                    return self._json({'files': app.data.list_data(tenant.schema)})
            return self._error(HTTPStatus.NOT_FOUND, 'Not found')

        def _tenant_view(self, tenant: Tenant) -> dict:
            return {**app.platform.platform_view(tenant), 'engine': app.engines.state(tenant.id)}

        def _platform_write(self, method: str, rest: list[str]):
            self._platform_auth()
            platform = app.platform
            if rest == ['tenants'] and method == 'POST':
                body = self._body(MAX_UPLOAD_JSON)
                logos = body.pop('logos', None) or {}
                if not isinstance(logos, dict) or any(slot not in LOGO_SLOTS for slot in logos):
                    raise ApiError(HTTPStatus.BAD_REQUEST, f'"logos" keys must be among {", ".join(LOGO_SLOTS)}')
                decoded = {slot: _b64(data, f'logos.{slot}') for slot, data in logos.items() if data}
                from .files import sniff_image
                for slot, data in decoded.items():
                    if sniff_image(data) is None:
                        raise ApiError(HTTPStatus.BAD_REQUEST, f'{LOGO_LABELS[slot]}: must be a PNG, JPEG, WebP, '
                                                               f'ICO or SVG image (SVG without scripts)')
                tenant = platform.create_tenant(body)
                for slot, data in decoded.items():
                    tenant = platform.set_logo(tenant.id, slot, data)
                app.engines.launch(tenant)
                return self._json(self._tenant_view(tenant), HTTPStatus.CREATED)
            if len(rest) < 2 or rest[0] != 'tenants':
                return self._error(HTTPStatus.NOT_FOUND, 'Not found')
            tenant_id, action = rest[1], rest[2:]
            if not action and method == 'PATCH':
                return self._json(self._tenant_view(platform.update_tenant(tenant_id, self._body())))
            if action == ['status'] and method == 'POST':
                tenant = platform.set_status(tenant_id, self._body().get('status'))
                if tenant.active:
                    app.engines.launch(tenant)
                else:
                    app.engines.stop(tenant.id)
                return self._json(self._tenant_view(tenant))
            if action == ['regenerate-url'] and method == 'POST':
                return self._json(self._tenant_view(platform.regenerate_url(tenant_id)))
            if len(action) == 2 and action[0] == 'logos' and method in ('POST', 'DELETE'):
                data = _b64(self._body(MAX_UPLOAD_JSON).get('data')) if method == 'POST' else None
                return self._json(self._tenant_view(platform.set_logo(tenant_id, action[1], data)))
            if action == ['files'] and method == 'POST':
                body = self._body(MAX_UPLOAD_JSON)
                tenant = platform.tenant(tenant_id)
                try:
                    app.data.save_data(tenant.schema, str(body.get('name') or ''), _b64(body.get('data')))
                except ValueError as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from None
                return self._json({'files': app.data.list_data(tenant.schema)})
            if len(action) == 2 and action[0] == 'files' and method == 'DELETE':
                tenant = platform.tenant(tenant_id)
                if not re.match(r'^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,120}$', action[1]):
                    return self._error(HTTPStatus.NOT_FOUND, 'Not found')
                app.data.delete_data(tenant.schema, action[1])
                return self._json({'files': app.data.list_data(tenant.schema)})
            if action == ['reload'] and method == 'POST':
                tenant = platform.tenant(tenant_id)
                if not tenant.active:
                    raise ApiError(HTTPStatus.CONFLICT, 'Enable the tenant first')
                app.engines.launch(tenant)
                return self._json(self._tenant_view(tenant))
            if action == ['gateway-token'] and method == 'POST':
                tenant = platform.tenant(tenant_id)
                token = app.signer.sign({'knd': 'gateway', 'tid': tenant.id, 'ver': tenant.gateway_key},
                                        auth.GATEWAY_SECONDS)
                return self._json({'token': token, 'expiresInDays': auth.GATEWAY_SECONDS // 86400})
            if action == ['gateway-revoke'] and method == 'POST':
                return self._json(self._tenant_view(platform.revoke_gateways(tenant_id)))
            return self._error(HTTPStatus.NOT_FOUND, 'Not found')

        def _json(self, payload, status: int = HTTPStatus.OK, headers: dict | None = None) -> None:
            body = json.dumps(json_safe(payload), ensure_ascii=False, default=str).encode('utf-8')
            self._send(status, body, 'application/json; charset=utf-8', {'X-Content-Type-Options': 'nosniff',
                                                                         **(headers or {})})

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True


def serve(app: App, host: str = '0.0.0.0', port: int = 7000) -> Server:
    return Server((host, port), make_handler(app))
