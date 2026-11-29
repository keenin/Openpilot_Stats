"""95% confidence interval for the mean per-drive engage percentage.

Each value is one drive's engage percentage on the same 0–100 scale the
page uses (engaged time / the engage-% denominator). Two-tailed Student t
with df = n − 1. The sample standard deviation uses n − 1. One drive has
a mean and no interval. The half-width is not clipped at 0 or 100.

df = 2 (three drives) is 4.303. The value 3.182 is df = 3, which is four
drives, not three.
"""

from __future__ import annotations

import math
import statistics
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


@dataclass(frozen=True)
class MeanInterval:
    """Mean of the per-drive percentages, and the half-width of a 95% CI.

    ``half_width`` is in the same units as ``mean`` (percentage points when
    the inputs are engage percentages). It is None when n < 2.
    """

    n: int
    mean: float
    half_width: float | None


def mean_interval(values: list[float] | tuple[float, ...]) -> MeanInterval:
    """Mean and 95% CI half-width.

    Half-width is t_crit(df = n − 1) × s / sqrt(n), with s the sample
    standard deviation. n < 2 leaves the half-width unset. Nothing is
    clipped to a range.
    """
    n = len(values)
    if n == 0:
        return MeanInterval(0, 0.0, None)
    mean = statistics.fmean(values)
    if n == 1:
        return MeanInterval(1, mean, None)
    stdev = statistics.stdev(values)
    half = t_critical_95(n - 1) * stdev / math.sqrt(n)
    return MeanInterval(n, mean, half)
