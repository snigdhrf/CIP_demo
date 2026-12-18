"""Water drainage: how much water left a tank during its Empty Tank steps.

While a CIP step is ``Empty Tank`` the tank is draining, and the return flow (L/h) is the rate it drains at.
The devices report once every ``interval_seconds`` (60 s), so each reading stands for
``return flow x interval / 3600`` litres. Only readings whose return flow makes sense count: above zero and
within the plausible sensor range (the same range the data-quality checks use). A zero, negative or missing
flow adds nothing.

The batch pipeline (``cycles.build_cycle_results``) and the live monitor use these same functions, so a
replay drains exactly as many litres as the batch run (tests/test_parity.py).
"""
from __future__ import annotations

import math

import pandas as pd

from .config import VALID_RANGES

DRAIN_STEP = 'Empty Tank'
DRAINED_COLUMN = 'Water Drained (L)'
MAX_RETURN_FLOW = VALID_RANGES['Return Flow'][1]


def drained_litres(step: str | None, return_flow: float, interval_seconds: float) -> float:
    """Litres drained by one reading (0 when it is not an Empty Tank reading or the flow is not plausible)."""
    if step != DRAIN_STEP or return_flow is None:
        return 0.0
    try:
        flow = float(return_flow)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(flow) or not 0 < flow <= MAX_RETURN_FLOW:
        return 0.0
    return flow * interval_seconds / 3600


def drained_series(logs: pd.DataFrame, interval_seconds: float) -> pd.Series:
    """Litres drained by each log row (vectorised ``drained_litres``)."""
    flow = pd.to_numeric(logs['Return Flow'], errors='coerce')
    counts = logs['Step'].eq(DRAIN_STEP) & flow.gt(0) & flow.le(MAX_RETURN_FLOW)
    return (flow * interval_seconds / 3600).where(counts, 0.0)
