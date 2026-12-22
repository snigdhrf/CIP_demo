"""Start the multi-tenant Rinsewise server (what the Docker image runs).

Startup order: wait for PostgreSQL -> create/update the platform tables -> seed the platform Tenant Admin and the
demo tenant (Rinsewise; its data files are imported into its tables) -> migrate every tenant schema, import any
data left in the old file store and restore missing seeded branding ->
start one CIP engine per active tenant -> serve HTTP.

Environment (see docker-compose.yml and .env.example):
    DATABASE_URL or POSTGRES_HOST/PORT/DB/USER/PASSWORD
    FILES_ROOT                  old file store (default /files): imported into the database once, if mounted
    JWT_SECRET                  signs login tokens: CHANGE BEFORE GOING LIVE
    PLATFORM_ADMIN_USERNAME     default tenantadmin
    PLATFORM_ADMIN_PASSWORD     default demo123: CHANGE BEFORE GOING LIVE (re-applied on every start when set)
    SEED_DEMO                   1 (default) = keep the Rinsewise demo tenant
    DEMO_TENANT_ID              fixed 12-character sign-in id of the demo tenant (stable demo link)
    DEMO_ADMIN_PASSWORD         password of the demo tenant's "admin" user when it is first created (default demo123)
    DEMO_DATA_DIR               folder whose files seed the demo tenant's data (default /seed-data)
    CIP_SPEED, CIP_START, CIP_STALE_AFTER_SECONDS, CIP_ALIGN_TO_TODAY, CIP_PROPOSED_RULES, CIP_WATER_UNIT
"""
from __future__ import annotations

import logging
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cip_alerting.tenancy import auth  # noqa: E402
from cip_alerting.tenancy.db import Database, database_url, wait_for_db  # noqa: E402
from cip_alerting.tenancy.engines import Engines  # noqa: E402
from cip_alerting.tenancy.datastore import DataStore  # noqa: E402
from cip_alerting.tenancy.platform import RULES_DIR, Platform  # noqa: E402
from cip_alerting.tenancy.server import App, serve  # noqa: E402


def _env(name: str, default: str = '') -> str:
    return os.environ.get(name, '').strip() or default


def _stop(*_) -> None:
    raise KeyboardInterrupt


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    log = logging.getLogger('rinsewise')

    secret = _env('JWT_SECRET')
    if not secret:
        secret = auth.DEV_SECRET
        log.warning('!' * 78 + '\nJWT_SECRET is not set: using a development secret. Set JWT_SECRET in .env '
                    'before going live.\n' + '!' * 78)
    elif secret == auth.DEV_SECRET or 'change' in secret.lower():
        log.warning('JWT_SECRET still has its example value: change it in .env before going live.')
    platform_password = _env('PLATFORM_ADMIN_PASSWORD')
    if not platform_password or platform_password == 'demo123':
        log.warning('PLATFORM_ADMIN_PASSWORD is the demo value: change it in .env before going live.')

    url = database_url()
    wait_for_db(url)
    db = Database(url)
    db.migrate_platform()
    data = DataStore(db)
    platform = Platform(db, data)
    platform.ensure_platform_admin(_env('PLATFORM_ADMIN_USERNAME', 'tenantadmin'), platform_password or 'demo123',
                                   reset=bool(platform_password))
    if _env('SEED_DEMO', '1') not in ('0', 'false', 'no', 'off'):
        demo = platform.seed_demo(url_id=_env('DEMO_TENANT_ID') or None,
                                  admin_password=_env('DEMO_ADMIN_PASSWORD', 'demo123'),
                                  data_source=Path(_env('DEMO_DATA_DIR', '/seed-data')))
        log.info('Demo tenant %s: sign in at /%s/login', demo.name, demo.url_id)

    engines = Engines(db, data)
    for tenant in platform.tenants():
        db.migrate_tenant(tenant.schema)
        data.ensure_rules(tenant.schema, RULES_DIR / 'proposed_tact_rules.json')
        platform.import_legacy_files(tenant)   # once: data and logos left in the old file store
        if tenant.seeded:
            platform.restore_seeded(tenant, None)
        if tenant.active:
            engines.launch(tenant)

    port = int(_env('PORT', '7000'))
    server = serve(App(db, data, platform, engines, auth.Signer(secret)), '0.0.0.0', port)
    log.info('Rinsewise listening on port %d: platform console at /platform', port)
    signal.signal(signal.SIGTERM, _stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        engines.stop_all()
        db.close()


if __name__ == '__main__':
    main()
