"""Statistical lead-lag screen across ALL liquid markets (no name matching).

Finds pairs where market i's price changes predict market j's *later* price
changes: the signature of a lagging market. Catches relationships entity
linking can't see (CPI vs Fed-cut markets, a candidate's primary odds vs
general-election odds, BTC range vs BTC above/below, ...).

Method
------
1. Hourly mids for the N most active markets over `days`, in logit units,
   first-differenced. Columns with too few real moves are dropped (sparse
   series produce spurious correlations from a couple of joint jumps).
2. For lags k = 0..K: C_k = corr(dx_i(t), dx_j(t+k)) for every (i, j) at
   once via one matrix product per lag.
3. A pair qualifies if its best lagged correlation (k >= 1) clears a
   z-threshold sized for the number of tests, holds with the same sign in
   each half of the sample, keeps at least half its size after dropping
   its 5 largest joint moves (kills "three coincident jumps" artefacts), and
   is stronger than the reverse direction.

Hourly bars cannot see lags shorter than an hour. Use the screen to find
*which* pairs to watch, then measure the real lag on minute bars
(``python -m statarb.scan pair --period 1``).
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, asdict
from typing import Optional

import numpy as np
import pandas as pd

from .entities import EntityIndex
from .history import logit
from .universe import Market

log = logging.getLogger("statarb.screen")


@dataclass
class LeadLag:
    leader: str
    follower: str
    leader_label: str
    follower_label: str
    lag_h: int
    corr_lag: float          # corr(d leader(t), d follower(t+lag))
    z_lag: float
    corr_0: float            # contemporaneous corr
    corr_reverse: float      # best corr in the other direction (follower leads)
    first_half: float
    second_half: float
    n: int
    same_event: bool
    linked_entity: str
    leader_category: str
    follower_category: str

    def to_dict(self) -> dict:
        return asdict(self)


def _standardize(x: np.ndarray) -> np.ndarray:
    x = x - np.nanmean(x, axis=0)
    sd = np.nanstd(x, axis=0)
    sd[sd == 0] = np.nan
    return np.nan_to_num(x / sd)


def lag_corr(X: np.ndarray, k: int) -> np.ndarray:
    """C[i, j] = corr(X[t, i], X[t + k, j]) for standardized X (T x N)."""
    T = X.shape[0]
    if k == 0:
        return (X.T @ X) / T
    return (X[:-k].T @ X[k:]) / (T - k)


def screen(panel: pd.DataFrame, markets: dict[str, Market], ix: Optional[EntityIndex] = None,
           max_lag: int = 6, min_moves: int = 15, z_min: Optional[float] = None,
           include_same_event: bool = False, top: int = 500, drop_top: int = 5,
           robust_frac: float = 0.5) -> list[LeadLag]:
    # Keep markets with enough real moves.
    P = panel.ffill()
    dX = pd.DataFrame(np.diff(logit(P.values), axis=0), columns=P.columns)
    dX[P.iloc[1:].isna().values | P.iloc[:-1].isna().values] = np.nan
    moves = (dX.abs() > 1e-9).sum()
    keep = moves[moves >= min_moves].index.tolist()
    dX = dX[keep]
    N, T = len(keep), len(dX)
    if N < 2 or T < 4 * max_lag:
        log.warning("screen: not enough data (N=%d, T=%d)", N, T)
        return []
    n_tests = N * (N - 1) * max_lag
    if z_min is None:
        # Bonferroni-style two-sided threshold for this many tests (~4.5-6).
        z_min = max(3.5, math.sqrt(2 * math.log(max(n_tests, 10))))
    log.info("screen: %d markets x %d bars, %d tests, z_min=%.2f", N, T, n_tests, z_min)

    X = _standardize(dX.values.astype(float))
    half = T // 2
    Xa, Xb = _standardize(dX.values[:half]), _standardize(dX.values[half:])

    C0 = lag_corr(X, 0)
    lags = [lag_corr(X, k) for k in range(1, max_lag + 1)]
    L = np.stack(lags)                         # (K, N, N)
    best_k = np.abs(L).argmax(axis=0)          # (N, N)
    best = np.take_along_axis(L, best_k[None], axis=0)[0]
    z = best * np.sqrt(T - (best_k + 1))
    np.fill_diagonal(z, 0)

    ev = {t: markets[t].event_ticker if t in markets else t for t in keep}
    ii, jj = np.where(np.abs(z) >= z_min)
    order = np.argsort(-np.abs(z[ii, jj]))
    out: list[LeadLag] = []
    for o in order:
        i, j = int(ii[o]), int(jj[o])
        ti, tj = keep[i], keep[j]
        same = ev[ti] == ev[tj]
        if same and not include_same_event:
            continue
        k = int(best_k[i, j]) + 1
        ca = float(lag_corr(Xa, k)[i, j]) if half > 2 * k else float("nan")
        cb = float(lag_corr(Xb, k)[i, j]) if T - half > 2 * k else float("nan")
        r = float(best[i, j])
        # Stability: same sign in both halves, each at least modestly sized.
        if not (np.sign(ca) == np.sign(r) == np.sign(cb)) or min(abs(ca), abs(cb)) < abs(r) / 3:
            continue
        # Robustness: sparse markets move in a few jumps, and NFL markets all
        # jump on Sundays at fixed kickoff times, so a handful of coincident
        # jumps can fake a big lagged correlation. Drop the `drop_top` largest
        # contributions and require most of the correlation to survive.
        prod = X[:-k, i] * X[k:, j]
        if drop_top:
            trimmed = np.delete(prod, np.argsort(-np.abs(prod))[:drop_top])
            r_trim = float(trimmed.sum() / (T - k))
            if np.sign(r_trim) != np.sign(r) or abs(r_trim) < robust_frac * abs(r):
                continue
        rev = float(np.abs(L[:, j, i]).max())
        # A real lead: i->j lag stronger than j->i at any lag.
        if rev >= abs(r):
            continue
        mi, mj = markets.get(ti), markets.get(tj)
        link = ""
        if ix and mi and mj:
            ei, ej = ix.entity_of(mi), ix.entity_of(mj)
            if ei and ei == ej:
                link = f"{ei[0]}:{ix.name(ei)}"
        out.append(LeadLag(ti, tj, mi.label if mi else ti, mj.label if mj else tj, k, r,
                           float(z[i, j]), float(C0[i, j]), rev, ca, cb, T, same, link,
                           mi.category if mi else "", mj.category if mj else ""))
        if len(out) >= top:
            break
    log.info("screen: %d stable lead-lag pairs", len(out))
    return out
