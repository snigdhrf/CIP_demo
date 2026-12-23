"""A tenant's CIP data and logos, kept in its PostgreSQL schema instead of files.

Uploads (CIP_Log*.xlsx, "CIP Reference Limits.xlsx", "Water Consumption.xlsx", site.json, object_aliases.json)
are parsed when they arrive and their rows written to tables in the tenant's schema; the workbook itself is not
kept. ``data_files`` lists what was imported (one row per upload, with its size and load statistics) and every
data row points back to its upload, so removing an upload removes its rows.

| Upload                      | Tables                                               |
|-----------------------------|------------------------------------------------------|
| CIP_Log*.xlsx               | ``cip_readings`` (one row per one-minute reading)    |
| CIP Reference Limits.xlsx   | ``reference_limits`` (one row per sheet row, JSONB)  |
| Water Consumption.xlsx      | ``water_consumption`` (one row per day)              |
| site.json                   | ``site_settings`` (key -> JSON value), ``cip_lines`` |
| object_aliases.json         | ``object_aliases``                                   |
| logos                       | ``branding_assets`` (bytes)                          |
| (bundled rules file)        | ``rule_sets`` (the proposed T/A/C rules, JSONB)      |

Every query goes through ``Database.tenant_tx(schema)``, so the schema isolation of db.py applies: while a
request is served for one tenant, no other tenant's data can be read or written.

``TenantSource`` gives the replay engine the same data a folder of files used to (see api.FileSource).
"""
from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import secrets
import sys
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd
import psycopg
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from ..api import site_from_dict
from ..loader import NUMERIC_COLUMNS, read_log
from ..models import NUMERIC_FIELDS, Reading
from ..proposed_rules import load_rule_set
from ..thresholds import (PROCESS_SHEET, SUMMARY_SHEET, WATER_CLEAR_SHEET, read_reference_sheets,
                          reference_from_frames)
from ..water import WaterConsumption, read_water_frame, water_from_frame
from .db import Database
from .files import DATA_FILES, IMAGE_TYPES, MAX_DATA_BYTES, MAX_LOGO_BYTES, sniff_image

logger = logging.getLogger(__name__)

REFERENCE_FILE = 'CIP Reference Limits.xlsx'
WATER_FILE = 'Water Consumption.xlsx'
SITE_FILE = 'site.json'
ALIASES_FILE = 'object_aliases.json'
RULES_ID = 'proposed_tact'
LOGO_NAME = re.compile(r'^branding/[a-z]+-[A-Za-z0-9]+\.[a-z]+$')

# Log column -> cip_readings column
READING_COLUMNS = {
    'Time In Seconds': 'time_in_seconds', 'Temp SP': 'temp_sp', 'Return Temp': 'return_temp',
    'Supply Flow': 'supply_flow', 'Return Flow': 'return_flow', 'Min Return Flow SP': 'min_return_flow_sp',
    'Return Conducivity': 'return_conductivity', 'Caustic SP': 'caustic_sp', 'Acid SP': 'acid_sp',
    'Final Rinse Cond. SP': 'final_rinse_cond_sp', 'Flip': 'flip',
}
assert list(READING_COLUMNS) == NUMERIC_COLUMNS

# Column lists of an empty reference workbook: a tenant that has not uploaded its limits runs on these, so every
# asset shows as not monitored.
EMPTY_REFERENCE = {
    SUMMARY_SHEET: ['Object', 'Current-Total Pre rinse time(Min)', 'New pre rinse circulation timer(MIN)',
                    'New Proposed Pre Rinse total time(Min)', 'Diff in new and total pre rinse time(min)',
                    'Caustic- Total Time', 'Acid Total Time', 'Water Qty'],
    PROCESS_SHEET: ['Object', 'Pre Rinse Fill to Tank (Sec)', 'Pre Rinse Fill Circuit (Sec)',
                    'Pre Rinse Front Mix Zone (Sec)', 'PreRinse Circulation(sec)', 'Caustic Fill to Tank (Sec)',
                    'Caustic Fill Circuit (Sec)', 'Caustic Front Mix Zone (Sec)', 'Caustic Circulation (Sec)',
                    'Mid Rinse Fill to Tank (Sec)', 'Mid Rinse Fill Circuit (Sec)', 'Mid Rinse Front Mix Zone (Sec)',
                    'Mid rinse Circulation (sec)', 'Acid Circulation', 'Final Rinse Fill to Tank (sec)',
                    'Final Rinse Fill Circuit (Sec)', 'Final Rinse Front Mix Zone (Sec)',
                    'Final Rinse Circulation (Sec)', 'Suppy Flow (L/Hr)', 'Return Flow (L/Hr)',
                    'Water Consumption Caustic Acid (KL)', 'Water Consumption Caustic/Final Rinse/Acid (KL)'],
}


def kind_of(name: str) -> str:
    if name == REFERENCE_FILE:
        return 'reference'
    if name == WATER_FILE:
        return 'water'
    if name == SITE_FILE:
        return 'site'
    if name == ALIASES_FILE:
        return 'aliases'
    return 'cip_log'


def _json_value(value):
    """A workbook cell as a JSON value (NaN/NaT -> null, dates -> ISO text)."""
    if value is None or (isinstance(value, float) and math.isnan(value)) or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if hasattr(value, 'item'):   # numpy scalar
        value = value.item()
        if isinstance(value, float) and math.isnan(value):
            return None
    return value


def _number(value):
    if value is None or value is pd.NaT:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _text(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    return str(value)


class DataStore:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------ logos
    def save_logo(self, schema: str, slot: str, data: bytes) -> str:
        """Store a logo upload; returns its name for the tenant's branding record."""
        if len(data) > MAX_LOGO_BYTES:
            raise ValueError(f'Logo too large (limit {MAX_LOGO_BYTES // 1024 // 1024} MB)')
        ext = sniff_image(data)
        if ext is None:
            raise ValueError('Logo must be a PNG, JPEG, WebP, ICO or SVG image (SVG without scripts)')
        name = f'branding/{slot}-{secrets.token_hex(6)}.{ext}'
        self.put_asset(schema, name, data)
        return name

    def put_asset(self, schema: str, name: str, data: bytes) -> None:
        if not LOGO_NAME.match(name or ''):
            raise ValueError(f'Invalid asset name {name!r}')
        content_type = IMAGE_TYPES.get(name.rsplit('.', 1)[-1], 'application/octet-stream')
        with self.db.tenant_tx(schema) as conn:
            conn.execute('INSERT INTO branding_assets (name, content_type, bytes, data) VALUES (%s,%s,%s,%s) '
                         'ON CONFLICT (name) DO UPDATE SET content_type = excluded.content_type, '
                         'bytes = excluded.bytes, data = excluded.data, created_at = now()',
                         (name, content_type, len(data), data))

    def read_asset(self, schema: str, name: str) -> bytes | None:
        with self.db.tenant_tx(schema) as conn:
            row = conn.execute('SELECT data FROM branding_assets WHERE name = %s', (name,)).fetchone()
        return bytes(row['data']) if row else None

    def has_asset(self, schema: str, name: str) -> bool:
        with self.db.tenant_tx(schema) as conn:
            return conn.execute('SELECT 1 AS x FROM branding_assets WHERE name = %s', (name,)).fetchone() is not None

    def delete_asset(self, schema: str, name: str) -> None:
        with self.db.tenant_tx(schema) as conn:
            conn.execute('DELETE FROM branding_assets WHERE name = %s', (name,))

    # ------------------------------------------------------------ data uploads
    def list_data(self, schema: str) -> list[dict]:
        with self.db.tenant_tx(schema) as conn:
            rows = conn.execute('SELECT name, kind, bytes, row_count, uploaded_at FROM data_files ORDER BY name')
            return [{'name': r['name'], 'kind': r['kind'], 'bytes': r['bytes'], 'rows': r['row_count'],
                     'modified': int(r['uploaded_at'].timestamp())} for r in rows]

    def has_data(self, schema: str, name: str) -> bool:
        with self.db.tenant_tx(schema) as conn:
            return conn.execute('SELECT 1 AS x FROM data_files WHERE name = %s', (name,)).fetchone() is not None

    def delete_data(self, schema: str, name: str) -> None:
        """Remove an upload and every row imported from it."""
        with self.db.tenant_tx(schema) as conn:
            conn.execute('DELETE FROM data_files WHERE name = %s', (name,))

    def save_data(self, schema: str, name: str, data: bytes) -> dict:
        """Check, parse and import an upload, replacing an earlier upload of the same name. A file that cannot be
        parsed raises ValueError and changes nothing."""
        if not DATA_FILES.match(name or ''):
            raise ValueError('Data file must be CIP_Log*.xlsx, "CIP Reference Limits.xlsx", '
                             '"Water Consumption.xlsx", site.json or object_aliases.json')
        if len(data) > MAX_DATA_BYTES:
            raise ValueError(f'File too large (limit {MAX_DATA_BYTES // 1024 // 1024} MB)')
        if name.endswith('.xlsx') and not data.startswith(b'PK'):
            raise ValueError('Not an .xlsx workbook')
        kind = kind_of(name)
        try:
            parsed = getattr(self, f'_parse_{kind}')(name, data)
        except ValueError:
            raise
        except Exception as exc:   # noqa: BLE001 - any unreadable upload is reported the same way
            raise ValueError(f'{name} could not be read: {type(exc).__name__}: {exc}') from None
        with self.db.tenant_tx(schema) as conn:
            conn.execute('DELETE FROM data_files WHERE name = %s', (name,))
            conn.execute('INSERT INTO data_files (name, kind, bytes, row_count, details) VALUES (%s,%s,%s,%s,%s)',
                         (name, kind, len(data), parsed['rows'], Jsonb(parsed['details'])))
            parsed['write'](conn)
        logger.info('%s: imported %s (%d rows)', schema, name, parsed['rows'])
        return {'name': name, 'kind': kind, 'rows': parsed['rows']}

    def import_folder(self, schema: str, folder: Path, only_missing: bool = True) -> list[str]:
        """Import every data file in ``folder`` (the demo's seed data, or a tenant folder of the old file store)
        that is not imported yet. Returns the names imported."""
        folder = Path(folder)
        done = []
        if not folder.is_dir():
            return done
        for source in sorted(folder.iterdir()):
            if not source.is_file() or source.is_symlink() or not DATA_FILES.match(source.name):
                continue
            if only_missing and self.has_data(schema, source.name):
                continue
            try:
                self.save_data(schema, source.name, source.read_bytes())
                done.append(source.name)
            except ValueError as exc:
                logger.warning('%s: could not import %s: %s', schema, source, exc)
        return done

    # parsers: each returns rows (count), details (for data_files) and write(conn), which inserts the rows
    def _parse_cip_log(self, name: str, data: bytes) -> dict:
        df, stats = read_log(io.BytesIO(data), name)
        columns = ['source_file', 'excel_row', 'line', 'read_at', 'object', 'recipe', 'activity', 'step',
                   *READING_COLUMNS.values()]
        records = [
            (name, int(row['Excel Row']), row['Line'], row['Date Time'].to_pydatetime(), _text(row['Object']),
             _text(row['Recipe']), _text(row['Activity']), _text(row['Step']),
             *(_number(row[col]) for col in READING_COLUMNS))
            for row in df.to_dict('records')]

        def write(conn):
            with conn.cursor() as cur, cur.copy(f'COPY cip_readings ({", ".join(columns)}) FROM STDIN') as copy:
                for record in records:
                    copy.write_row(record)

        return {'rows': len(records), 'details': {'loadStats': stats}, 'write': write}

    def _parse_reference(self, name: str, data: bytes) -> dict:
        sheets = read_reference_sheets(io.BytesIO(data))
        reference_from_frames(sheets[SUMMARY_SHEET], sheets[PROCESS_SHEET], sheets.get(WATER_CLEAR_SHEET))  # checks
        records = []
        for sheet, frame in sheets.items():
            for row_no, row in enumerate(frame.to_dict('records'), start=1):
                values = {str(k): _json_value(v) for k, v in row.items()}
                records.append((name, sheet, row_no, _text(row.get('Object')), Jsonb(values)))

        def write(conn):
            with conn.cursor() as cur:
                cur.executemany('INSERT INTO reference_limits (source_file, sheet, row_no, object, data) '
                                'VALUES (%s,%s,%s,%s,%s)', records)

        columns = {sheet: [str(c) for c in frame.columns] for sheet, frame in sheets.items()}
        dtypes = {sheet: {str(c): str(t) for c, t in frame.dtypes.items()} for sheet, frame in sheets.items()}
        return {'rows': len(records), 'details': {'columns': columns, 'dtypes': dtypes}, 'write': write}

    def _parse_water(self, name: str, data: bytes) -> dict:
        df = read_water_frame(io.BytesIO(data), name)
        records = [(name, row_no, None if pd.isna(r['date']) else r['date'].date(), _number(r['meter']),
                    _number(r['consumption'])) for row_no, r in enumerate(df.to_dict('records'), start=1)]

        def write(conn):
            with conn.cursor() as cur:
                cur.executemany('INSERT INTO water_consumption (source_file, row_no, day, meter_reading, '
                                'consumption) VALUES (%s,%s,%s,%s,%s)', records)

        return {'rows': len(records), 'details': {}, 'write': write}

    def _parse_site(self, name: str, data: bytes) -> dict:
        try:
            site = json.loads(data.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f'{name}: not valid JSON ({exc})') from None
        if not isinstance(site, dict):
            raise ValueError(f'{name}: expected a JSON object')
        lines = site.get('lines') or {}
        if not isinstance(lines, dict) or not all(isinstance(v, dict) for v in lines.values()):
            raise ValueError(f'{name}: "lines" must map line codes to {{"name": ..., "description": ...}}')
        settings = {k: v for k, v in site.items() if k != 'lines'}

        def write(conn):
            with conn.cursor() as cur:
                cur.executemany('INSERT INTO site_settings (source_file, key, value) VALUES (%s,%s,%s)',
                                [(name, k, Jsonb(v)) for k, v in settings.items()])
                cur.executemany('INSERT INTO cip_lines (source_file, line, name, description, extra) '
                                'VALUES (%s,%s,%s,%s,%s)',
                                [(name, code, _text(v.get('name')), _text(v.get('description')),
                                  Jsonb({k: x for k, x in v.items() if k not in ('name', 'description')}))
                                 for code, v in lines.items()])

        return {'rows': len(settings) + len(lines), 'details': {}, 'write': write}

    def _parse_aliases(self, name: str, data: bytes) -> dict:
        try:
            doc = json.loads(data.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f'{name}: not valid JSON ({exc})') from None
        aliases = doc.get('aliases', {}) if isinstance(doc, dict) else None
        if not isinstance(aliases, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                    for k, v in aliases.items()):
            raise ValueError(f'{name}: "aliases" must map log object names to workbook object names')
        pairs = [(name, k.strip(), v.strip()) for k, v in aliases.items()]

        def write(conn):
            with conn.cursor() as cur:
                cur.executemany('INSERT INTO object_aliases (source_file, log_object, reference_object) '
                                'VALUES (%s,%s,%s)', pairs)

        return {'rows': len(pairs), 'details': {'about': doc.get('_about')}, 'write': write}

    # ------------------------------------------------------------ proposed rules
    def ensure_rules(self, schema: str, path: Path) -> None:
        """Give the tenant the bundled proposed rules if it has none yet."""
        if not Path(path).is_file():
            return
        definition = json.loads(Path(path).read_text(encoding='utf-8'))
        with self.db.tenant_tx(schema) as conn:
            conn.execute('INSERT INTO rule_sets (id, definition, source) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                         (RULES_ID, Jsonb(definition), Path(path).name))

    def source(self, schema: str, settings) -> 'TenantSource':
        return TenantSource(self.db, schema, settings)


class DbFeed:
    """The replay's readings, streamed from ``cip_readings`` a few hours at a time (see simulator.ListFeed).

    Only one window is in memory at once, and every window is its own short transaction, so a replay that plays (or
    is paused) for hours holds no connection or snapshot. The uploads present when the engine started are replayed;
    later uploads join on the next reload, as before. If PostgreSQL is briefly unavailable the stream waits."""

    WINDOW = pd.Timedelta(hours=6)
    RETRY_SECONDS = 5.0
    COLUMNS = ('read_at', 'line', 'object', 'recipe', 'activity', 'step', *READING_COLUMNS.values(), 'source_file',
               'excel_row')
    # The order a replay of the files has: time, line, object, then workbook row. "C" = plain code-point order.
    ORDER = 'read_at, line COLLATE "C", object COLLATE "C", source_file COLLATE "C", excel_row'

    def __init__(self, db: Database, schema: str, settings):
        self.db, self.schema = db, schema
        self.skipped: list[dict] = []   # unreadable uploads are refused on arrival
        self.shift_days = 0
        with db.tenant_tx(schema) as conn:
            self.files = [r['name'] for r in conn.execute("SELECT name FROM data_files WHERE kind = 'cip_log'")]
            span = conn.execute('SELECT min(read_at) AS first, max(read_at) AS last, count(*) AS n FROM cip_readings '
                                'WHERE source_file = ANY(%s)', (self.files,)).fetchone()
            self.objects = {(r['line'], r['object']) for r in conn.execute(
                'SELECT DISTINCT line, object FROM cip_readings WHERE object IS NOT NULL AND source_file = ANY(%s)',
                (self.files,))}
        self.count = span['n']
        if not self.count:
            raise FileNotFoundError('No CIP readings imported for this tenant')
        first, self._last = pd.Timestamp(span['first']), pd.Timestamp(span['last'])
        if settings.align_to_today:   # whole days, so weekdays and times of day keep their pattern
            self.shift_days = (pd.Timestamp.now().normalize() - self._last.normalize()).days
        self.shift = pd.Timedelta(days=self.shift_days)
        self.start, self.end = first + self.shift, self._last + self.shift

    def __len__(self) -> int:
        return self.count

    def _reading(self, row: tuple) -> Reading:
        read_at, line, obj, recipe, activity, step, *numbers, source_file, excel_row = row
        # The same few names repeat on every row: intern them so open cycles share one copy.
        texts = (None if t is None else sys.intern(t) for t in (line, obj, recipe, activity, step))
        values = {NUMERIC_FIELDS[col]: math.nan if value is None else value
                  for col, value in zip(READING_COLUMNS, numbers)}
        return Reading(pd.Timestamp(read_at) + self.shift, *texts, **values, source_file=sys.intern(source_file),
                       excel_row=excel_row)

    def _select(self, where: str, args: tuple) -> list[Reading]:
        with self.db.tenant_tx(self.schema) as conn:
            cur = conn.cursor(row_factory=tuple_row)
            cur.execute(f'SELECT {", ".join(self.COLUMNS)} FROM cip_readings '
                        f'WHERE source_file = ANY(%s) AND {where} ORDER BY {self.ORDER}', (self.files, *args))
            rows = cur.fetchall()
        return [self._reading(row) for row in rows]

    def _next_time(self, after) -> pd.Timestamp | None:
        """Time of the first reading at or after ``after``: jumps over gaps in the logs."""
        with self.db.tenant_tx(self.schema) as conn:
            row = conn.execute('SELECT read_at FROM cip_readings WHERE read_at >= %s AND source_file = ANY(%s) '
                               'ORDER BY read_at LIMIT 1', (after, self.files)).fetchone()
        return None if row is None else pd.Timestamp(row['read_at'])

    def _retry(self, query, stop):
        while True:
            try:
                return query()
            except psycopg.OperationalError as exc:   # database restarting, or no free connection
                logger.warning('%s: replay waits for the database (%s)', self.schema, str(exc).strip() or exc)
                if stop is None:
                    raise
                if stop.wait(self.RETRY_SECONDS):
                    return None

    def stream(self, stop=None):
        """Every reading in replay order. ``stop`` (a threading.Event) ends the wait for a missing database."""
        at = self.start - self.shift
        while True:
            at = self._retry(lambda: self._next_time(at.to_pydatetime()), stop)
            if at is None or at > self._last:
                return
            until = at + self.WINDOW
            window = self._retry(lambda: self._select('read_at >= %s AND read_at < %s',
                                                      (at.to_pydatetime(), until.to_pydatetime())), stop)
            if window is None:
                return
            yield from window
            at = until

    def load_cycle(self, line: str, obj: str, start: pd.Timestamp, end: pd.Timestamp) -> list[Reading]:
        """The readings of one closed cleaning cycle (for the alert view)."""
        return self._select('line = %s AND object = %s AND read_at >= %s AND read_at <= %s',
                            (line, obj, (start - self.shift).to_pydatetime(), (end - self.shift).to_pydatetime()))


class TenantSource:
    """The replay engine's data, read from one tenant's tables (same methods as api.FileSource)."""

    def __init__(self, db: Database, schema: str, settings):
        self.db, self.schema, self.settings = db, schema, settings

    def _tx(self):
        return self.db.tenant_tx(self.schema)

    def has_logs(self) -> bool:
        with self._tx() as conn:
            return conn.execute("SELECT 1 AS x FROM data_files WHERE kind = 'cip_log' LIMIT 1").fetchone() is not None

    def aliases(self) -> dict[str, str]:
        with self._tx() as conn:
            return {r['log_object']: r['reference_object']
                    for r in conn.execute('SELECT log_object, reference_object FROM object_aliases')}

    def reference(self):
        with self._tx() as conn:
            meta = conn.execute("SELECT details FROM data_files WHERE kind = 'reference'").fetchone()
            rows = conn.execute('SELECT sheet, data FROM reference_limits ORDER BY sheet, row_no').fetchall() \
                if meta else []
        aliases = self.aliases()
        if meta is None:
            frames = {sheet: pd.DataFrame(columns=cols) for sheet, cols in EMPTY_REFERENCE.items()}
            return reference_from_frames(frames[SUMMARY_SHEET], frames[PROCESS_SHEET], None, {})
        columns, dtypes = meta['details']['columns'], meta['details'].get('dtypes', {})
        frames = {}
        for sheet, cols in columns.items():
            frame = pd.DataFrame([r['data'] for r in rows if r['sheet'] == sheet], columns=cols)
            for col, dtype in dtypes.get(sheet, {}).items():
                if dtype.startswith('datetime64') and col in frame:
                    frame[col] = pd.to_datetime(frame[col], errors='coerce')
            frames[sheet] = frame.infer_objects()
        return reference_from_frames(frames[SUMMARY_SHEET], frames[PROCESS_SHEET], frames.get(WATER_CLEAR_SHEET),
                                     aliases)

    def feed(self) -> 'DbFeed':
        return DbFeed(self.db, self.schema, self.settings)

    def water(self) -> WaterConsumption | None:
        with self._tx() as conn:
            rows = conn.execute('SELECT source_file, day, meter_reading, consumption FROM water_consumption '
                                'ORDER BY row_no').fetchall()
        if not rows:
            return None
        df = pd.DataFrame({'date': pd.to_datetime([r['day'] for r in rows]),
                           'meter': pd.to_numeric([r['meter_reading'] for r in rows]),
                           'consumption': pd.to_numeric([r['consumption'] for r in rows])})
        return water_from_frame(df, self.settings.water_unit, rows[0]['source_file'])

    def site(self) -> dict:
        with self._tx() as conn:
            settings = {r['key']: r['value'] for r in conn.execute('SELECT key, value FROM site_settings')}
            lines = {r['line']: {**(r['extra'] or {}), 'name': r['name'], 'description': r['description']}
                     for r in conn.execute('SELECT line, name, description, extra FROM cip_lines ORDER BY line')}
        if lines:
            settings['lines'] = lines
        return site_from_dict(settings)

    def rule_set(self):
        if os.environ.get('CIP_PROPOSED_RULES_FILE', '').strip():
            return None   # an explicit rules file overrides the database copy
        with self._tx() as conn:
            row = conn.execute('SELECT definition, source FROM rule_sets WHERE id = %s', (RULES_ID,)).fetchone()
        if row is None:
            return None   # falls back to the bundled rules file
        return load_rule_set(self.settings.proposed_rules, data=row['definition'],
                             source=f'{self.schema}.rule_sets ({row["source"]})')
