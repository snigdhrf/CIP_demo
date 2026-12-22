"""Water consumption: the plant's daily water use, from a flow-meter log.

The file (``Settings.water_consumption_file``, e.g. "Water Consumption.xlsx") has one row per
day: ``Date``, ``FM reading`` (the cumulative flow-meter reading at the start of that day) and
``Per Day Consumption`` (the water used that day = the next day's reading - this day's reading). The figures
come from the file as they are. A day whose consumption disagrees with the meter readings is counted in
``mismatches`` so the data can be checked; it is never corrected silently.

The readings have no unit in the file; ``Settings.water_unit`` (``CIP_WATER_UNIT``, default m³) names it.

A day's consumption is only known once the day is over, so only complete days (before the monitor clock's
day) are counted. It is plant-wide: the meter is not split by CIP line.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

COLUMNS = {'Date': 'date', 'FM reading': 'meter', 'Per Day Consumption': 'consumption'}


@dataclass
class WaterConsumption:
    daily: pd.Series                      # date (midnight Timestamp) -> consumption that day
    unit: str = 'm³'
    source_file: str | None = None
    mismatches: list[str] = field(default_factory=list)   # days whose consumption != next reading - reading

    @property
    def first_day(self) -> pd.Timestamp | None:
        return self.daily.index.min() if len(self.daily) else None

    @property
    def last_day(self) -> pd.Timestamp | None:
        return self.daily.index.max() if len(self.daily) else None

    def complete_days(self, clock: pd.Timestamp | None) -> pd.Series:
        """Days already over at ``clock`` (all days when there is no clock)."""
        if clock is None:
            return self.daily
        return self.daily[self.daily.index < clock.normalize()]

    def days(self, clock: pd.Timestamp | None, period: str, since: pd.Timestamp | None = None,
             until: pd.Timestamp | None = None) -> pd.Series:
        """Complete days in a range: ``custom`` = days in [since, until); ``24h`` = the latest complete day;
        ``7d`` = the 7 days before the clock's day; ``all`` = every complete day."""
        done = self.complete_days(clock)
        if period == 'custom':
            return done[(done.index >= since) & (done.index < until)]
        if period == '24h':
            return done.iloc[-1:]
        if period == '7d' and clock is not None:
            return done[done.index >= clock.normalize() - pd.Timedelta(days=7)]
        return done

    def summary(self, clock: pd.Timestamp | None, period: str, since: pd.Timestamp | None = None,
                until: pd.Timestamp | None = None) -> dict:
        picked = self.days(clock, period, since, until)
        total = float(picked.sum())
        return {'available': True, 'unit': self.unit, 'total': round(total, 1), 'days': int(len(picked)),
                'averagePerDay': round(total / len(picked), 1) if len(picked) else None,
                'firstDay': picked.index.min().strftime('%Y-%m-%d') if len(picked) else None,
                'lastDay': picked.index.max().strftime('%Y-%m-%d') if len(picked) else None,
                'dataFrom': self.first_day.strftime('%Y-%m-%d') if self.first_day is not None else None,
                'dataTo': self.last_day.strftime('%Y-%m-%d') if self.last_day is not None else None,
                'sourceFile': self.source_file, 'mismatchedDays': len(self.mismatches)}

    def on(self, day: pd.Timestamp, clock: pd.Timestamp | None = None) -> float | None:
        """Consumption on one day (None when the file has no figure for it or the day is not over yet)."""
        value = self.complete_days(clock).get(day.normalize())
        return None if value is None or pd.isna(value) else float(value)


def load_water_consumption(path: Path, unit: str = 'm³') -> WaterConsumption | None:
    """Read the flow-meter log; None when the file is missing (the metric is then hidden)."""
    path = Path(path)
    if not path.exists():
        logger.info('No water consumption file at %s; the metric is hidden', path)
        return None
    return water_from_frame(read_water_frame(path, path.name), unit, path.name)


def read_water_frame(source, name: str) -> pd.DataFrame:
    """The workbook's Date, FM reading and Per Day Consumption columns, typed (bad values become NaN/NaT)."""
    raw = pd.read_excel(source, sheet_name=0)
    raw.columns = [str(col).strip() for col in raw.columns]   # the sample file's header is 'Date ' (trailing space)
    missing = [col for col in COLUMNS if col not in raw.columns]
    if missing:
        raise ValueError(f'{name}: missing columns {missing} (expected {list(COLUMNS)})')
    df = raw[list(COLUMNS)].rename(columns=COLUMNS)
    df['date'] = pd.to_datetime(df['date'], errors='coerce').dt.normalize()
    df['meter'] = pd.to_numeric(df['meter'], errors='coerce')
    df['consumption'] = pd.to_numeric(df['consumption'], errors='coerce')
    return df


def water_from_frame(df: pd.DataFrame, unit: str = 'm³', source_file: str | None = None) -> WaterConsumption:
    """Daily consumption from typed rows (columns date, meter, consumption) in their original order."""
    df = df[df['date'].notna() & df['consumption'].notna()].sort_values('date', kind='stable')
    df = df.drop_duplicates('date', keep='last')
    from_meter = df['meter'].shift(-1) - df['meter']
    bad = from_meter.notna() & (from_meter - df['consumption']).abs().gt(1e-6)
    mismatches = df.loc[bad, 'date'].dt.strftime('%Y-%m-%d').tolist()
    if mismatches:
        logger.warning('%s: %d day(s) where consumption differs from the meter readings: %s', source_file,
                       len(mismatches), ', '.join(mismatches[:10]))
    return WaterConsumption(daily=df.set_index('date')['consumption'].astype(float), unit=unit,
                            source_file=source_file, mismatches=mismatches)
