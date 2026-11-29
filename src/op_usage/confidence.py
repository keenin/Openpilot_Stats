"""95% confidence range for the time-weighted mean engage percentage.

Each value is one drive's engage percentage on the same 0–100 scale the
page uses (engaged time / the engage-% denominator). The mean is weighted
by that denominator, so it matches the Engage % column.

The interval is on the logit of each percentage. Values are clamped to
[0.001, 0.999] before the transform. The weighted mean and weighted
standard error use the Student t critical value at df = n − 1, then the
bounds are transformed back to percent, so they stay inside 0–100.
Equal weights reduce to the usual sample standard error. Identical
values have no spread and the range sits on the mean. One drive has a
mean and no range. A zero total weight has no range.

df = 2 (three drives) is 4.303. The value 3.182 is df = 3, which is four
drives, not three.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Two-tailed 95% critical values for df = 1..30, rounded to three decimals.
_T_95: tuple[float, ...] = (
    12.706,
    4.303,
    3.182,
    2.776,
    2.571,
    2.447,
    2.365,
    2.306,
    2.262,
    2.228,
    2.201,
    2.179,
    2.160,
    2.145,
    2.131,
    2.120,
    2.110,
    2.101,
    2.093,
    2.086,
    2.080,
    2.074,
    2.069,
    2.064,
    2.060,
    2.056,
    2.052,
    2.048,
    2.045,
    2.042,
)

# Standard normal quantile for a two-tailed 95% interval.
_Z_95 = 1.959963984540054


def t_critical_95(df: int) -> float:
    """Student t critical value, two-tailed 95%, for ``df`` degrees of freedom.

    df 1..30 come from the table. Larger df use a normal expansion that
    approaches about 1.96.
    """
    if df < 1:
        raise ValueError(f"df must be at least 1, got {df}")
    if df <= len(_T_95):
        return _T_95[df - 1]
    return _t_approx(df)


def _t_approx(df: int) -> float:
    """Cornish-Fisher expansion of the two-tailed 95% t critical value."""
    z = _Z_95
    z2 = z * z
    z3 = z2 * z
    z5 = z3 * z2
    z7 = z5 * z2
    nu = float(df)
    a = (z3 + z) / (4.0 * nu)
    b = (5.0 * z5 + 16.0 * z3 + 3.0 * z) / (96.0 * nu * nu)
    c = (3.0 * z7 + 19.0 * z5 + 17.0 * z3 - 15.0 * z) / (384.0 * nu**3)
    return z + a + b + c


# Logit is undefined at 0 and 1. Clamp the proportion before the transform.
_P_MIN = 0.001
_P_MAX = 0.999


@dataclass(frozen=True)
class MeanInterval:
    """Time-weighted mean, and the low and high ends of a 95% range.

    ``mean``, ``low``, and ``high`` are engage percentages. ``low`` and
    ``high`` are None when n < 2 or the total weight is 0. When they are
    set they stay inside 0–100. A zero-variance sample sets both ends
    equal to ``mean``.
    """

    n: int
    mean: float
    low: float | None
    high: float | None


def mean_interval(
    values: list[float] | tuple[float, ...],
    weights: list[float] | tuple[float, ...],
) -> MeanInterval:
    """Time-weighted mean and a 95% logit range, back on the percent scale.

    Weight is each drive's engage-% denominator (not-in-park seconds, or
    wall-clock when that integral is missing). The mean is
    sum(weight × percent) / sum(weight), which is the pooled Engage %.

    The range uses the logit of each percent, clamped to [0.001, 0.999]
    first. Its center is the weighted mean of those logits. Its standard
    error is the weighted sample variance (the ordinary one when every
    weight is equal) divided by n, times t_crit(df = n − 1). The ends are
    the inverse logit, so they cannot leave 0–100.

    n < 2 leaves the ends unset. A non-positive total weight does too.
    Identical logits collapse onto the percent mean, with no division by
    zero. ``values`` and ``weights`` must be the same length.
    """
    if len(values) != len(weights):
        raise ValueError(
            f"values and weights must be the same length, got {len(values)} and {len(weights)}"
        )
    n = len(values)
    if n == 0:
        return MeanInterval(0, 0.0, None, None)
    if n == 1:
        return MeanInterval(1, float(values[0]), None, None)
    cleaned = tuple(_weight(w) for w in weights)
    total = math.fsum(cleaned)
    if total <= 0.0:
        return MeanInterval(n, 0.0, None, None)
    mean = math.fsum(w * float(v) for w, v in zip(cleaned, values)) / total
    # Identical percentages have no spread. Collapse onto the mean so a
    # clamped 0% or 100% does not move the range to 0.1% or 99.9%.
    percent_second = math.fsum(w * (float(v) - mean) ** 2 for w, v in zip(cleaned, values))
    if percent_second <= 0.0:
        return MeanInterval(n, mean, mean, mean)
    logits = tuple(_logit(_clamp_p(float(v))) for v in values)
    center = math.fsum(w * x for w, x in zip(cleaned, logits)) / total
    second = math.fsum(w * (x - center) ** 2 for w, x in zip(cleaned, logits))
    variance = (second / total) * (n / (n - 1))
    if variance <= 0.0:
        return MeanInterval(n, mean, mean, mean)
    error = math.sqrt(variance / n)
    half = t_critical_95(n - 1) * error
    low = _percent(_inv_logit(center - half))
    high = _percent(_inv_logit(center + half))
    if low > high:
        low, high = high, low
    return MeanInterval(n, mean, low, high)


def _weight(value: float) -> float:
    weight = float(value)
    if not math.isfinite(weight) or weight <= 0.0:
        return 0.0
    return weight


def _clamp_p(pct: float) -> float:
    proportion = pct / 100.0
    if proportion < _P_MIN:
        return _P_MIN
    if proportion > _P_MAX:
        return _P_MAX
    return proportion


def _logit(proportion: float) -> float:
    return math.log(proportion / (1.0 - proportion))


def _inv_logit(value: float) -> float:
    if value >= 0.0:
        exp = math.exp(-value)
        return 1.0 / (1.0 + exp)
    exp = math.exp(value)
    return exp / (1.0 + exp)


def _percent(proportion: float) -> float:
    pct = proportion * 100.0
    if pct < 0.0:
        return 0.0
    if pct > 100.0:
        return 100.0
    return pct
