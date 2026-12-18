"""The CIP store (alerts, append-only audit log, run history, targets) in one tenant's PostgreSQL schema.

Same interface and return values as the single-site SQLite ``Store`` (store.py), which this subclasses: the
buffering of monitor writes, the in-memory acknowledgement cache and the output shapes are shared. Only the SQL
calls differ, and every one goes through ``Database.tenant_tx(schema)``, which pins ``search_path`` to this
tenant's schema for that transaction.
"""
from __future__ import annotations

import json
import logging
import threading

import psycopg

from ..models import Alert, json_safe
from ..store import Store, iso, wall_now
from .db import Database

logger = logging.getLogger(__name__)


def _pg(sql_text: str) -> str:
    return sql_text.replace('?', '%s')


class PgStore(Store):
    def __init__(self, db: Database, schema: str):
        self.db = db
        self.schema = schema
        self.requested_path = self.path = f'postgresql:{schema}'
        self.lock = threading.RLock()
        self._alerts, self._alert_updates, self._runs, self._audit = [], [], [], []
        self.warning = None
        self.persistent = True
        with self.lock, db.tenant_tx(schema) as conn:
            self._known_alerts = {(r['id'], r['raised_at']) for r in conn.execute('SELECT id, raised_at FROM alerts')}
            self._acks = {}
            for row in conn.execute("SELECT * FROM audit_log WHERE event = 'acknowledged' ORDER BY seq"):
                self._acks.setdefault((row['alert_id'], row['alert_raised_at']), self._ack(row))

    def _tx(self):
        return self.db.tenant_tx(self.schema)

    def close(self) -> None:
        with self.lock:
            self.flush()

    def flush(self) -> None:
        with self.lock:
            if not self.pending:
                return
            alerts, updates, runs, audit = self._alerts, self._alert_updates, self._runs, self._audit
            self._alerts, self._alert_updates, self._runs, self._audit = [], [], [], []
            try:
                with self._tx() as conn, conn.cursor() as cur:
                    if alerts:
                        cur.executemany('INSERT INTO alerts VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                                        'ON CONFLICT DO NOTHING', alerts)
                    if updates:
                        cur.executemany('UPDATE alerts SET actual_minutes = %s, cycle_closed_at = %s '
                                        'WHERE id = %s AND raised_at = %s', updates)
                    if runs:
                        cur.executemany('INSERT INTO runs VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                                        'ON CONFLICT DO NOTHING', runs)
                    if audit:
                        cur.executemany('INSERT INTO audit_log (recorded_at, plant_time, event, alert_id, '
                                        'alert_raised_at, line, object, actor, details) '
                                        'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)', audit)
            except psycopg.Error:
                logger.exception('Could not write %d buffered rows to %s', len(alerts) + len(runs) + len(audit),
                                 self.schema)

    def log_event(self, event: str, actor: str | None = None, details: dict | None = None, plant_time=None,
                  alert: Alert | None = None) -> None:
        with self.lock:
            self.flush()
            with self._tx() as conn:
                conn.execute(
                    'INSERT INTO audit_log (recorded_at, plant_time, event, alert_id, alert_raised_at, line, object, '
                    'actor, details) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                    (wall_now(), iso(plant_time), event, alert.id if alert else None,
                     iso(alert.raised_at) if alert else None, alert.line if alert else None,
                     alert.object if alert else None, actor, json.dumps(json_safe(details or {}), default=str)))

    def targets(self) -> dict[str, dict]:
        with self.lock, self._tx() as conn:
            rows = conn.execute('SELECT * FROM targets').fetchall()
        return {r['name']: {'value': r['value'], 'updatedAt': r['updated_at'], 'updatedBy': r['updated_by']}
                for r in rows}

    def set_target(self, name: str, value: float | None, by: str | None = None, plant_time=None,
                   details: dict | None = None) -> dict | None:
        with self.lock:
            previous = self.targets().get(name)
            with self._tx() as conn:
                if value is None:
                    conn.execute('DELETE FROM targets WHERE name = %s', (name,))
                else:
                    conn.execute('INSERT INTO targets (name, value, updated_at, updated_by) VALUES (%s,%s,%s,%s) '
                                 'ON CONFLICT (name) DO UPDATE SET value = excluded.value, '
                                 'updated_at = excluded.updated_at, updated_by = excluded.updated_by',
                                 (name, float(value), wall_now(), by))
            self.log_event('target_changed', actor=by, plant_time=plant_time,
                           details={'target': name, 'value': value,
                                    'previous': previous['value'] if previous else None, **(details or {})})
            return self.targets().get(name)

    def acknowledge(self, alert: Alert, by: str, note: str | None = None, plant_time=None,
                    details: dict | None = None) -> tuple[dict, bool]:
        key = (alert.id, iso(alert.raised_at))
        with self.lock:
            if key in self._acks:
                return self._acks[key], False
            self.flush()
            now = wall_now()
            payload = {'note': note, 'phase': alert.phase, 'cycleNumber': alert.cycle_number, **(details or {})}
            try:
                with self._tx() as conn:
                    conn.execute(
                        'INSERT INTO audit_log (recorded_at, plant_time, event, alert_id, alert_raised_at, line, '
                        'object, actor, details) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (now, iso(plant_time), 'acknowledged', alert.id, key[1], alert.line, alert.object, by,
                         json.dumps(json_safe(payload), default=str)))
            except psycopg.errors.UniqueViolation:   # acknowledged by another server process
                with self._tx() as conn:
                    row = conn.execute("SELECT * FROM audit_log WHERE event = 'acknowledged' AND alert_id = %s "
                                       "AND alert_raised_at = %s", key).fetchone()
                self._acks[key] = self._ack(row)
                return self._acks[key], False
            ack = {'by': by, 'recordedAt': now, 'plantTime': iso(plant_time), 'note': note}
            self._acks[key] = ack
            return ack, True

    def _audit_rows(self, alert_id, limit, newest_first, **filters):
        clause, args = self._audit_where(alert_id, **filters)
        query = 'SELECT * FROM audit_log' + clause + ' ORDER BY seq ' + ('DESC' if newest_first else 'ASC')
        if limit is not None:
            query += ' LIMIT ?'
            args.append(int(limit))
        with self.lock:
            self.flush()
            with self._tx() as conn:
                return conn.execute(_pg(query), args).fetchall()

    def audit_count(self, alert_id=None, *, line=None, object_id=None, events=None, since=None, until=None) -> int:
        clause, args = self._audit_where(alert_id, line=line, object_id=object_id, events=events,
                                         since=since, until=until)
        with self.lock:
            self.flush()
            with self._tx() as conn:
                return conn.execute(_pg('SELECT COUNT(*) AS n FROM audit_log' + clause), args).fetchone()['n']

    def audit_facets(self) -> dict:
        with self.lock:
            self.flush()
            with self._tx() as conn:
                objects = conn.execute('SELECT DISTINCT line, object FROM audit_log WHERE object IS NOT NULL '
                                       'ORDER BY line, object').fetchall()
                events = [r['event'] for r in conn.execute('SELECT DISTINCT event FROM audit_log ORDER BY event')]
        return {'objects': [{'line': r['line'], 'objectId': r['object']} for r in objects], 'events': events}

    def runs(self, object_id=None, line=None, limit=100, until=None, since=None, before=None) -> list[dict]:
        where, args = [], []
        for clause, value in (('object = ?', object_id), ('line = ?', line), ('run_end <= ?', iso(until)),
                              ('run_end < ?', iso(before)), ('run_end >= ?', iso(since))):
            if value:
                where.append(clause)
                args.append(value)
        query = 'SELECT * FROM runs' + (' WHERE ' + ' AND '.join(where) if where else '')
        query += ' ORDER BY run_end DESC, line, object LIMIT ?'
        args.append(int(limit))
        with self.lock:
            self.flush()
            with self._tx() as conn:
                rows = conn.execute(_pg(query), args).fetchall()
        return [{'line': r['line'], 'objectId': r['object'], 'cycleNumber': r['cycle_number'], 'start': r['run_start'],
                 'end': r['run_end'], 'status': r['status'], 'alertCount': r['alert_count'],
                 'recordCount': r['record_count'], 'recipes': r['recipes'], 'referenceObject': r['reference_object'],
                 'closedAt': r['closed_at'], 'summary': json.loads(r['summary'])} for r in rows]

    def count(self, table: str) -> int:
        if table not in ('alerts', 'runs', 'audit_log'):
            raise ValueError(table)
        with self.lock:
            self.flush()
            with self._tx() as conn:
                return conn.execute(f'SELECT COUNT(*) AS n FROM {table}').fetchone()['n']
