"""Zero-lookahead Fixed-Range Volume Profile (FRVP) engine for Value Sweep."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

import numpy as np
import pandas as pd

VOL_SCALE = 10_000


@dataclass(frozen=True)
class FRVPSnapshot:
    """Strictly causal FRVP result for a lookback window ending strictly before an evaluation bar."""

    poc: float
    val: float
    vah: float
    midpoint: float
    width_pct: float
    slope: Optional[float] = None


def compute_frvp_slice(
    lows: np.ndarray,
    highs: np.ndarray,
    volumes: np.ndarray,
    va_pct: float = 0.90,
    bin_pct: float = 0.001,
) -> Optional[tuple[float, float, float]]:
    """Compute exact (POC, VAL, VAH) on a contiguous slice of closed candles.

    Matches trading_lab.engine.indicators.compute_frvp_slice 1:1 using global log-price bins
    (bin = floor(log(price) / log(1 + bin_pct))) and O(N + B) diff-array accumulation.
    """
    n = int(lows.shape[0])
    if n == 0:
        return None

    log_step = math.log(1.0 + bin_pct)
    lo_bins = np.floor(np.log(lows) / log_step).astype(np.int64)
    hi_bins = np.maximum(np.floor(np.log(highs) / log_step).astype(np.int64), lo_bins)
    spans = (hi_bins - lo_bins + 1).astype(np.int64)
    vpb = np.maximum(np.rint((volumes * VOL_SCALE) / spans).astype(np.int64), 0)

    min_b = int(lo_bins.min())
    max_b = int(hi_bins.max())
    nb = max_b - min_b + 1

    diff = np.zeros(nb + 1, dtype=np.int64)
    np.add.at(diff, lo_bins - min_b, vpb)
    np.add.at(diff, hi_bins - min_b + 1, -vpb)
    hist = np.cumsum(diff[:-1])

    total_vol = int(np.sum(vpb * spans))
    if total_vol <= 0:
        return None

    best_b = int(np.argmax(hist))
    target = total_vol * va_pct
    va_v = int(hist[best_b])
    left = best_b
    right = best_b
    while va_v < target and (left > 0 or right < nb - 1):
        vl = int(hist[left - 1]) if left > 0 else -1
        vr = int(hist[right + 1]) if right < nb - 1 else -1
        if vr >= vl:
            right += 1
            va_v += vr
        else:
            left -= 1
            va_v += vl

    poc = 0.5 * (
        math.exp((min_b + best_b) * log_step)
        + math.exp((min_b + best_b + 1) * log_step)
    )
    val = math.exp((min_b + left) * log_step)
    vah = math.exp((min_b + right + 1) * log_step)
    return poc, val, vah


def compute_weekly_frvp_snapshot(
    df_5m: pd.DataFrame,
    end_pos: int,
    ref_price: float,
    va_bars: int = 2016,
    slope_bars: int = 864,
    va_pct: float = 0.90,
    bin_pct: float = 0.001,
) -> Optional[FRVPSnapshot]:
    """Compute strictly causal FRVP + midpoint slope on [end_pos - va_bars, end_pos).

    Bars at index >= `end_pos` are NEVER accessed (strict zero-lookahead guarantee).
    """
    if df_5m.empty or end_pos < va_bars or end_pos > len(df_5m) or ref_price <= 0.0:
        return None

    lows = df_5m["low"].to_numpy(dtype=np.float64)
    highs = df_5m["high"].to_numpy(dtype=np.float64)
    vols = df_5m["volume"].to_numpy(dtype=np.float64)

    cur = compute_frvp_slice(
        lows[end_pos - va_bars : end_pos],
        highs[end_pos - va_bars : end_pos],
        vols[end_pos - va_bars : end_pos],
        va_pct=va_pct,
        bin_pct=bin_pct,
    )
    if cur is None:
        return None

    poc, val, vah = cur
    mid = 0.5 * (val + vah)
    width_pct = (vah - val) / ref_price * 100.0

    slope: Optional[float] = None
    if slope_bars > 0:
        prev_end = end_pos - slope_bars
        if prev_end >= va_bars:
            prev = compute_frvp_slice(
                lows[prev_end - va_bars : prev_end],
                highs[prev_end - va_bars : prev_end],
                vols[prev_end - va_bars : prev_end],
                va_pct=va_pct,
                bin_pct=bin_pct,
            )
            if prev is not None:
                prev_mid = 0.5 * (prev[1] + prev[2])
                if prev_mid > 0.0:
                    slope = (mid - prev_mid) / prev_mid

    return FRVPSnapshot(
        poc=poc,
        val=val,
        vah=vah,
        midpoint=mid,
        width_pct=width_pct,
        slope=slope,
    )
