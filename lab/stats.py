"""Formulas from spec p.8-9. Every function returns {"value", "missing_reason"} objects:
a missing number is null with a reason, never 0. A computed 0 (e.g. PAR with every
attempt failed) is a real observation and is returned as 0."""
from __future__ import annotations

import statistics
from typing import Iterable

from .util import missing, present

TAIL_MIN_N = 100


def quantile(sorted_vals: list[float], q: float) -> float:
    """Linear interpolation between closest ranks (numpy default / Hyndman-Fan type 7)."""
    if not sorted_vals:
        raise ValueError("empty")
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def summarize(values: Iterable[float | None], empty_reason: str = "no valid observations") -> dict:
    vals = sorted(v for v in values if v is not None)
    n = len(vals)
    out: dict = {"n": n}
    if n == 0:
        for k in ("median", "q1", "q3", "iqr", "min", "max", "range", "p95"):
            out[k] = missing(empty_reason)
        return out
    out["median"] = present(_r(statistics.median(vals)))
    out["min"], out["max"] = present(_r(vals[0])), present(_r(vals[-1]))
    out["range"] = present(_r(vals[-1] - vals[0])) if n >= 2 else missing("n=1: range undefined")
    if n >= 3:
        q1, q3 = quantile(vals, 0.25), quantile(vals, 0.75)
        out["q1"], out["q3"], out["iqr"] = present(_r(q1)), present(_r(q3)), present(_r(q3 - q1))
    else:
        for k in ("q1", "q3", "iqr"):
            out[k] = missing(f"n={n}: IQR needs at least 3 observations")
    out["p95"] = present(_r(quantile(vals, 0.95))) if n >= TAIL_MIN_N else missing(
        f"n={n}: tail latency needs at least {TAIL_MIN_N} observed requests")
    return out


def _r(x: float) -> float:
    return round(x, 6)


def rtf(elapsed_s: float | None, delivered_duration_s: float | None) -> dict:
    if elapsed_s is None:
        return missing("elapsed time missing")
    if not delivered_duration_s:
        return missing("delivered video duration missing or zero")
    return present(_r(elapsed_s / delivered_duration_s))


def render_fps(frames: int | None, elapsed_s: float | None) -> dict:
    if elapsed_s is None or elapsed_s <= 0:
        return missing("elapsed time missing")
    if frames is None:
        return missing("delivered frame count missing")
    return present(_r(frames / elapsed_s))


def latency_reduction(baseline: float | None, candidate: float | None) -> dict:
    if baseline is None or candidate is None:
        return missing("baseline or candidate elapsed time missing")
    if baseline == 0:
        return missing("baseline elapsed time is zero")
    return present(_r((baseline - candidate) / baseline))


def speedup(baseline: float | None, candidate: float | None) -> dict:
    if baseline is None or candidate is None:
        return missing("baseline or candidate elapsed time missing")
    if candidate == 0:
        return missing("candidate elapsed time is zero")
    return present(_r(baseline / candidate))


def par(acceptances: list[str], unattempted: int) -> dict:
    """acceptances: one of pass|fail|not_evaluated per ATTEMPTED planned quality output."""
    out = {"attempted_n": len(acceptances), "unattempted_n": unattempted,
           "accepted_n": acceptances.count("pass"), "failed_n": acceptances.count("fail"),
           "not_evaluated_n": acceptances.count("not_evaluated")}
    if not acceptances:
        out |= missing("no planned quality outputs were attempted")
    elif out["not_evaluated_n"]:
        out |= missing(f"{out['not_evaluated_n']} of {len(acceptances)} attempted quality outputs have no QA verdict")
    else:
        out |= present(_r(out["accepted_n"] / len(acceptances)))
    return out


def cum(attempt_costs: list[float | None], accepted_minutes: float, cost_reason: str | None = None) -> dict:
    """Cost per usable minute = all attributable attempt costs / accepted minutes; zero denominator = null."""
    if cost_reason:
        return missing(cost_reason)
    if any(c is None for c in attempt_costs):
        return missing("cost missing for at least one attributable attempt")
    if accepted_minutes <= 0:
        return missing("zero accepted video minutes (zero denominator)")
    return present(_r(sum(attempt_costs) / accepted_minutes))


def gpu_only_cost(gpu_hour_price: float | None, elapsed_s: float | None, gpu_count: int = 1) -> float | None:
    if gpu_hour_price is None or elapsed_s is None:
        return None
    return gpu_hour_price * gpu_count * elapsed_s / 3600.0
