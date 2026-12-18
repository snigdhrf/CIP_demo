"""Settings for the CIP alerting backend.

Every value can be overridden here or through environment variables.
Change them here, or pass a modified ``Settings`` to ``run_batch`` / ``LiveMonitor``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# app/cip_alerting/config.py -> product folder that holds demo-data/
PROJECT_DIR = Path(__file__).resolve().parents[2]
# Anonymised demo dataset shipped with the product; point CIP_DATA_DIR at a client's own export instead.
DATA_FOLDER = 'demo-data'


def default_data_dir() -> Path:
    """$CIP_DATA_DIR if set (e.g. /data in Docker), else <product>/demo-data."""
    env = os.environ.get('CIP_DATA_DIR', '').strip()
    return Path(env) if env else PROJECT_DIR / DATA_FOLDER


def default_water_unit() -> str:
    """$CIP_WATER_UNIT: unit of the water consumption file's readings (the file does not say; default m³)."""
    return os.environ.get('CIP_WATER_UNIT', '').strip() or 'm³'


ALIASES_FILE = Path(__file__).resolve().parents[1] / 'rules' / 'object_aliases.json'


def default_object_aliases() -> Path | None:
    """$CIP_OBJECT_ALIASES: 'off' disables the name mapping, a path picks another file,
    empty uses rules/object_aliases.json."""
    env = os.environ.get('CIP_OBJECT_ALIASES', '').strip()
    if env.lower() in ('off', '0', 'false', 'no', 'none'):
        return None
    return Path(env) if env else ALIASES_FILE


def default_align_to_today() -> bool:
    """$CIP_ALIGN_TO_TODAY: 1 moves the replayed data by whole days so it ends today (demos always look current)."""
    return os.environ.get('CIP_ALIGN_TO_TODAY', '').strip().lower() in ('1', 'true', 'yes', 'on')


def default_proposed_rules() -> str:
    """$CIP_PROPOSED_RULES: off, show (default) or alert. See proposed_rules.py."""
    return os.environ.get('CIP_PROPOSED_RULES', '').strip().lower() or 'show'

# Limits used by the validation checks
ACTIVITIES = ('Pre Rinse', 'Caustic', 'Mid Rinse', 'Acid', 'Final Rinse', 'Final Drain')
EXPECTED_RECIPES = frozenset({'Caustic', 'Caustic Acid', 'Acid', 'Final rinse'})
EXPECTED_STEPS = frozenset({'Fill To Tank', 'Fill Circuit', 'Front Mix Zone', 'Circulation',
                            'Empty Tank', 'Heating', 'Start Next Activity'})
VALID_RANGES = {  # physically plausible sensor ranges
    'Return Temp': (-5, 120),
    'Return Conducivity': (0, 250),
    'Supply Flow': (0, 60000),
    'Return Flow': (0, 60000),
}


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=default_data_dir)
    log_pattern: str = 'CIP_Log*.xlsx'
    reference_file_name: str = 'CIP Reference Limits.xlsx'
    # Daily flow-meter log of the plant's water use (water.py); optional: without it the metric is hidden
    water_consumption_file_name: str = 'Water Consumption.xlsx'
    water_unit: str = field(default_factory=default_water_unit)
    # Replay only: shift every date by whole days so the data ends today (weekday pattern kept)
    align_to_today: bool = field(default_factory=default_align_to_today)

    cycle_gap_minutes: float = 30      # a longer gap between records starts a new cycle
    duration_tolerance: float = 0.10   # alert when actual duration > threshold + 10%
    flow_tolerance: float = 0.10       # monitoring guide only; flow does not create alerts

    sample_interval_seconds: int = 60  # devices report once a minute
    min_cycle_records: int = 5
    max_cycle_hours: float = 4

    # Proposed TACT rules (rules/proposed_tact_rules.json), to be confirmed by the plant process team.
    # 'show' = debug panel only; 'alert' = they also raise alerts (changes alert counts: never the default).
    object_aliases_file: Path | None = field(default_factory=default_object_aliases)
    proposed_rules: str = field(default_factory=default_proposed_rules)
    proposed_rules_file: Path | None = None   # None = $CIP_PROPOSED_RULES_FILE or rules/proposed_tact_rules.json
    # Reference workbook to use instead of <data_dir>/<reference_file_name> (multi-tenant server: an empty template
    # for a tenant that has not uploaded its limits yet)
    reference_path: Path | None = None

    @property
    def log_files(self) -> list[Path]:
        return sorted(Path(self.data_dir).glob(self.log_pattern))

    @property
    def object_aliases(self) -> dict[str, str]:
        """Log object -> workbook object, for objects the equipment code cannot match (empty when off)."""
        if self.object_aliases_file is None:
            return {}
        path = Path(self.object_aliases_file)
        if not path.exists():
            raise FileNotFoundError(f'Object alias file not found: {path} (set CIP_OBJECT_ALIASES=off to skip it)')
        import json
        aliases = json.loads(path.read_text()).get('aliases', {})
        if not isinstance(aliases, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items()):
            raise ValueError(f'{path}: "aliases" must map log object names to workbook object names')
        return {k.strip(): v.strip() for k, v in aliases.items()}

    @property
    def water_consumption_file(self) -> Path:
        return Path(self.data_dir) / self.water_consumption_file_name

    @property
    def reference_file(self) -> Path:
        if self.reference_path is not None:
            return Path(self.reference_path)
        return Path(self.data_dir) / self.reference_file_name
