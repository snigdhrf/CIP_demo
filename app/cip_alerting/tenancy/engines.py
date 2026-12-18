"""One CIP engine (``ReplayService``) per active tenant, each with its own store, data folder and monitor.

A tenant with CIP_Log*.xlsx files in its data folder replays them (like the single-site demo); a tenant without
log files runs in live mode and takes readings from its gateways (POST /api/readings with a gateway token).
A tenant that has not uploaded ``CIP Reference Limits.xlsx`` yet runs on an empty template: every asset shows as
not monitored until the workbook is uploaded and the engine reloaded from the platform console.

Engines start in background threads (the demo's workbooks take a few seconds to load); until one is ready the
API answers 503 with ``{"starting": true}`` and the page retries.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from ..api import ReplayService
from ..config import Settings
from ..notify import Notifier
from .db import Database
from .files import FileStore
from .pgstore import PgStore
from .platform import SEED_DIR, Tenant

logger = logging.getLogger(__name__)

EMPTY_REFERENCE = SEED_DIR / 'empty-reference.xlsx'


def _env(name: str, default: str = '') -> str:
    return os.environ.get(name, '').strip() or default


class NotReady(Exception):
    def __init__(self, error: str | None = None):
        super().__init__(error or 'starting')
        self.error = error


@dataclass
class Slot:
    tenant_id: str
    service: ReplayService | None = None
    error: str | None = None
    thread: threading.Thread | None = None
    generation: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


class Engines:
    def __init__(self, db: Database, files: FileStore):
        self.db, self.files = db, files
        self.slots: dict[str, Slot] = {}
        self.lock = threading.Lock()
        self.speed = float(_env('CIP_SPEED', '60'))
        self.start = _env('CIP_START')
        self.stale_after = float(_env('CIP_STALE_AFTER_SECONDS', '180'))

    def build(self, tenant: Tenant) -> ReplayService:
        data_dir = self.files.data_dir(tenant.schema)
        aliases = data_dir / 'object_aliases.json'
        has_reference = (data_dir / Settings.reference_file_name).is_file()
        settings = Settings(data_dir=data_dir, object_aliases_file=aliases if aliases.is_file() else None,
                            reference_path=None if has_reference else EMPTY_REFERENCE)
        mode = 'replay' if settings.log_files else 'live'
        store = PgStore(self.db, tenant.schema)
        # Teams / email settings from the environment belong to the pre-onboarded demo tenant only.
        notifier = Notifier.from_env(store=store) if tenant.seeded else Notifier(store=store)
        service = ReplayService(settings, speed=self.speed, loop=True, mode=mode, store=store, ingest_token=None,
                                notifier=notifier, stale_after_seconds=self.stale_after)
        service.site = {**service.site, 'product': tenant.name}
        if mode == 'replay':
            service.start_at = pd.Timestamp(self.start) if self.start else service.data_end - pd.Timedelta(days=2)
        if mode == 'replay' and tenant.seeded:   # the demo opens with most of its backlog already reviewed
            service.backlog_reviewed = float(_env('DEMO_BACKLOG_REVIEWED', '0.7') or 0)
        service.tenant_id = tenant.id
        return service.start()

    def _run(self, tenant: Tenant, slot: Slot, generation: int) -> None:
        try:
            service = self.build(tenant)
        except Exception as exc:   # a bad workbook must not take the other tenants down
            logger.exception('Engine for %s failed to start', tenant.schema)
            with slot.lock:
                if slot.generation == generation:
                    slot.error = f'{type(exc).__name__}: {exc}'
            return
        with slot.lock:
            if slot.generation != generation:   # reloaded or stopped while loading
                service.stop()
                return
            slot.service, slot.error = service, None
        logger.info('Engine for %s ready (%s mode)', tenant.schema, service.mode)

    def launch(self, tenant: Tenant) -> None:
        """Start (or restart) the tenant's engine in the background."""
        with self.lock:
            slot = self.slots.setdefault(tenant.id, Slot(tenant.id))
        with slot.lock:
            old, slot.service, slot.error = slot.service, None, None
            slot.generation += 1
            generation = slot.generation
            slot.thread = threading.Thread(target=self._run, args=(tenant, slot, generation),
                                           name=f'engine-{tenant.code}', daemon=True)
            slot.thread.start()
        if old is not None:
            old.stop()

    def stop(self, tenant_id: str) -> None:
        with self.lock:
            slot = self.slots.pop(tenant_id, None)
        if slot is None:
            return
        with slot.lock:
            slot.generation += 1
            old, slot.service = slot.service, None
        if old is not None:
            old.stop()

    def get(self, tenant_id: str) -> ReplayService:
        slot = self.slots.get(tenant_id)
        if slot is None:
            raise NotReady()
        if slot.service is None:
            raise NotReady(slot.error)
        return slot.service

    def state(self, tenant_id: str) -> dict:
        slot = self.slots.get(tenant_id)
        if slot is None:
            return {'state': 'stopped'}
        if slot.service is None:
            return {'state': 'error' if slot.error else 'starting', 'error': slot.error}
        return {'state': slot.service.state, 'mode': slot.service.mode}

    def wait_ready(self, tenant_id: str, timeout: float = 120.0) -> ReplayService:
        slot = self.slots[tenant_id]
        if slot.thread is not None:
            slot.thread.join(timeout)
        return self.get(tenant_id)

    def stop_all(self) -> None:
        for tenant_id in list(self.slots):
            self.stop(tenant_id)
