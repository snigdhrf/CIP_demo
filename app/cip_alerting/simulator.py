"""Replay the CIP log files as if each object were an IoT device pinging every 60 seconds.

Readings are released in time order, grouped into one "ping" per minute. Each
ping is fed to a ``LiveMonitor``; idle cycles are closed after every ping.
Swap ``readings_from_logs`` for a real feed (MQTT, OPC UA, HTTP) later; the
monitor only needs ``Reading`` objects.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator

import pandas as pd

from .config import Settings
from .live import LiveMonitor
from .loader import load_logs
from .models import Event, Reading


def readings_from_logs(logs: pd.DataFrame) -> list[Reading]:
    """Every log record as a Reading, oldest first."""
    ordered = logs.sort_values(['Date Time', 'Line', 'Object'], kind='stable')
    return [Reading.from_row(row) for row in ordered.to_dict('records')]


def load_readings(settings: Settings | None = None) -> list[Reading]:
    return load_readings_with_report(settings)[0]


def load_readings_with_report(settings: Settings | None = None) -> tuple[list[Reading], pd.DataFrame]:
    """Readings plus the per-file load report (which shows log files that could not be read)."""
    settings = settings or Settings()
    logs, report = load_logs(settings.log_files)
    return prepare_readings(logs, report, settings)


def prepare_readings(logs: pd.DataFrame, report: pd.DataFrame,
                     settings: Settings) -> tuple[list[Reading], pd.DataFrame]:
    """Readings from loaded log records (files or database), shifted to end today when the settings say so."""
    report.attrs['shiftDays'] = 0
    if settings.align_to_today and len(logs):
        # Demo: move every reading by whole days so the data ends today (weekdays and times of day keep their pattern)
        shift = pd.Timestamp.now().normalize() - logs['Date Time'].max().normalize()
        logs['Date Time'] = logs['Date Time'] + shift
        report.attrs['shiftDays'] = int(shift.days)
    return readings_from_logs(logs), report


class ListFeed:
    """Replay readings held in memory (log files: single-site server, batch runs).

    A feed is what ``ReplayService`` replays. The multi-tenant server uses ``datastore.DbFeed`` instead, which has
    the same attributes but reads from PostgreSQL a few hours at a time."""
    load_cycle = None   # cycles keep their own readings (see LiveMonitor.load_readings)

    def __init__(self, readings: list[Reading], shift_days: int = 0, skipped: list[dict] | None = None):
        self.readings, self.shift_days, self.skipped = readings, shift_days, skipped or []
        self.start = readings[0].timestamp if readings else None
        self.end = readings[-1].timestamp if readings else None
        self.objects = {(r.line, r.object) for r in readings if r.line is not None and r.object is not None}

    def __len__(self) -> int:
        return len(self.readings)

    def stream(self, stop=None) -> Iterator[Reading]:
        return iter(self.readings)


def pings(readings: Iterable[Reading], interval_seconds: int = 60) -> Iterator[tuple[pd.Timestamp, list[Reading]]]:
    """Group time-ordered readings into one batch per interval."""
    batch: list[Reading] = []
    slot = None
    freq = f'{interval_seconds}s'
    for reading in readings:
        reading_slot = reading.timestamp.floor(freq)
        if slot is not None and reading_slot != slot:
            yield slot, batch
            batch = []
        slot = reading_slot
        batch.append(reading)
    if batch:
        yield slot, batch


class Simulator:
    """Feed readings to a monitor ping by ping.

    speed: None = as fast as possible; 1 = real time (60 s per ping); 60 = one ping per second.
    """

    def __init__(self, monitor: LiveMonitor, readings: Iterable[Reading],
                 interval_seconds: int = 60, speed: float | None = None):
        self.monitor = monitor
        self.readings = readings
        self.interval_seconds = interval_seconds
        self.speed = speed

    def run(self, on_event: Callable[[Event], None] | None = None, until: pd.Timestamp | None = None,
            max_pings: int | None = None, flush: bool = False) -> list[Event]:
        events: list[Event] = []

        def emit(new_events):
            events.extend(new_events)
            if on_event:
                for event in new_events:
                    on_event(event)

        for count, (slot, batch) in enumerate(pings(self.readings, self.interval_seconds), start=1):
            if until is not None and slot > until:
                break
            for reading in batch:
                emit(self.monitor.ingest(reading))
            emit(self.monitor.close_idle(slot + pd.Timedelta(seconds=self.interval_seconds)))
            if max_pings is not None and count >= max_pings:
                break
            if self.speed:
                time.sleep(self.interval_seconds / self.speed)
        if flush:
            emit(self.monitor.flush())
        return events
