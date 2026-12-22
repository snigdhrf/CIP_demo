"""Tenants, their branding and theme, tenant users and platform users.

Roles
-----
- Platform: ``tenant_admin`` ("Tenant Admin", signs in at /platform). Onboards tenants, edits branding and theme,
  disables tenants, regenerates sign-in URL ids, uploads a tenant's CIP data files.
- Tenant: ``admin`` ("Tenant Admin": the only tenant role that manages users), ``operator`` (acknowledges alerts,
  sets water targets) and ``viewer`` (read-only).
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import string
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import auth
from .db import CODE, Database, schema_for
from .datastore import DataStore
from .files import legacy_folder

logger = logging.getLogger(__name__)

URL_ID = re.compile(r'^[a-z0-9]{12}$')
URL_ALPHABET = string.ascii_lowercase + string.digits
RESERVED_IDS = frozenset({'platform', 'api', 'login', 'static', 'healthz', 'favicon.ico', 'index.html'})
LOGO_SLOTS = ('main', 'dark', 'icon', 'signin', 'report')
LOGO_LABELS = {'main': 'Main logo (light background)', 'dark': 'Logo for dark background / sidebar',
               'icon': 'Small icon / favicon', 'signin': 'Sign-in page logo', 'report': 'Report / PDF logo'}
TENANT_ROLES = {'admin': 'Tenant Admin', 'operator': 'Operator', 'viewer': 'Viewer'}
WRITE_ROLES = ('admin', 'operator')
SIDEBARS = ('dark', 'light', 'brand')
HEX = re.compile(r'^#[0-9a-fA-F]{6}$')
USERNAME = re.compile(r'^[a-z0-9][a-z0-9._@-]{1,63}$')
MAX_TEXT = 140

# Encytics defaults: anything a tenant does not set falls back to these.
DEFAULT_THEME = {'preset': 'encytics', 'primary': '#2F62DB', 'sidebar': 'dark'}
DEFAULT_BRANDING = {'tagline': 'CIP intelligence for food & beverage plants',
                    'headline': 'Every clean, checked as it happens.'}
DEFAULT_LOGOS = {'main': '/static/brand/encytics-logo.png', 'dark': '/static/brand/encytics-logo-white.png',
                 'icon': '/static/brand/encytics-icon.png', 'signin': '/static/brand/encytics-logo.png',
                 'report': '/static/brand/encytics-logo.png'}
THEME_PRESETS = [
    {'id': 'encytics', 'label': 'Encytics', 'primary': '#2F62DB', 'sidebar': 'dark'},
    {'id': 'ocean', 'label': 'Ocean', 'primary': '#0E7C86', 'sidebar': 'dark'},
    {'id': 'forest', 'label': 'Forest', 'primary': '#15803D', 'sidebar': 'dark'},
    {'id': 'indigo', 'label': 'Indigo', 'primary': '#4F46E5', 'sidebar': 'brand'},
    {'id': 'plum', 'label': 'Plum', 'primary': '#7E22CE', 'sidebar': 'dark'},
    {'id': 'crimson', 'label': 'Crimson', 'primary': '#BE123C', 'sidebar': 'light'},
    {'id': 'amber', 'label': 'Amber', 'primary': '#B45309', 'sidebar': 'light'},
    {'id': 'graphite', 'label': 'Graphite', 'primary': '#374151', 'sidebar': 'light'},
]
PRESET_IDS = {p['id'] for p in THEME_PRESETS}

SEED_DIR = Path(__file__).resolve().parents[2] / 'seed'
RULES_DIR = Path(__file__).resolve().parents[2] / 'rules'


class PlatformError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def bad(message: str) -> PlatformError:
    return PlatformError(400, message)


def not_found() -> PlatformError:
    return PlatformError(404, 'Not found')


@dataclass(frozen=True)
class Tenant:
    id: str
    code: str
    name: str
    url_id: str
    branding: dict
    theme: dict
    status: str
    seeded: bool
    gateway_key: int

    @property
    def schema(self) -> str:
        return schema_for(self.code)

    @property
    def active(self) -> bool:
        return self.status == 'active'

    @classmethod
    def from_row(cls, row: dict) -> 'Tenant':
        return cls(id=str(row['id']), code=row['code'], name=row['name'], url_id=row['url_id'],
                   branding=row['branding'] or {}, theme=row['theme'] or {}, status=row['status'],
                   seeded=row['seeded'], gateway_key=row['gateway_key'])


def new_url_id() -> str:
    while True:
        value = ''.join(secrets.choice(URL_ALPHABET) for _ in range(12))
        if value not in RESERVED_IDS and not value.isdigit():
            return value


def clean_text(value, field: str, limit: int = MAX_TEXT, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise bad(f'"{field}" is required')
        return None
    if not isinstance(value, str):
        raise bad(f'"{field}" must be text')
    value = ' '.join(value.split())
    if required and not value:
        raise bad(f'"{field}" is required')
    if len(value) > limit:
        raise bad(f'"{field}" must be at most {limit} characters')
    return value


def clean_theme(theme) -> dict:
    if theme is None:
        return dict(DEFAULT_THEME)
    if not isinstance(theme, dict):
        raise bad('"theme" must be an object')
    preset = theme.get('preset') or 'custom'
    if preset != 'custom' and preset not in PRESET_IDS:
        raise bad(f'Unknown theme preset {preset!r}')
    primary = theme.get('primary') or next((p['primary'] for p in THEME_PRESETS if p['id'] == preset), None)
    if not isinstance(primary, str) or not HEX.match(primary):
        raise bad('"theme.primary" must be a colour like #2F62DB')
    sidebar = theme.get('sidebar') or 'dark'
    if sidebar not in SIDEBARS:
        raise bad(f'"theme.sidebar" must be one of {", ".join(SIDEBARS)}')
    return {'preset': preset, 'primary': primary.upper(), 'sidebar': sidebar}


def resolved_theme(tenant: Tenant) -> dict:
    return {**DEFAULT_THEME, **{k: v for k, v in (tenant.theme or {}).items() if v}}


def logo_urls(tenant: Tenant, base: str) -> dict:
    """URL of each logo slot: the tenant's upload, else the Encytics default. ``base`` is the logo route."""
    logos = (tenant.branding or {}).get('logos') or {}
    out = {}
    for slot in LOGO_SLOTS:
        name = logos.get(slot)
        out[slot] = {'url': f'{base}/{slot}?v={Path(name).stem.rsplit("-", 1)[-1]}' if name else DEFAULT_LOGOS[slot],
                     'custom': bool(name)}
    return out


def public_view(tenant: Tenant) -> dict:
    """What the sign-in page needs before login (branding only; no ids, codes or data)."""
    branding = tenant.branding or {}
    return {'name': tenant.name, 'urlId': tenant.url_id,
            'tagline': branding.get('tagline') or DEFAULT_BRANDING['tagline'],
            'headline': branding.get('headline') or DEFAULT_BRANDING['headline'],
            'theme': resolved_theme(tenant),
            'logos': logo_urls(tenant, f'/api/public/tenants/{tenant.url_id}/logo')}


def user_view(row: dict) -> dict:
    return {'id': row['id'], 'username': row['username'], 'displayName': row['display_name'],
            'email': row.get('email'), 'role': row['role'], 'roleLabel': TENANT_ROLES.get(row['role'], row['role']),
            'status': row['status'], 'createdAt': _iso(row['created_at']), 'lastLoginAt': _iso(row['last_login_at'])}


def _iso(value):
    return value.isoformat(timespec='seconds') if value is not None else None


class Platform:
    def __init__(self, db: Database, data: DataStore):
        self.db, self.data = db, data

    # ------------------------------------------------------------ tenants
    def tenants(self) -> list[Tenant]:
        with self.db.platform_tx() as conn:
            return [Tenant.from_row(r) for r in conn.execute('SELECT * FROM tenants ORDER BY name')]

    def tenant(self, tenant_id: str) -> Tenant:
        try:
            uuid.UUID(str(tenant_id))
        except ValueError:
            raise not_found() from None
        with self.db.platform_tx() as conn:
            row = conn.execute('SELECT * FROM tenants WHERE id = %s', (tenant_id,)).fetchone()
        if row is None:
            raise not_found()
        return Tenant.from_row(row)

    def tenant_by_url(self, url_id: str) -> Tenant | None:
        """The active tenant with this sign-in id, else None (unknown, reserved and disabled look the same)."""
        if not URL_ID.match(url_id or '') or url_id in RESERVED_IDS:
            return None
        with self.db.platform_tx() as conn:
            row = conn.execute("SELECT * FROM tenants WHERE url_id = %s AND status = 'active'", (url_id,)).fetchone()
        return Tenant.from_row(row) if row else None

    def _update(self, tenant_id: str, **columns) -> Tenant:
        sets = ', '.join(f'{k} = %s' for k in columns) + ', updated_at = now()'
        values = [json.dumps(v) if k in ('branding', 'theme') else v for k, v in columns.items()]
        with self.db.platform_tx() as conn:
            row = conn.execute(f'UPDATE tenants SET {sets} WHERE id = %s RETURNING *', (*values, tenant_id)).fetchone()
        if row is None:
            raise not_found()
        return Tenant.from_row(row)

    def create_tenant(self, body: dict, *, seeded: bool = False, url_id: str | None = None) -> Tenant:
        name = clean_text(body.get('name'), 'name', 80, required=True)
        code = (body.get('code') or re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_'))[:30]
        if code and not code[0].isalpha():
            code = 't' + code[:29]
        if not CODE.match(code):
            raise bad('"code" must be 2-30 lower-case letters, digits or _, starting with a letter')
        admin = body.get('admin') or {}
        if not seeded:
            if not isinstance(admin, dict):
                raise bad('"admin" must be an object')
            self._check_new_user(admin, role='admin')
        branding = {'tagline': clean_text(body.get('tagline'), 'tagline'),
                    'headline': clean_text(body.get('headline'), 'headline'), 'logos': {}}
        theme = clean_theme(body.get('theme'))
        tenant_id = str(uuid.uuid4())
        url_id = url_id or new_url_id()
        with self.db.platform_tx() as conn:
            if conn.execute('SELECT 1 AS x FROM tenants WHERE code = %s', (code,)).fetchone():
                raise PlatformError(409, f'A tenant with code {code!r} already exists')
            conn.execute('INSERT INTO tenants (id, code, name, url_id, branding, theme, seeded) '
                         'VALUES (%s,%s,%s,%s,%s,%s,%s)',
                         (tenant_id, code, name, url_id, json.dumps(branding), json.dumps(theme), seeded))
        schema = schema_for(code)
        try:
            self.db.migrate_tenant(schema)
            self.data.ensure_rules(schema, RULES_DIR / 'proposed_tact_rules.json')
            if not seeded:
                self.create_user(self.tenant(tenant_id), {**admin, 'role': 'admin'})
        except Exception:
            with self.db.platform_tx() as conn:   # no half-created tenant left behind
                conn.execute('DELETE FROM tenants WHERE id = %s', (tenant_id,))
            self.db.drop_tenant_schema(schema)
            raise
        logger.info('Tenant %s (%s) created in schema %s', name, tenant_id, schema)
        return self.tenant(tenant_id)

    def update_tenant(self, tenant_id: str, body: dict) -> Tenant:
        tenant = self.tenant(tenant_id)
        columns = {}
        if 'name' in body:
            columns['name'] = clean_text(body['name'], 'name', 80, required=True)
        branding = dict(tenant.branding)
        for field in ('tagline', 'headline'):
            if field in body:
                branding[field] = clean_text(body[field], field)
        if branding != tenant.branding:
            columns['branding'] = branding
        if 'theme' in body:
            columns['theme'] = clean_theme(body['theme'])
        return self._update(tenant_id, **columns) if columns else tenant

    def set_status(self, tenant_id: str, status: str) -> Tenant:
        if status not in ('active', 'disabled'):
            raise bad('"status" must be active or disabled')
        return self._update(tenant_id, status=status)

    def regenerate_url(self, tenant_id: str) -> Tenant:
        return self._update(tenant_id, url_id=new_url_id())

    def revoke_gateways(self, tenant_id: str) -> Tenant:
        tenant = self.tenant(tenant_id)
        return self._update(tenant_id, gateway_key=tenant.gateway_key + 1)

    def set_logo(self, tenant_id: str, slot: str, data: bytes | None) -> Tenant:
        if slot not in LOGO_SLOTS:
            raise not_found()
        tenant = self.tenant(tenant_id)
        branding = dict(tenant.branding)
        logos = dict(branding.get('logos') or {})
        old = logos.get(slot)
        if data is None:
            logos.pop(slot, None)
        else:
            try:
                logos[slot] = self.data.save_logo(tenant.schema, slot, data)
            except ValueError as exc:
                raise bad(str(exc)) from None
        branding['logos'] = logos
        updated = self._update(tenant_id, branding=branding)
        if old and old != logos.get(slot):
            self.data.delete_asset(tenant.schema, old)
        return updated

    def logo_file(self, tenant: Tenant, slot: str) -> bytes | None:
        name = ((tenant.branding or {}).get('logos') or {}).get(slot)
        return self.data.read_asset(tenant.schema, name) if name else None

    def platform_view(self, tenant: Tenant) -> dict:
        view = public_view(tenant)
        view.update({'id': tenant.id, 'code': tenant.code, 'schema': tenant.schema, 'status': tenant.status,
                     'seeded': tenant.seeded, 'branding': {'tagline': tenant.branding.get('tagline'),
                                                           'headline': tenant.branding.get('headline')},
                     'themeSetting': tenant.theme,
                     'logos': logo_urls(tenant, f'/api/platform/tenants/{tenant.id}/logo')})
        try:
            with self.db.tenant_tx(tenant.schema) as conn:
                counts = conn.execute("SELECT count(*) AS users, count(*) FILTER (WHERE role = 'admin' "
                                      "AND status = 'active') AS admins FROM users").fetchone()
            view.update({'userCount': counts['users'], 'adminCount': counts['admins']})
        except Exception:
            logger.exception('Could not count users of %s', tenant.schema)
        return view

    # ------------------------------------------------------------ tenant users
    def _check_new_user(self, body: dict, role: str | None = None) -> None:
        username = (body.get('username') or '').strip().lower()
        if not USERNAME.match(username):
            raise bad('"username" must be 2-64 characters: lower-case letters, digits, . _ @ -')
        clean_text(body.get('displayName'), 'displayName', 80, required=True)
        password = body.get('password')
        if not isinstance(password, str) or len(password) < auth.MIN_PASSWORD:
            raise bad(f'"password" must be at least {auth.MIN_PASSWORD} characters')
        if (role or body.get('role')) not in TENANT_ROLES:
            raise bad(f'"role" must be one of {", ".join(TENANT_ROLES)}')

    def users(self, tenant: Tenant) -> list[dict]:
        with self.db.tenant_tx(tenant.schema) as conn:
            return [user_view(r) for r in conn.execute('SELECT * FROM users ORDER BY display_name, username')]

    def user_row(self, tenant: Tenant, user_id) -> dict | None:
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return None
        with self.db.tenant_tx(tenant.schema) as conn:
            return conn.execute('SELECT * FROM users WHERE id = %s', (user_id,)).fetchone()

    def create_user(self, tenant: Tenant, body: dict) -> dict:
        self._check_new_user(body)
        email = clean_text(body.get('email'), 'email', 120)
        with self.db.tenant_tx(tenant.schema) as conn:
            username = body['username'].strip().lower()
            if conn.execute('SELECT 1 AS x FROM users WHERE username = %s', (username,)).fetchone():
                raise PlatformError(409, f'User {username!r} already exists')
            row = conn.execute('INSERT INTO users (username, display_name, email, role, password_hash) '
                               'VALUES (%s,%s,%s,%s,%s) RETURNING *',
                               (username, clean_text(body['displayName'], 'displayName', 80), email or None,
                                body['role'], auth.hash_password(body['password']))).fetchone()
        return user_view(row)

    def _admins_left(self, conn, excluding: int) -> int:
        return conn.execute("SELECT count(*) AS n FROM users WHERE role = 'admin' AND status = 'active' "
                            "AND id <> %s", (excluding,)).fetchone()['n']

    def update_user(self, tenant: Tenant, actor_id: int, user_id, body: dict) -> dict:
        row = self.user_row(tenant, user_id)
        if row is None:
            raise not_found()
        sets, values = [], []
        if 'displayName' in body:
            sets.append('display_name = %s')
            values.append(clean_text(body['displayName'], 'displayName', 80, required=True))
        if 'email' in body:
            sets.append('email = %s')
            values.append(clean_text(body['email'], 'email', 120) or None)
        if 'role' in body:
            if body['role'] not in TENANT_ROLES:
                raise bad(f'"role" must be one of {", ".join(TENANT_ROLES)}')
            if row['id'] == actor_id and body['role'] != 'admin':
                raise bad('You cannot remove your own Tenant Admin role')
            sets.append('role = %s')
            values.append(body['role'])
        if not sets:
            return user_view(row)
        with self.db.tenant_tx(tenant.schema) as conn:
            if row['role'] == 'admin' and body.get('role', 'admin') != 'admin' and not self._admins_left(conn, row['id']):
                raise bad('A tenant needs at least one active Tenant Admin')
            row = conn.execute(f'UPDATE users SET {", ".join(sets)}, updated_at = now(), '
                               f'token_version = token_version + {1 if "role" in body else 0} '
                               f'WHERE id = %s RETURNING *', (*values, row['id'])).fetchone()
        return user_view(row)

    def set_user_status(self, tenant: Tenant, actor_id: int, user_id, status: str) -> dict:
        if status not in ('active', 'disabled'):
            raise bad('"status" must be active or disabled')
        row = self.user_row(tenant, user_id)
        if row is None:
            raise not_found()
        if row['id'] == actor_id and status != 'active':
            raise bad('You cannot disable your own account')
        with self.db.tenant_tx(tenant.schema) as conn:
            if row['role'] == 'admin' and status != 'active' and not self._admins_left(conn, row['id']):
                raise bad('A tenant needs at least one active Tenant Admin')
            row = conn.execute('UPDATE users SET status = %s, updated_at = now(), token_version = token_version + 1 '
                               'WHERE id = %s RETURNING *', (status, row['id'])).fetchone()
        return user_view(row)

    def delete_user(self, tenant: Tenant, actor_id: int, user_id) -> None:
        row = self.user_row(tenant, user_id)
        if row is None:
            raise not_found()
        if row['id'] == actor_id:
            raise bad('You cannot delete your own account')
        with self.db.tenant_tx(tenant.schema) as conn:
            if row['role'] == 'admin' and row['status'] == 'active' and not self._admins_left(conn, row['id']):
                raise bad('A tenant needs at least one active Tenant Admin')
            conn.execute('DELETE FROM users WHERE id = %s', (row['id'],))

    def reset_password(self, tenant: Tenant, user_id, password: str | None) -> tuple[dict, str | None]:
        """Set a new password (or generate one, returned once). Signs the user out everywhere."""
        row = self.user_row(tenant, user_id)
        if row is None:
            raise not_found()
        generated = None
        if password is None:
            generated = password = secrets.token_urlsafe(9)
        if not isinstance(password, str) or len(password) < auth.MIN_PASSWORD:
            raise bad(f'"password" must be at least {auth.MIN_PASSWORD} characters')
        with self.db.tenant_tx(tenant.schema) as conn:
            row = conn.execute('UPDATE users SET password_hash = %s, token_version = token_version + 1, '
                               'updated_at = now() WHERE id = %s RETURNING *',
                               (auth.hash_password(password), row['id'])).fetchone()
        return user_view(row), generated

    def tenant_login(self, tenant: Tenant, username: str, password: str) -> dict | None:
        with self.db.tenant_tx(tenant.schema) as conn:
            row = conn.execute("SELECT * FROM users WHERE username = %s AND status = 'active'",
                               ((username or '').strip().lower(),)).fetchone()
            if row is None:
                auth.burn_time(password or '')
                return None
            if not auth.check_password(password or '', row['password_hash']):
                return None
            conn.execute('UPDATE users SET last_login_at = now() WHERE id = %s', (row['id'],))
        return row

    # ------------------------------------------------------------ platform users
    def platform_user(self, user_id) -> dict | None:
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return None
        with self.db.platform_tx() as conn:
            return conn.execute('SELECT * FROM platform_users WHERE id = %s', (user_id,)).fetchone()

    def platform_login(self, username: str, password: str) -> dict | None:
        with self.db.platform_tx() as conn:
            row = conn.execute("SELECT * FROM platform_users WHERE username = %s AND status = 'active'",
                               ((username or '').strip().lower(),)).fetchone()
            if row is None:
                auth.burn_time(password or '')
                return None
            if not auth.check_password(password or '', row['password_hash']):
                return None
            conn.execute('UPDATE platform_users SET last_login_at = now() WHERE id = %s', (row['id'],))
        return row

    def ensure_platform_admin(self, username: str, password: str, reset: bool) -> None:
        """Create the seeded platform Tenant Admin; with ``reset`` also make its password match ``password``."""
        with self.db.platform_tx() as conn:
            row = conn.execute('SELECT * FROM platform_users WHERE username = %s', (username,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO platform_users (username, display_name, role, password_hash) "
                             "VALUES (%s, 'Tenant Admin', 'tenant_admin', %s)", (username, auth.hash_password(password)))
                logger.info('Created platform user %s', username)
            elif reset and not auth.check_password(password, row['password_hash']):
                conn.execute('UPDATE platform_users SET password_hash = %s, token_version = token_version + 1 '
                             'WHERE id = %s', (auth.hash_password(password), row['id']))
                logger.info('Platform user %s: password set from PLATFORM_ADMIN_PASSWORD', username)

    # ------------------------------------------------------------ demo tenant
    def seed_demo(self, *, url_id: str | None, admin_password: str, data_source: Path | None) -> Tenant:
        """The pre-onboarded Rinsewise tenant: created once, its branding and data restored on every start."""
        if url_id and (not URL_ID.match(url_id) or url_id in RESERVED_IDS):
            raise ValueError('DEMO_TENANT_ID must be 12 lower-case letters or digits')
        with self.db.platform_tx() as conn:
            row = conn.execute("SELECT * FROM tenants WHERE code = 'rinsewise'").fetchone()
        if row is None:
            tenant = self.create_tenant({'name': 'Rinsewise', 'code': 'rinsewise',
                                         'tagline': 'CIP intelligence for food & beverage plants',
                                         'headline': 'Every clean, checked as it happens.',
                                         'theme': {'preset': 'encytics', 'primary': '#2F62DB', 'sidebar': 'dark'}},
                                        seeded=True, url_id=url_id)
            self.create_user(tenant, {'username': 'admin', 'displayName': 'Demo Admin', 'role': 'admin',
                                      'password': admin_password})
            logger.info('Seeded demo tenant Rinsewise at /%s/login', tenant.url_id)
        else:
            tenant = Tenant.from_row(row)
            self.db.migrate_tenant(tenant.schema)
            if url_id and tenant.url_id != url_id:
                tenant = self._update(tenant.id, url_id=url_id)
        return self.restore_seeded(tenant, data_source)

    def restore_seeded(self, tenant: Tenant, data_source: Path | None) -> Tenant:
        """Put back any missing seeded branding (logos, texts) and demo data (imported into the tenant's tables)."""
        seed = SEED_DIR / 'rinsewise'
        sources = {'main': 'logo.svg', 'dark': 'logo-dark.svg', 'icon': 'icon.svg', 'signin': 'logo.svg',
                   'report': 'logo.svg'}
        branding = dict(tenant.branding)
        logos = dict(branding.get('logos') or {})
        changed = False
        for slot, source in sources.items():
            name = logos.get(slot)
            if name and self.data.has_asset(tenant.schema, name):
                continue
            logos[slot] = f'branding/{slot}-seed{slot}.svg'
            self.data.put_asset(tenant.schema, logos[slot], (seed / source).read_bytes())
            changed = True
        for field in ('tagline', 'headline'):
            if not branding.get(field):
                branding[field] = DEFAULT_BRANDING[field]
                changed = True
        if changed:
            branding['logos'] = logos
            tenant = self._update(tenant.id, branding=branding)
            logger.info('Restored seeded branding of %s', tenant.name)
        if data_source:
            for name in self.data.import_folder(tenant.schema, Path(data_source)):
                logger.info('Demo data: imported %s', name)
        aliases = RULES_DIR / 'object_aliases.json'
        if aliases.exists() and not self.data.has_data(tenant.schema, aliases.name):
            self.data.save_data(tenant.schema, aliases.name, aliases.read_bytes())
        return tenant

    def import_legacy_files(self, tenant: Tenant) -> None:
        """Move a tenant's data and logos from the file store of earlier versions (FILES_ROOT) into its tables.
        Only what the tables do not have yet is imported, so this is safe to run on every start."""
        folder = legacy_folder(tenant.schema, 'data')
        if folder is not None:
            for name in self.data.import_folder(tenant.schema, folder):
                logger.info('%s: moved %s from the file store into the database', tenant.schema, name)
        branding = legacy_folder(tenant.schema, 'branding')
        if branding is None:
            return
        for slot, name in ((tenant.branding or {}).get('logos') or {}).items():
            path = branding / name.removeprefix('branding/')
            if path.parent == branding and path.is_file() and not path.is_symlink() \
                    and not self.data.has_asset(tenant.schema, name):
                self.data.put_asset(tenant.schema, name, path.read_bytes())
                logger.info('%s: moved logo %s from the file store into the database', tenant.schema, name)
