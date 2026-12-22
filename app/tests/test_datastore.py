"""Tenant data in PostgreSQL: an imported upload must give the engine exactly what the file gave.

Uses the demo workbooks (docker-compose mounts ./demo-data at /seed-data in the tests container); skipped when they
are not there.
"""
from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest

from cip_alerting.api import FileSource
from cip_alerting.config import Settings
from cip_alerting.simulator import readings_from_logs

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
    file_logs, file_report = from_files.logs()
    db_logs, db_report = from_db.logs()
    assert readings_from_logs(file_logs) == readings_from_logs(db_logs)
    keep = ['Source File', 'Line', 'Line From Header', 'Rows Read', 'Rows Without Timestamp',
            'Values Lost In Numeric Conversion']
    pd.testing.assert_frame_equal(file_report[keep].reset_index(drop=True), db_report[keep].reset_index(drop=True),
                                  check_dtype=False)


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


def test_a_tenant_without_a_reference_runs_on_an_empty_one(alpha, data):
    reference = data.source(alpha['tenant'].schema, Settings()).reference()
    assert reference.thresholds.empty and reference.match('C11T01-Raw Milk Silo 1') is None
