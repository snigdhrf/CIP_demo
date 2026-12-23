"""Tenant data in PostgreSQL: an imported upload must give the engine exactly what the file gave.

Uses the demo workbooks (docker-compose mounts ./demo-data at /seed-data in the tests container); skipped when they
are not there.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pandas as pd
import pytest

from cip_alerting.api import FileSource, ModeError, ReplayService
from cip_alerting.config import Settings

DEMO = Path(os.environ.get('DEMO_DATA_DIR', '/seed-data'))
pytestmark = pytest.mark.skipif(not (DEMO / 'CIP Reference Limits.xlsx').is_file(), reason='demo data not mounted')


@pytest.fixture(scope='module')
def gamma(platform, data):
    tenant = platform.create_tenant({'name': 'Gamma Demo', 'code': 'gamma',
                                     'admin': {'username': 'admin', 'displayName': 'Gamma Admin',
                                               'password': 'secret123'}})
    imported = data.import_folder(tenant.schema, DEMO)
    assert 'CIP Reference Limits.xlsx' in imported
    return tenant


@pytest.fixture(scope='module')
def sources(gamma, data):
    settings = Settings(data_dir=DEMO, object_aliases_file=None, align_to_today=False)
    return FileSource(settings), data.source(gamma.schema, settings)


def test_registry_lists_every_upload_with_its_row_count(gamma, data):
    files = {f['name']: f for f in data.list_data(gamma.schema)}
    on_disk = {p.name for p in DEMO.iterdir() if p.suffix in ('.xlsx', '.json')}
    assert set(files) == on_disk
    assert files['CIP_Log-CIP-1.xlsx']['kind'] == 'cip_log' and files['CIP_Log-CIP-1.xlsx']['rows'] > 1000
    assert files['CIP Reference Limits.xlsx']['kind'] == 'reference'


def test_readings_match_the_workbooks(sources):
    from_files, from_db = sources
    files, stream = from_files.feed(), from_db.feed()
    # repr: missing numbers are NaN, which never compares equal
    assert [repr(r) for r in stream.stream()] == [repr(r) for r in files.stream()]
    assert (len(stream), stream.start, stream.end, stream.objects) == (len(files), files.start, files.end,
                                                                       files.objects)


def _service(source, **kwargs) -> ReplayService:
    return ReplayService(source.settings, source=source, speed=0, **kwargs)


def _wait(service, *states, timeout=60):
    end = time.monotonic() + timeout
    while service.state not in states:
        assert time.monotonic() < end and service.state != 'error', service.state
        time.sleep(0.02)


def test_streamed_replay_shows_the_same_figures_without_keeping_readings(sources):
    a, b = (_service(s) for s in sources)
    a._replay_once()
    b._replay_once()
    assert a.monitor.alerts and a.monitor.alerts.keys() == b.monitor.alerts.keys()

    def without_status(data):
        return {k: v for k, v in data.items() if k != 'status'}
    assert without_status(a.lines('all', 60)) == without_status(b.lines('all', 60))
    for alert_id in a.monitor.alerts:
        x, y = a.alert_detail(alert_id), b.alert_detail(alert_id)
        assert repr((x['trends'], x['cycle'])) == repr((y['trends'], y['cycle'])), alert_id
    kept = {id(c): len(c.readings) for c in b.monitor.alert_cycles.values() if c.end is not None}
    assert kept and not any(kept.values())


def test_replay_waits_for_the_button_and_resumes(sources):
    _, source = sources
    service = _service(source, autoplay=False)
    service.start_at = service.data_end - pd.Timedelta(days=2)
    service.start()
    try:
        _wait(service, 'paused')
        clock = service.monitor.clock
        assert clock <= service.start_at and service.monitor.alerts and service.status()['playing'] is False
        time.sleep(0.3)
        assert service.monitor.clock == clock
        service.speed = 6000   # slow enough to stop in the middle
        assert service.start_replay('Olivia')['playing'] is True
        time.sleep(0.5)
        service.stop_replay('Olivia')
        _wait(service, 'paused')
        time.sleep(0.1)
        middle = service.monitor.clock
        assert clock < middle < service.data_end
        time.sleep(0.2)
        assert service.monitor.clock == middle
        service.speed = 0
        service.start_replay()
        _wait(service, 'finished')
        assert service.monitor.clock == service.data_end and service.status()['playing'] is False
        total = len(service.monitor.alerts)
        service.start_replay()   # "Replay again"
        _wait(service, 'finished')
        assert service.replay_count == 1 and len(service.monitor.alerts) == total
        events = [e['event'] for e in service.audit(50)['entries']]
        assert events.count('replay_started') == 3 and events.count('replay_stopped') == 1
    finally:
        service.stop()
    assert not service._thread.is_alive()


def test_replay_stops_itself_after_the_time_limit(sources):
    _, source = sources
    service = _service(source, autoplay=False, max_play_minutes=0.5 / 60)
    service.start_at, service.speed = service.data_end - pd.Timedelta(days=2), 600
    service.start()
    try:
        _wait(service, 'paused')
        assert service.start_replay()['stopsInSeconds'] is not None
        _wait(service, 'paused', timeout=5)
        assert service.monitor.clock < service.data_end
        stopped = next(e for e in service.audit(5)['entries'] if e['event'] == 'replay_stopped')
        assert stopped['details']['reason'] == 'time limit'
    finally:
        service.stop()


def test_the_stream_waits_for_the_database(sources, monkeypatch):
    import threading

    import psycopg
    _, source = sources
    feed, real, failures = source.feed(), None, [2]
    real = feed._next_time
    monkeypatch.setattr(feed, 'RETRY_SECONDS', 0.01)

    def flaky(after):
        if failures[0]:
            failures[0] -= 1
            raise psycopg.OperationalError('server closed the connection')
        return real(after)
    monkeypatch.setattr(feed, '_next_time', flaky)
    assert next(feed.stream(threading.Event())).timestamp == feed.start


def test_reference_limits_match_the_workbook(sources):
    from_files, from_db = sources
    a, b = from_files.reference(), from_db.reference()
    cols = ['Object', 'Object Key', 'Pre Rinse Threshold (min)', 'Caustic Threshold (min)', 'Acid Threshold (min)',
            'Final Rinse Total Time (min)', 'Supply Flow Threshold (L/hr)', 'Return Flow Threshold (L/hr)']
    pd.testing.assert_frame_equal(a.thresholds[cols], b.thresholds[cols], check_dtype=False)
    assert a.proposed_timer_change == b.proposed_timer_change
    for obj in a.thresholds['Object']:
        assert a.limits_for(obj) == pytest.approx(b.limits_for(obj), nan_ok=True)


def test_water_and_site_match_the_files(sources):
    from_files, from_db = sources
    a, b = from_files.water(), from_db.water()
    pd.testing.assert_series_equal(a.daily, b.daily, check_names=False, check_freq=False)
    assert a.mismatches == b.mismatches
    assert from_files.site() == from_db.site()


def test_proposed_rules_come_from_the_database(sources):
    _, from_db = sources
    rules = from_db.rule_set()
    assert rules is not None and rules.rules and 'rule_sets' in rules.source


def test_removing_an_upload_removes_its_rows(gamma, data, db):
    data.delete_data(gamma.schema, 'Water Consumption.xlsx')
    with db.tenant_tx(gamma.schema) as conn:
        assert conn.execute('SELECT count(*) AS n FROM water_consumption').fetchone()['n'] == 0
    assert data.source(gamma.schema, Settings()).water() is None
    data.save_data(gamma.schema, 'Water Consumption.xlsx', (DEMO / 'Water Consumption.xlsx').read_bytes())
    with db.tenant_tx(gamma.schema) as conn:
        assert conn.execute('SELECT count(*) AS n FROM water_consumption').fetchone()['n'] > 0


def test_an_unreadable_upload_is_refused_and_changes_nothing(gamma, data):
    before = data.list_data(gamma.schema)
    with pytest.raises(ValueError):
        data.save_data(gamma.schema, 'CIP Reference Limits.xlsx', b'PK\x03\x04 not really a workbook')
    with pytest.raises(ValueError):
        data.save_data(gamma.schema, 'site.json', b'{not json')
    assert data.list_data(gamma.schema) == before


def test_an_imported_workbook_is_not_parsed_again(gamma, data, monkeypatch):
    monkeypatch.setattr(data, 'save_data', lambda *a, **k: pytest.fail('parsed again'))
    assert data.import_folder(gamma.schema, DEMO) == []


def test_a_live_tenant_has_no_replay(alpha, engines, client):
    with pytest.raises(ModeError):
        engines.get(alpha['tenant'].id).start_replay()
    assert client.post('/api/replay', {'action': 'start'}, alpha['operator'])[0] == 409
    assert client.post('/api/replay', {'action': 'dance'}, alpha['operator'])[0] == 400
    assert client.post('/api/replay', {'action': 'start'}, alpha['viewer'])[0] == 403


def test_status_carries_the_page_frame_figures(alpha, client):
    for path in ('/api/status?period=7d', '/api/lines?period=7d', '/api/overview?period=7d', '/api/runs?period=7d'):
        status, body = client.get(path, alpha['viewer'])
        frame = body if path.startswith('/api/status') else body['status']
        assert status == 200 and {'clock', 'state', 'unacknowledgedAlerts', 'recentAlerts'} <= frame.keys(), path


def test_refresh_interval_comes_from_the_environment(monkeypatch, alpha, client):
    from cip_alerting.tenancy.server import refresh_seconds
    for raw, expected in (('', 15), ('30', 30), ('0', 1), ('abc', 15)):
        monkeypatch.setenv('UI_REFRESH_SECONDS', raw)
        assert refresh_seconds() == expected
    monkeypatch.setenv('REPLAY_REFRESH_SECONDS', '5')
    assert refresh_seconds('REPLAY_REFRESH_SECONDS', 1) == 5
    monkeypatch.delenv('REPLAY_REFRESH_SECONDS')
    assert refresh_seconds('REPLAY_REFRESH_SECONDS', 1) == 1
    page = client.get(f"/{alpha['tenant'].url_id}/")[1].decode()
    assert 'window.__REFRESH__ = 15;' in page and 'window.__REPLAY_REFRESH__ = 1;' in page


def test_a_tenant_without_a_reference_runs_on_an_empty_one(alpha, data):
    reference = data.source(alpha['tenant'].schema, Settings()).reference()
    assert reference.thresholds.empty and reference.match('C11T01-Raw Milk Silo 1') is None
