"""Fixtures: a throwaway PostgreSQL database, a running multi-tenant server and two tenants (alpha, beta).

Run with ``docker compose --profile test run --rm tests``. The tests create ``$TEST_DATABASE`` (default
rinsewise_test) next to the app database, rebuild it from scratch and drop it at the end; app data is untouched.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cip_alerting.tenancy import auth  # noqa: E402
from cip_alerting.tenancy.db import Database, database_url, wait_for_db  # noqa: E402
from cip_alerting.tenancy.engines import Engines  # noqa: E402
from cip_alerting.tenancy.files import FileStore  # noqa: E402
from cip_alerting.tenancy.platform import Platform  # noqa: E402
from cip_alerting.tenancy.server import App, serve  # noqa: E402

SECRET = 'test-secret-0123456789abcdef'
PASSWORD = 'secret123'


def _url_for(dbname: str) -> str:
    base = database_url()
    return base.rsplit('/', 1)[0] + '/' + dbname


@pytest.fixture(scope='session')
def db():
    admin_url = database_url()
    wait_for_db(admin_url)
    name = os.environ.get('TEST_DATABASE', 'rinsewise_test')
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(name)))
        conn.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
    database = Database(_url_for(name))
    database.migrate_platform()
    yield database
    database.close()
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(name)))


@pytest.fixture(scope='session')
def files(tmp_path_factory):
    store = FileStore(tmp_path_factory.mktemp('files'))
    store.wait_ready()
    return store


@pytest.fixture(scope='session')
def platform(db, files):
    p = Platform(db, files)
    p.ensure_platform_admin('tenantadmin', 'demo123', reset=True)
    return p


@pytest.fixture(scope='session')
def engines(db, files):
    e = Engines(db, files)
    yield e
    e.stop_all()


@pytest.fixture(scope='session')
def server(db, files, platform, engines):
    app = App(db, files, platform, engines, auth.Signer(SECRET))
    httpd = serve(app, '127.0.0.1', 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{httpd.server_address[1]}'
    httpd.shutdown()
    httpd.server_close()


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, token: str | None = None, body=None, headers: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            request.add_header('Content-Type', 'application/json')
        if token:
            request.add_header('Authorization', f'Bearer {token}')
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                status, content_type = response.status, response.headers.get('Content-Type', '')
        except urllib.error.HTTPError as err:
            raw, status, content_type = err.read(), err.code, err.headers.get('Content-Type', '')
        payload = json.loads(raw) if 'json' in content_type and raw else raw
        return status, payload

    def get(self, path, token=None, **kw):
        return self.call('GET', path, token, **kw)

    def post(self, path, body=None, token=None, **kw):
        return self.call('POST', path, token, body if body is not None else {}, **kw)

    def login(self, url_id: str, username: str, password: str = PASSWORD) -> str:
        status, body = self.post('/api/auth/login', {'urlId': url_id, 'username': username, 'password': password})
        assert status == 200, body
        return body['token']


@pytest.fixture(scope='session')
def client(server):
    return Client(server)


def _make_tenant(platform, engines, client, name: str, code: str) -> dict:
    tenant = platform.create_tenant({'name': name, 'code': code, 'tagline': f'{name} tagline',
                                     'admin': {'username': 'admin', 'displayName': f'{name} Admin',
                                               'password': PASSWORD}})
    for username, role in (('olivia', 'operator'), ('victor', 'viewer')):
        platform.create_user(tenant, {'username': username, 'displayName': f'{name} {role}', 'role': role,
                                      'password': PASSWORD})
    engines.launch(tenant)
    engines.wait_ready(tenant.id)
    return {'tenant': tenant, 'admin': client.login(tenant.url_id, 'admin'),
            'operator': client.login(tenant.url_id, 'olivia'), 'viewer': client.login(tenant.url_id, 'victor')}


@pytest.fixture(scope='session')
def alpha(platform, engines, client):
    return _make_tenant(platform, engines, client, 'Alpha Foods', 'alpha')


@pytest.fixture(scope='session')
def beta(platform, engines, client):
    return _make_tenant(platform, engines, client, 'Beta Dairy', 'beta')


@pytest.fixture(scope='session')
def platform_token(client):
    status, body = client.post('/api/platform/login', {'username': 'tenantadmin', 'password': 'demo123'})
    assert status == 200, body
    return body['token']
