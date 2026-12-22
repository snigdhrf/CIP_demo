"""Load CIP station log workbooks.

Each workbook has a report header (line name, date range), column names on
Excel row 14, a units row, then one record per minute.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Iterable

import pandas as pd

REQUIRED_COLUMNS = [
    'Date Time', 'Object', 'Recipe', 'Activity', 'Step',
    'Time In Seconds', 'Temp SP', 'Return Temp', 'Supply Flow',
    'Return Flow', 'Min Return Flow SP', 'Return Conducivity',
    'Caustic SP', 'Acid SP', 'Final Rinse Cond. SP', 'Flip',
]
TEXT_COLUMNS = REQUIRED_COLUMNS[1:5]
NUMERIC_COLUMNS = REQUIRED_COLUMNS[5:]
HEADER_ROW = 13  # Excel row 14 (0-based index)
logger = logging.getLogger(__name__)
LINE_PATTERN = re.compile(r'Line\s*:\s*([^ ]+)', flags=re.I)


def read_log(path, name: str | None = None) -> tuple[pd.DataFrame, dict]:
    """Read one log workbook. Returns the records and load statistics for the checks.

    ``path`` is a file path or a binary file object (an upload); ``name`` is then the workbook's file name."""
    if name is None:
        path = Path(path)
        name = path.name
    raw = pd.read_excel(path, sheet_name=0, header=None)
    header_text = ' '.join(raw.head(HEADER_ROW).astype(str).stack())
    line_match = LINE_PATTERN.search(header_text)
    line = line_match.group(1) if line_match else Path(name).stem

    df = raw.iloc[HEADER_ROW + 1:].set_axis(raw.iloc[HEADER_ROW], axis=1)
    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise ValueError(f'{name}: header row {HEADER_ROW + 1} is missing columns {missing}')
    df = df[REQUIRED_COLUMNS].copy()
    rows_read = len(df)

    df['Date Time'] = pd.to_datetime(df['Date Time'], errors='coerce')
    df = df[df['Date Time'].notna()].copy()  # drops the units row and blank rows
    values_lost = 0
    for col in NUMERIC_COLUMNS:
        had_value = df[col].notna()
        df[col] = pd.to_numeric(df[col], errors='coerce')
        values_lost += int((had_value & df[col].isna()).sum())

    df['Line'] = line
    df['Source File'] = name
    df['Excel Row'] = df.index + 1  # row in the source workbook, for tracing values back
    stats = {'Source File': name, 'Line': line, 'Line From Header': bool(line_match),
             'Rows Read': rows_read, 'Rows Without Timestamp': rows_read - len(df),
             'Values Lost In Numeric Conversion': values_lost}
    return df, stats


def load_logs(paths: Iterable[Path]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Read and combine every log file. Returns (logs, load_report).

    A file that cannot be read at all (e.g. a truncated download that is not a valid workbook) is skipped and
    reported: its load-report row has 'Read Error' set and the 'Every log file could be read' check fails.
    Only when no file can be read does this raise."""
    paths = list(paths)
    if not paths:
        raise FileNotFoundError('No CIP log files given')
    frames, stats = [], []
    for path in paths:
        try:
            frame, stat = read_log(path)
        except Exception as err:   # noqa: BLE001 - any unreadable file is reported the same way
            logger.warning('Skipped log file %s: %s', Path(path).name, err)
            stats.append({'Source File': Path(path).name, 'Line': None, 'Line From Header': False, 'Rows Read': 0,
                          'Rows Without Timestamp': 0, 'Values Lost In Numeric Conversion': 0,
                          'Read Error': f'{type(err).__name__}: {err}'})
            continue
        frames.append(frame)
        stats.append({**stat, 'Read Error': None})
    if not frames:
        raise ValueError('None of the CIP log files could be read: '
                         + '; '.join(f"{s['Source File']} ({s['Read Error']})" for s in stats))
    return combine_logs(frames), pd.DataFrame(stats)


def combine_logs(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """One frame of every log record, ordered by line, object and time."""
    logs = pd.concat(frames, ignore_index=True)
    return logs.sort_values(['Line', 'Object', 'Date Time']).reset_index(drop=True)
