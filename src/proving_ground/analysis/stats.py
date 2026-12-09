"""Closed-form interval and test primitives (stdlib only)."""

import math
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
    both: int, base_only: int, cand_only: int, neither: int, confidence: float = 0.95
) -> tuple[float, float, float]:
    """Newcombe (1998) method 10: (difference cand-base, lower, upper) for paired proportions."""
    n = both + base_only + cand_only + neither
    if min(both, base_only, cand_only, neither) < 0 or n == 0:
        raise ValueError("need non-negative counts with n > 0")
    pb, pc = (both + base_only) / n, (both + cand_only) / n
    lb, ub = wilson(both + base_only, n, confidence)
    lc, uc = wilson(both + cand_only, n, confidence)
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
