"""Tenant isolation and role boundaries.

A token for tenant A must never read or write tenant B's data (database schema: CIP tables, imported data, logos), whatever the URL or
headers say; platform and tenant roles must not cross over.
"""
from __future__ import annotations

import base64
import json
from datetime import datetime

import psycopg
import pytest

from cip_alerting.tenancy import auth
from cip_alerting.tenancy.db import IsolationError, request_tenant
from cip_alerting.config import Settings
from cip_alerting.tenancy.pgstore import PgStore

from .conftest import PASSWORD, SECRET

PNG = base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'\x00' * 64).decode()
SVG_A = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"><title>alpha-only-logo</title></svg>').decode()


def _reading(obj: str = 'C11T01-Raw Milk Silo 1') -> dict:
    return {'Date Time': datetime.now().replace(microsecond=0).isoformat(), 'Line': 'CIP-1', 'Object': obj,
            'Activity': 'Pre Rinse', 'Step': 'Circulation', 'Time In Seconds': 60}


# ------------------------------------------------------------------ database layout
def test_each_tenant_has_its_own_schema_and_public_holds_only_platform_tables(db, alpha, beta):
    with db.pool.connection() as conn:
        schemas = {r['schema_name'] for r in conn.execute("SELECT schema_name FROM information_schema.schemata")}
        public = {r['table_name'] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
        alpha_tables = {r['table_name'] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 't_alpha'")}
    assert {'t_alpha', 't_beta'} <= schemas
    assert public == {'tenants', 'platform_users'}
    assert {'alerts', 'audit_log', 'runs', 'targets', 'users', 'meta'} <= alpha_tables


def test_tenant_transaction_sees_only_its_schema(db, alpha):
    with db.tenant_tx('t_alpha') as conn:
        assert conn.execute('SELECT current_schemas(false) AS s').fetchone()['s'] == ['t_alpha']
        with pytest.raises(psycopg.errors.UndefinedTable):
            conn.execute('SELECT * FROM platform_users')
    # the search_path does not leak into the next use of the pooled connection
    with db.pool.connection() as conn:
        assert 't_alpha' not in conn.execute('SHOW search_path').fetchone()['search_path']


def test_request_for_one_tenant_cannot_open_another_schema_or_data(db, data, alpha, beta):
    marker = request_tenant.set('t_beta')
    try:
        with pytest.raises(IsolationError):
            with db.tenant_tx('t_alpha'):
                pass
        with pytest.raises(IsolationError):
            PgStore(db, 't_alpha').targets()
        with pytest.raises(IsolationError):
            data.list_data('t_alpha')
        with pytest.raises(IsolationError):
            data.read_asset('t_alpha', 'branding/main-x.svg')
        with pytest.raises(IsolationError):
            data.source('t_alpha', Settings()).site()
        data.list_data('t_beta')   # its own data is fine
    finally:
        request_tenant.reset(marker)


@pytest.mark.parametrize('name', ['../t_beta/data/x', 'data/../../t_beta/data/site.json', 'branding/..',
                                  '/etc/passwd', 'branding/sub/x.svg', 'other/x.png'])
def test_asset_names_are_checked(data, alpha, name):
    with pytest.raises(ValueError):
        data.put_asset('t_alpha', name, b'<svg/>')


# ------------------------------------------------------------------ data isolation through the API
def test_tenant_token_reads_and_writes_only_its_own_data(client, alpha, beta):
    status, body = client.post('/api/targets', {'drained': 4321}, alpha['operator'])
    assert status == 200, body
    assert client.get('/api/targets', alpha['admin'])[1]['drained']['value'] == 4321
    assert client.get('/api/targets', beta['admin'])[1]['drained'] is None
    alpha_events = [e['event'] for e in client.get('/api/audit', alpha['admin'])[1]['entries']]
    beta_events = [e['event'] for e in client.get('/api/audit', beta['admin'])[1]['entries']]
    assert 'target_changed' in alpha_events and 'target_changed' not in beta_events


def test_url_and_headers_cannot_switch_the_tenant(client, alpha, beta):
    client.post('/api/targets', {'consumed': 777}, beta['operator'])
    beta_id, beta_url = beta['tenant'].id, beta['tenant'].url_id
    for path in (f'/api/targets?tenant={beta_id}', f'/api/targets?tid={beta_id}', f'/api/targets?urlId={beta_url}'):
        status, body = client.get(path, alpha['admin'], headers={'X-Tenant': beta_id, 'X-Tenant-Id': beta_id})
        assert status == 200
        assert body['consumed'] is None, 'alpha token must only ever see alpha targets'


def test_recorded_actor_comes_from_the_token_not_the_body(client, alpha):
    status, body = client.post('/api/targets', {'drained': 1234, 'by': 'Mallory'}, alpha['operator'])
    assert status == 200 and body['drained']['updatedBy'] == 'Alpha Foods operator'


def test_forged_and_tampered_tokens_are_rejected(client, alpha, beta):
    forged = auth.Signer('another-secret-0123456789').sign({'knd': 'tenant', 'tid': beta['tenant'].id, 'sub': '1',
                                                            'rol': 'admin', 'ver': 1})
    assert client.get('/api/targets', forged)[0] == 401
    head, payload, mac = alpha['admin'].split('.')
    claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    claims['tid'] = beta['tenant'].id
    swapped = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b'=').decode()
    assert client.get('/api/targets', f'{head}.{swapped}.{mac}')[0] == 401
    none_head = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b'=').decode()
    assert client.get('/api/targets', f'{none_head}.{payload}.')[0] == 401
    assert client.get('/api/targets')[0] == 401


def test_a_valid_signature_for_another_tenant_still_needs_a_user_there(client, alpha, beta):
    # alpha's admin id with beta's tenant id, correctly signed: beta has a user with that id but a different
    # token version is not enough on its own; the id must belong to an active user of beta with this version.
    signer = auth.Signer(SECRET)
    token = signer.sign({'knd': 'tenant', 'tid': beta['tenant'].id, 'sub': '999999', 'rol': 'admin', 'ver': 1})
    assert client.get('/api/targets', token)[0] == 401


def test_user_management_is_scoped_to_the_token_tenant(client, alpha, beta, platform):
    beta_users = {u['username']: u for u in client.get('/api/users', beta['admin'])[1]['users']}
    target_id = beta_users['victor']['id']
    # alpha's admin edits "user <id>": that id is resolved in alpha's schema only
    client.call('PATCH', f'/api/users/{target_id}', alpha['admin'], {'displayName': 'Renamed by alpha'})
    beta_after = {u['username']: u for u in client.get('/api/users', beta['admin'])[1]['users']}
    assert beta_after['victor']['displayName'] == beta_users['victor']['displayName']
    client.call('PATCH', f'/api/users/{target_id}', alpha['admin'], {'displayName': 'Alpha Foods viewer'})
    # a user that exists only in beta cannot sign in through alpha's page
    assert client.post('/api/users', {'username': 'bea', 'displayName': 'Bea', 'role': 'viewer',
                                      'password': PASSWORD}, beta['admin'])[0] == 201
    assert client.post('/api/auth/login', {'urlId': alpha['tenant'].url_id, 'username': 'bea',
                                           'password': PASSWORD})[0] == 401
    assert client.post('/api/auth/login', {'urlId': beta['tenant'].url_id, 'username': 'bea',
                                           'password': PASSWORD})[0] == 200


def test_files_and_logos_are_per_tenant(client, alpha, beta, platform_token, db):
    status, view = client.post(f'/api/platform/tenants/{alpha["tenant"].id}/logos/main', {'data': SVG_A},
                               platform_token)
    assert status == 200, view
    alpha_logo = client.get(f'/api/public/tenants/{alpha["tenant"].url_id}/logo/main')[1]
    beta_logo = client.get(f'/api/public/tenants/{beta["tenant"].url_id}/logo/main')[1]
    assert b'alpha-only-logo' in alpha_logo and b'alpha-only-logo' not in beta_logo
    for schema, expected in (('t_alpha', True), ('t_beta', False)):
        with db.tenant_tx(schema) as conn:
            stored = [bytes(r['data']) for r in conn.execute('SELECT data FROM branding_assets')]
        assert any(b'alpha-only-logo' in d for d in stored) is expected
    # data files: an upload for alpha is not visible to beta
    status, _ = client.post(f'/api/platform/tenants/{alpha["tenant"].id}/files',
                            {'name': 'site.json', 'data': base64.b64encode(b'{"plant": "Alpha plant"}').decode()},
                            platform_token)
    assert status == 200
    beta_files = client.get(f'/api/platform/tenants/{beta["tenant"].id}/files', platform_token)[1]['files']
    assert 'site.json' not in [f['name'] for f in beta_files]
    with db.tenant_tx('t_alpha') as conn:
        assert conn.execute("SELECT value FROM site_settings WHERE key = 'plant'").fetchone()['value'] == 'Alpha plant'
    with db.tenant_tx('t_beta') as conn:
        assert conn.execute('SELECT count(*) AS n FROM site_settings').fetchone()['n'] == 0


def test_svg_with_script_is_refused(client, alpha, platform_token):
    evil = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>').decode()
    status, _ = client.post(f'/api/platform/tenants/{alpha["tenant"].id}/logos/icon', {'data': evil}, platform_token)
    assert status == 400


# ------------------------------------------------------------------ sign-in URLs
def test_unknown_reserved_and_disabled_ids_look_identical(client, alpha, beta, platform_token, engines):
    unknown = client.get('/zzzzzzzzzzzz/login')
    reserved = [client.get(f'/{name}/login') for name in ('api', 'login')]
    bad_format = client.get('/Alpha-Foods/login')
    assert unknown[0] == 404 and all(r == unknown for r in reserved) and bad_format == unknown
    assert client.get('/api/public/tenants/zzzzzzzzzzzz')[0] == 404
    status, _ = client.post(f'/api/platform/tenants/{beta["tenant"].id}/status', {'status': 'disabled'},
                            platform_token)
    assert status == 200
    try:
        assert client.get(f'/{beta["tenant"].url_id}/login') == unknown
        assert client.get(f'/api/public/tenants/{beta["tenant"].url_id}') == \
            client.get('/api/public/tenants/zzzzzzzzzzzz')
        assert client.get('/api/targets', beta['admin'])[0] == 401   # tokens of a disabled tenant stop working
        assert client.post('/api/auth/login', {'urlId': beta['tenant'].url_id, 'username': 'admin',
                                               'password': PASSWORD})[0] == 401
    finally:
        client.post(f'/api/platform/tenants/{beta["tenant"].id}/status', {'status': 'active'}, platform_token)
        engines.wait_ready(beta['tenant'].id)
    assert client.get(f'/{beta["tenant"].url_id}/login')[0] == 200


def test_tenant_page_never_contains_the_company_name_in_the_url(alpha):
    assert alpha['tenant'].url_id.isalnum() and len(alpha['tenant'].url_id) == 12
    assert 'alpha' not in alpha['tenant'].url_id


def test_regenerating_the_url_id_retires_the_old_link(client, platform, alpha, platform_token):
    old = platform.tenant(alpha['tenant'].id).url_id
    status, view = client.post(f'/api/platform/tenants/{alpha["tenant"].id}/regenerate-url', {}, platform_token)
    assert status == 200 and view['urlId'] != old
    assert client.get(f'/{old}/login')[0] == 404
    assert client.get(f'/{view["urlId"]}/login')[0] == 200
    assert client.post('/api/auth/login', {'urlId': view['urlId'], 'username': 'admin',
                                           'password': PASSWORD})[0] == 200
    alpha['tenant'] = platform.tenant(alpha['tenant'].id)   # later tests sign in through the new link


# ------------------------------------------------------------------ role boundaries
def test_platform_token_cannot_read_tenant_data(client, platform_token, alpha):
    for path in ('/api/overview', '/api/targets', '/api/users', '/api/auth/me', '/api/audit'):
        assert client.get(path, platform_token)[0] == 401, path
    assert client.post('/api/targets', {'drained': 1}, platform_token)[0] == 401


def test_tenant_tokens_cannot_use_the_platform_console(client, alpha):
    for role in ('admin', 'operator', 'viewer'):
        assert client.get('/api/platform/tenants', alpha[role])[0] == 401
        assert client.post('/api/platform/tenants', {'name': 'X'}, alpha[role])[0] == 401


def test_only_the_tenant_admin_role_manages_users(client, alpha):
    for role in ('operator', 'viewer'):
        assert client.get('/api/users', alpha[role])[0] == 403
        assert client.post('/api/users', {'username': 'x1', 'displayName': 'X', 'role': 'viewer',
                                          'password': PASSWORD}, alpha[role])[0] == 403
    status, created = client.post('/api/users', {'username': 'temp', 'displayName': 'Temp', 'role': 'viewer',
                                                 'password': PASSWORD}, alpha['admin'])
    assert status == 201
    uid = created['id']
    temp_token = client.login(alpha['tenant'].url_id, 'temp')
    assert client.get('/api/targets', temp_token)[0] == 200
    assert client.call('PATCH', f'/api/users/{uid}', alpha['admin'], {'role': 'operator'})[0] == 200
    assert client.get('/api/targets', temp_token)[0] == 401          # role change signs the user out
    temp_token = client.login(alpha['tenant'].url_id, 'temp')
    status, reset = client.post(f'/api/users/{uid}/password', {}, alpha['admin'])
    assert status == 200 and reset['password']
    assert client.get('/api/targets', temp_token)[0] == 401          # password reset signs the user out
    temp_token = client.login(alpha['tenant'].url_id, 'temp', reset['password'])
    assert client.post(f'/api/users/{uid}/status', {'status': 'disabled'}, alpha['admin'])[0] == 200
    assert client.get('/api/targets', temp_token)[0] == 401          # disabled
    assert client.post('/api/auth/login', {'urlId': alpha['tenant'].url_id, 'username': 'temp',
                                           'password': reset['password']})[0] == 401
    assert client.call('DELETE', f'/api/users/{uid}', alpha['admin'])[0] == 200
    assert uid not in [u['id'] for u in client.get('/api/users', alpha['admin'])[1]['users']]


def test_admin_cannot_lock_the_tenant_out(client, alpha):
    me = client.get('/api/auth/me', alpha['admin'])[1]['user']
    assert client.post(f'/api/users/{me["id"]}/status', {'status': 'disabled'}, alpha['admin'])[0] == 400
    assert client.call('DELETE', f'/api/users/{me["id"]}', alpha['admin'])[0] == 400
    assert client.call('PATCH', f'/api/users/{me["id"]}', alpha['admin'], {'role': 'viewer'})[0] == 400


def test_viewer_is_read_only(client, alpha):
    assert client.get('/api/overview', alpha['viewer'])[0] == 200
    assert client.post('/api/targets', {'drained': 5}, alpha['viewer'])[0] == 403
    assert client.post('/api/alerts/x/acknowledge', {}, alpha['viewer'])[0] == 403


def test_gateway_tokens_push_readings_to_their_own_tenant_only(client, alpha, beta, platform_token):
    status, body = client.post(f'/api/platform/tenants/{alpha["tenant"].id}/gateway-token', {}, platform_token)
    assert status == 200
    gateway = body['token']
    status, result = client.post('/api/readings', _reading(), gateway)
    assert status == 200 and result['accepted'] == 1, result
    assert client.get('/api/overview', gateway)[0] == 401              # a gateway cannot read the dashboard
    assert client.post('/api/readings', _reading(), alpha['admin'])[0] == 403   # users cannot push readings
    alpha_objects = client.get('/api/overview?period=all', alpha['admin'])[1]['objects']
    beta_objects = client.get('/api/overview?period=all', beta['admin'])[1]['objects']
    assert any(o['objectId'] == 'C11T01-Raw Milk Silo 1' for o in alpha_objects)
    assert not any(o['objectId'] == 'C11T01-Raw Milk Silo 1' for o in beta_objects)
    client.post(f'/api/platform/tenants/{alpha["tenant"].id}/gateway-revoke', {}, platform_token)
    assert client.post('/api/readings', _reading(), gateway)[0] == 401


def test_login_errors_do_not_reveal_which_part_was_wrong(client, alpha):
    wrong_user = client.post('/api/auth/login', {'urlId': alpha['tenant'].url_id, 'username': 'nobody',
                                                 'password': 'x' * 8})
    wrong_pass = client.post('/api/auth/login', {'urlId': alpha['tenant'].url_id, 'username': 'admin',
                                                 'password': 'x' * 8})
    wrong_tenant = client.post('/api/auth/login', {'urlId': 'zzzzzzzzzzzz', 'username': 'admin',
                                                   'password': PASSWORD})
    assert wrong_user == wrong_pass == wrong_tenant
    assert wrong_user[0] == 401
