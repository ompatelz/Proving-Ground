"""Closed-form interval and test primitives (stdlib only)."""

import math
from functools import lru_cache
from statistics import NormalDist


def z_two_sided(confidence: float) -> float:
    if not 0 < confidence < 1:
        raise ValueError("confidence must be in (0, 1)")
    return NormalDist().inv_cdf(0.5 + confidence / 2)


def wilson(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Wilson (1927) score interval; (0, 1) when n == 0. Assumes independent Bernoulli trials."""
    if n < 0 or not 0 <= k <= n:
        raise ValueError("need 0 <= k <= n")
    if n == 0:
        return (0.0, 1.0)
    z = z_two_sided(confidence)
    p, d = k / n, 1 + z * z / n
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    centre = (p + z * z / (2 * n)) / d
    return (0.0 if k == 0 else max(0.0, centre - half), 1.0 if k == n else min(1.0, centre + half))


def wilson_cc(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Continuity-corrected Wilson interval (Newcombe 1998, method 4); more conservative."""
    if n < 0 or not 0 <= k <= n:
        raise ValueError("need 0 <= k <= n")
    if n == 0:
        return (0.0, 1.0)
    z = z_two_sided(confidence)
    p, z2 = k / n, z * z
    lo = hi = 0.0
    if k > 0:
        lo = (
            2 * n * p + z2 - 1 - z * math.sqrt(max(0.0, z2 - 2 - 1 / n + 4 * p * (n * (1 - p) + 1)))
        ) / (2 * (n + z2))
    if k < n:
        hi = (
            2 * n * p + z2 + 1 + z * math.sqrt(max(0.0, z2 + 2 - 1 / n + 4 * p * (n * (1 - p) - 1)))
        ) / (2 * (n + z2))
    return (max(0.0, lo), 1.0 if k == n else min(1.0, hi))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value: conditional binomial(b+c, 1/2) test on discordant pairs."""
    if b < 0 or c < 0:
        raise ValueError("counts must be >= 0")
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1))
    return float(min(1.0, 2 * tail / 2**n))


def newcombe_paired(
    both: int,
    base_only: int,
    cand_only: int,
    neither: int,
    confidence: float = 0.95,
    continuity: bool = False,
) -> tuple[float, float, float]:
    (
        """Newcombe (1998) method 10 (continuity=True: method 11): (difference cand-base, lower,
    upper) for paired proportions."""
        ""
    )
    n = both + base_only + cand_only + neither
    if min(both, base_only, cand_only, neither) < 0 or n == 0:
        raise ValueError("need non-negative counts with n > 0")
    pb, pc = (both + base_only) / n, (both + cand_only) / n
    interval = wilson_cc if continuity else wilson
    lb, ub = interval(both + base_only, n, confidence)
    lc, uc = interval(both + cand_only, n, confidence)
    a = (both + base_only) * (cand_only + neither) * (both + cand_only) * (base_only + neither)
    raw = both * neither - base_only * cand_only
    corr = raw - n / 2 if raw > n / 2 else raw + n / 2 if raw < -n / 2 else 0.0
    phi = corr / math.sqrt(a) if a > 0 else 0.0
    d = pc - pb
    lo_t, up_t = (pc - lc), (ub - pb)
    hi_t, dn_t = (uc - pc), (pb - lb)
    lower = d - math.sqrt(max(0.0, lo_t**2 + up_t**2 - 2 * phi * lo_t * up_t))
    upper = d + math.sqrt(max(0.0, hi_t**2 + dn_t**2 - 2 * phi * hi_t * dn_t))
    return (d, max(-1.0, lower), min(1.0, upper))


def quantile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolation quantile (Hyndman-Fan type 7) of an ascending list."""
    if not sorted_values:
        raise ValueError("empty sample")
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def percentile_interval(values: list[float], confidence: float) -> tuple[float, float]:
    s = sorted(values)
    a = (1 - confidence) / 2
    return (quantile(s, a), quantile(s, 1 - a))


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        for num in (m * (b - m) * x / ((qam + m2) * (a + m2)),
                    -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):  # fmt: skip
            d = 1 + num * d
            d = 1 / (d if abs(d) > tiny else tiny)
            c = 1 + num / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1) < 1e-14 and m > 1:
            break
    return h


def _betai(a: float, b: float, x: float) -> float:
    if x <= 0 or x >= 1:
        return float(x >= 1)
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(lbeta + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1 - front * _betacf(b, a, 1 - x) / b


@lru_cache(maxsize=1024)
def t_quantile(p: float, df: int) -> float:
    """Student-t quantile by bisection on the exact CDF (incomplete beta)."""
    if not 0.5 <= p < 1 or df < 1:
        raise ValueError("need 0.5 <= p < 1 and df >= 1")

    def cdf(x: float) -> float:
        return 1 - 0.5 * _betai(df / 2, 0.5, df / (df + x * x))

    lo, hi = 0.0, 1e6
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if cdf(mid) < p else (lo, mid)
    return (lo + hi) / 2


def cluster_t_interval(values: list[float], confidence: float) -> dict[str, float | bool | None]:
    """Student-t interval for the mean of per-cluster (task) values, plus a zero-variance guard.

    If every value is identical the sample variance is 0 and a t interval would claim false
    certainty. Then a zero-event bound is used instead: with n identical clusters, a fraction of
    unseen clusters up to theta = 1 - alpha**(1/n) (alpha = (1-confidence)/2, Clopper-Pearson
    zero-event bound) may differ by as much as the [-1, 1] range allows.
    """
    n = len(values)
    if n < 2:
        raise ValueError("need at least 2 clusters")
    m = sum(values) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in values) / (n - 1))
    if sd == 0:
        theta = 1 - ((1 - confidence) / 2) ** (1 / n)
        return {"mean": m, "lower": max(-1.0, m - theta * (1 + m)),
                "upper": min(1.0, m + theta * (1 - m)), "degenerate": True}  # fmt: skip
    h = t_quantile(0.5 + confidence / 2, n - 1) * sd / math.sqrt(n)
    return {"mean": m, "lower": m - h, "upper": m + h, "degenerate": False}


def expanded_percentile_interval(
    values: list[float], confidence: float, n_clusters: int
) -> tuple[float, float]:
    """Percentile bootstrap interval with small-sample expansion (Hesterberg 2015).

    Plain percentile intervals are too narrow by about sqrt((n-1)/n) plus the t-vs-normal gap;
    the tail level is adjusted to alpha' = Phi(-sqrt(n/(n-1)) * t_{1-alpha/2, n-1}).
    """
    if n_clusters < 2:
        raise ValueError("need at least 2 clusters")
    t = t_quantile(0.5 + confidence / 2, n_clusters - 1) * math.sqrt(n_clusters / (n_clusters - 1))
    a = NormalDist().cdf(-t)
    s = sorted(values)
    return (quantile(s, a), quantile(s, 1 - a))
