"""PostgreSQL access for the multi-tenant server: one schema per tenant.

Layout
------
- ``public`` holds only the platform tables: ``tenants`` and ``platform_users``.
- ``t_<code>`` (one per tenant) holds every CIP table (alerts, audit_log, runs, targets, meta), that tenant's
  ``users``, and its data: imported uploads (data_files, cip_readings, reference_limits, water_consumption,
  site_settings, cip_lines, object_aliases), logos (branding_assets) and proposed rules (rule_sets); see
  datastore.py. Nothing in a tenant schema refers to another schema.

Isolation
---------
Every tenant query runs in a transaction that starts with ``SET LOCAL search_path TO t_<code>`` (``tenant_tx``),
so a pooled connection never carries one tenant's search_path into the next transaction, and unqualified table
names can only reach that one schema (``public`` is not on the path).

The HTTP server resolves the tenant from the signed login token and marks the request with ``request_tenant``.
``tenant_tx`` refuses (``IsolationError``) to open any other tenant's schema while that mark is set, so a bug that
picks the wrong engine or store fails loudly instead of reading another tenant's data. Background threads (the
replay engines) run without a mark and only ever hold their own tenant's store.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import time

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

CODE = re.compile(r'^[a-z][a-z0-9_]{1,29}$')       # tenant code -> schema t_<code>
SCHEMA = re.compile(r'^t_[a-z][a-z0-9_]{1,29}$')

# Schema of the tenant the current HTTP request was authenticated for (None outside a request).
request_tenant: contextvars.ContextVar[str | None] = contextvars.ContextVar('request_tenant', default=None)


class IsolationError(RuntimeError):
    """A tenant schema other than the request's own was about to be opened."""


def schema_for(code: str) -> str:
    if not CODE.match(code or ''):
        raise ValueError(f'Invalid tenant code {code!r}: 2-30 lower-case letters, digits or _, starting with a letter')
    return f't_{code}'


def database_url() -> str:
    url = os.environ.get('DATABASE_URL', '').strip()
    if url:
        return url
    return 'postgresql://{user}:{password}@{host}:{port}/{db}'.format(
        user=os.environ.get('POSTGRES_USER', 'rinsewise'), password=os.environ.get('POSTGRES_PASSWORD', 'rinsewise'),
        host=os.environ.get('POSTGRES_HOST', 'db'), port=os.environ.get('POSTGRES_PORT', '5432'),
        db=os.environ.get('POSTGRES_DB', 'rinsewise'))


def wait_for_db(url: str, timeout: float = 120.0) -> None:
    """Block until PostgreSQL accepts connections (the db container may still be starting)."""
    deadline = time.monotonic() + timeout
    delay = 0.5
    while True:
        try:
            with psycopg.connect(url, connect_timeout=5) as conn:
                conn.execute('SELECT 1')
            return
        except psycopg.OperationalError as exc:
            if time.monotonic() > deadline:
                raise RuntimeError(f'PostgreSQL not reachable after {timeout:.0f} s: {exc}') from exc
            logger.info('Waiting for PostgreSQL (%s)...', str(exc).strip().splitlines()[0] if str(exc) else exc)
            time.sleep(delay)
            delay = min(delay * 1.5, 5)


class Database:
    def __init__(self, url: str | None = None, min_size: int = 2, max_size: int = 20):
        self.url = url or database_url()
        self.pool = ConnectionPool(self.url, min_size=min_size, max_size=max_size, open=True,
                                   kwargs={'row_factory': dict_row}, name='rinsewise')
        self.pool.wait(timeout=60)

    def close(self) -> None:
        self.pool.close()

    @contextlib.contextmanager
    def platform_tx(self):
        """A transaction on the platform tables (public schema only)."""
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('search_path', 'public', true)")
                yield conn

    @contextlib.contextmanager
    def tenant_tx(self, schema: str):
        """A transaction that can only see one tenant's schema (see the module docstring)."""
        if not SCHEMA.match(schema or ''):
            raise IsolationError(f'Not a tenant schema: {schema!r}')
        current = request_tenant.get()
        if current is not None and current != schema:
            raise IsolationError(f'Request for {current} tried to open {schema}')
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('search_path', %s, true)", (schema,))
                yield conn

    # ------------------------------------------------------------ migrations
    def migrate_platform(self) -> None:
        """Create or update the platform tables. Safe to run on every start (several servers at once too)."""
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute('SELECT pg_advisory_xact_lock(4242001)')
                conn.execute(PLATFORM_SQL)

    def schema_exists(self, schema: str) -> bool:
        with self.pool.connection() as conn:
            row = conn.execute('SELECT 1 AS x FROM information_schema.schemata WHERE schema_name = %s',
                               (schema,)).fetchone()
            conn.commit()
        return row is not None

    def migrate_tenant(self, schema: str) -> int:
        """Create the tenant's schema if needed and apply its pending migrations. Returns the schema version."""
        if not SCHEMA.match(schema or ''):
            raise IsolationError(f'Not a tenant schema: {schema!r}')
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute('SELECT pg_advisory_xact_lock(4242002, hashtext(%s))', (schema,))
                conn.execute(sql.SQL('CREATE SCHEMA IF NOT EXISTS {}').format(sql.Identifier(schema)))
                conn.execute("SELECT set_config('search_path', %s, true)", (schema,))
                conn.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)')
                row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
                version = int(row['value']) if row else 0
                for number, statements in TENANT_MIGRATIONS:
                    if number > version:
                        conn.execute(statements)
                        version = number
                conn.execute("INSERT INTO meta VALUES ('schema_version', %s) ON CONFLICT (key) DO UPDATE "
                             "SET value = excluded.value", (str(version),))
        return version

    def drop_tenant_schema(self, schema: str) -> None:
        if not SCHEMA.match(schema or ''):
            raise IsolationError(f'Not a tenant schema: {schema!r}')
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))


PLATFORM_SQL = """
CREATE TABLE IF NOT EXISTS public.tenants (
    id          UUID PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE CHECK (code ~ '^[a-z][a-z0-9_]{1,29}$'),
    name        TEXT NOT NULL,
    url_id      TEXT NOT NULL UNIQUE CHECK (url_id ~ '^[a-z0-9]{12}$'),
    branding    JSONB NOT NULL DEFAULT '{}'::jsonb,
    theme       JSONB NOT NULL DEFAULT '{}'::jsonb,
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    seeded      BOOLEAN NOT NULL DEFAULT FALSE,     -- created by the server (demo tenant): branding restored on start
    gateway_key INTEGER NOT NULL DEFAULT 1,         -- bump to revoke every gateway token of the tenant
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS public.platform_users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'tenant_admin' CHECK (role IN ('tenant_admin')),
    password_hash TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    token_version INTEGER NOT NULL DEFAULT 1,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ
);
"""

# (version, SQL) applied in order inside the tenant's schema (search_path already set to it).
# The CIP tables mirror the single-site SQLite store (store.py); times stay ISO text so ordering and the
# API output are identical.
TENANT_MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE IF NOT EXISTS alerts (
    id TEXT NOT NULL,
    raised_at TEXT NOT NULL,
    line TEXT, object TEXT, reference_object TEXT, cycle_number INTEGER, phase TEXT, alert_type TEXT,
    step_at_raise TEXT,
    threshold_minutes DOUBLE PRECISION, limit_minutes DOUBLE PRECISION, tolerance DOUBLE PRECISION,
    actual_minutes_at_raise DOUBLE PRECISION, actual_minutes DOUBLE PRECISION,
    cycle_closed_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (id, raised_at)
);
CREATE TABLE IF NOT EXISTS audit_log (
    seq BIGSERIAL PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    plant_time TEXT,
    event TEXT NOT NULL,
    alert_id TEXT, alert_raised_at TEXT, line TEXT, object TEXT,
    actor TEXT,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_by_alert ON audit_log (alert_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS one_ack_per_alert ON audit_log (alert_id, alert_raised_at)
    WHERE event = 'acknowledged';
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS
    $$ BEGIN RAISE EXCEPTION 'audit_log is append-only'; END $$;
DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log;
CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();
CREATE TABLE IF NOT EXISTS runs (
    line TEXT NOT NULL, object TEXT NOT NULL, cycle_number INTEGER NOT NULL, run_start TEXT NOT NULL,
    run_end TEXT, status TEXT, alert_count INTEGER, record_count INTEGER, recipes TEXT, reference_object TEXT,
    summary TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    PRIMARY KEY (line, object, cycle_number, run_start)
);
CREATE INDEX IF NOT EXISTS runs_by_end ON runs (run_end);
CREATE INDEX IF NOT EXISTS runs_by_object ON runs (object, run_end);
CREATE TABLE IF NOT EXISTS targets (
    name TEXT PRIMARY KEY, value DOUBLE PRECISION NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT
);
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    email         TEXT,
    role          TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
    password_hash TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    token_version INTEGER NOT NULL DEFAULT 1,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ
);
"""),
    (2, """
-- Data that used to be files (tenancy/datastore.py). Every data row points to the upload it came from, so
-- deleting the data_files row removes the upload's rows.
CREATE TABLE IF NOT EXISTS data_files (
    name        TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('cip_log', 'reference', 'water', 'site', 'aliases')),
    bytes       BIGINT NOT NULL,
    row_count   INTEGER NOT NULL,
    details     JSONB NOT NULL DEFAULT '{}'::jsonb,
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS one_file_per_singleton_kind ON data_files (kind) WHERE kind <> 'cip_log';
CREATE TABLE IF NOT EXISTS cip_readings (
    source_file TEXT NOT NULL REFERENCES data_files (name) ON DELETE CASCADE,
    excel_row INTEGER NOT NULL,
    line TEXT NOT NULL,
    read_at TIMESTAMP NOT NULL,
    object TEXT, recipe TEXT, activity TEXT, step TEXT,
    time_in_seconds DOUBLE PRECISION, temp_sp DOUBLE PRECISION, return_temp DOUBLE PRECISION,
    supply_flow DOUBLE PRECISION, return_flow DOUBLE PRECISION, min_return_flow_sp DOUBLE PRECISION,
    return_conductivity DOUBLE PRECISION, caustic_sp DOUBLE PRECISION, acid_sp DOUBLE PRECISION,
    final_rinse_cond_sp DOUBLE PRECISION, flip DOUBLE PRECISION,
    PRIMARY KEY (source_file, excel_row)
);
CREATE INDEX IF NOT EXISTS cip_readings_by_object ON cip_readings (line, object, read_at);
CREATE TABLE IF NOT EXISTS reference_limits (
    source_file TEXT NOT NULL REFERENCES data_files (name) ON DELETE CASCADE,
    sheet TEXT NOT NULL,
    row_no INTEGER NOT NULL,
    object TEXT,
    data JSONB NOT NULL,
    PRIMARY KEY (sheet, row_no)
);
CREATE TABLE IF NOT EXISTS water_consumption (
    source_file TEXT NOT NULL REFERENCES data_files (name) ON DELETE CASCADE,
    row_no INTEGER PRIMARY KEY,
    day DATE,
    meter_reading DOUBLE PRECISION,
    consumption DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS site_settings (
    source_file TEXT NOT NULL REFERENCES data_files (name) ON DELETE CASCADE,
    key TEXT PRIMARY KEY,
    value JSONB
);
CREATE TABLE IF NOT EXISTS cip_lines (
    source_file TEXT NOT NULL REFERENCES data_files (name) ON DELETE CASCADE,
    line TEXT PRIMARY KEY,
    name TEXT,
    description TEXT,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS object_aliases (
    source_file TEXT NOT NULL REFERENCES data_files (name) ON DELETE CASCADE,
    log_object TEXT PRIMARY KEY,
    reference_object TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS branding_assets (
    name TEXT PRIMARY KEY,
    content_type TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    data BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS rule_sets (
    id TEXT PRIMARY KEY,
    definition JSONB NOT NULL,
    source TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""),
    (3, """
-- The replay streams readings in time order (datastore.DbFeed).
CREATE INDEX IF NOT EXISTS cip_readings_by_time ON cip_readings (read_at);
"""),
    (4, """
-- The audit trail only ever grows: its filters (equipment, event, period) must not read the whole table.
CREATE INDEX IF NOT EXISTS audit_by_object ON audit_log (line, object, seq);
CREATE INDEX IF NOT EXISTS audit_by_event ON audit_log (event, seq);
CREATE INDEX IF NOT EXISTS audit_by_plant_time ON audit_log (plant_time);
"""),
]
