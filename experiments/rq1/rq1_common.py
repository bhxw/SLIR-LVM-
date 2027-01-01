"""Shared helpers for the RQ1 experiment (strategy comparison + frozen holdout).

Everything here is read-only w.r.t. the frozen project modules: it only calls
``cloud.pipeline.generate_scene`` and the local evaluation helpers.

Anti-leak contract enforced upstream: ``cloud.prompts.assert_messages_no_leak``
is invoked inside the pipeline on every attempt; this module never injects
``oracle`` / ``params`` / reference SLIR into any prompt.
"""
from __future__ import annotations

import json
import math
import random
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXPDIR = Path(__file__).resolve().parent
RAWDIR = EXPDIR / "raw"
METRICS = REPO / "artifacts" / "metrics"
MODEL = "deepseek-v4.1-flash-1214"
PROVIDER = "dashscope"
TEMPERATURE = 0.2
ENABLE_THINKING = False
MAX_REPAIRS = 2
SEEDS = (42, 43, 44)  # one seed per independent repeat

DATA_FILES = {
    "strategy_eval": REPO / "datasets" / "strategy_eval_set.jsonl",
    "holdout": REPO / "datasets" / "tasks_holdout.jsonl",
    "dev": REPO / "datasets" / "tasks_dev.jsonl",
}

LEAK_KEYS = ("oracle", "params", "reference_slir", "stimulus_spec", "expected", "answer")


def load_tasks(split: str) -> list[dict]:
    path = DATA_FILES[split]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows


def safe_task(task: dict) -> dict:
    """Task view stored next to results: instruction/period/difficulty only.

    The oracle/params/reference fields are kept in the *raw* record for the
    offline scorer but any artifact published as metrics only carries a
    boolean verdict, never the oracle body.
    """
    return {
        "task_id": task["task_id"],
        "period_ms": int(task["period_ms"]),
        "difficulty": task.get("difficulty"),
        "family": task.get("family"),
        "oracle_id": task.get("oracle_id"),
    }


def is_network_failure(scene: dict) -> bool:
    """True when every attempt died inside the LLM transport (no parsed output)."""
    attempts = scene.get("attempts") or []
    if not attempts:
        return True
    if any(a.get("parse_ok") for a in attempts):
        return False
    codes = [e.get("code") for a in attempts for e in (a.get("errors") or [])]
    return bool(codes) and all(c in ("LLM_ERROR", "LLM_EXCEPTION") for c in codes)


def run_one(task: dict, strategy: str, *, seed: int, period_ms: int | None = None,
            max_repairs: int = MAX_REPAIRS, level: str = "L3",
            registry=None, seq_allocator=None) -> dict:
    """One generate_scene call with the frozen parameters (no streaming side effects)."""
    from cloud.pipeline import generate_scene

    scene = generate_scene(
        task["instruction"],
        level=level,
        strategy=strategy,
        provider=PROVIDER,
        model=MODEL,
        period_ms=int(period_ms if period_ms is not None else task["period_ms"]),
        task=task,                      # semantic Test Oracle (datasets.oracles)
        max_repairs=int(max_repairs),
        simulate_check=True,
        safety_filter=True,
        temperature=TEMPERATURE,
        enable_thinking=ENABLE_THINKING,
        seed=seed,
        timeout_s=60.0,
        registry=registry,
        seq_allocator=seq_allocator,
    )
    return scene


# ---------------------------------------------------------------------------
# statistics (no scipy in the frozen venv -> small self-contained implementations)
# ---------------------------------------------------------------------------
def mean(values) -> float:
    values = [float(v) for v in values]
    return sum(values) / len(values) if values else float("nan")


def stdev(values) -> float:
    values = [float(v) for v in values]
    return statistics.stdev(values) if len(values) > 1 else 0.0


def pct(values, q: float) -> float:
    values = sorted(float(v) for v in values)
    if not values:
        return float("nan")
    if len(values) == 1:
        return values[0]
    pos = (len(values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return values[lo]
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta (Numerical Recipes)."""
    tiny = 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-12:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                  + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_two_sided_p(t: float, df: float) -> float:
    """Two-sided p-value of a Student t statistic."""
    if df <= 0 or math.isnan(t):
        return float("nan")
    x = df / (df + t * t)
    return _betainc(df / 2.0, 0.5, x)


def welch_test(a, b) -> dict:
    """Welch t-test on two independent samples (returns t, df, p)."""
    na, nb = len(a), len(b)
    ma, mb = mean(a), mean(b)
    va, vb = (stdev(a) ** 2 if na > 1 else 0.0), (stdev(b) ** 2 if nb > 1 else 0.0)
    se2 = va / na + vb / nb
    if se2 <= 0:
        return {"diff": ma - mb, "t": float("nan"), "df": float("nan"), "p": float("nan")}
    t = (ma - mb) / math.sqrt(se2)
    df = (se2 ** 2) / (((va / na) ** 2 / (na - 1) if na > 1 and va > 0 else 0.0)
                       + ((vb / nb) ** 2 / (nb - 1) if nb > 1 and vb > 0 else 0.0))
    return {"diff": ma - mb, "t": t, "df": df, "p": t_two_sided_p(t, df)}


def mcnemar_exact(b01: int, b10: int) -> float:
    """Exact two-sided McNemar p-value for discordant pair counts b01/b10."""
    n = b01 + b10
    if n == 0:
        return 1.0
    k = min(b01, b10)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def bootstrap_paired(diffs, *, n_boot: int = 20000, seed: int = 20260101) -> dict:
    """Percentile bootstrap of the mean paired difference + two-sided p.

    ``diffs`` is per-task (x_task - s1_task) pass-rate differences in [-1, 1].
    """
    diffs = [float(d) for d in diffs]
    if not diffs:
        return {"mean": float("nan"), "ci_lo": float("nan"), "ci_hi": float("nan"), "p": float("nan")}
    rng = random.Random(seed)
    n = len(diffs)
    means = []
    for _ in range(n_boot):
        s = 0.0
        for _ in range(n):
            s += diffs[rng.randrange(n)]
        means.append(s / n)
    means.sort()
    obs = mean(diffs)
    lo = pct(means, 0.025)
    hi = pct(means, 0.975)
    le = sum(1 for m in means if m <= 0.0) / n_boot
    ge = sum(1 for m in means if m >= 0.0) / n_boot
    p = min(1.0, 2.0 * min(le, ge))
    return {"mean": obs, "ci_lo": lo, "ci_hi": hi, "p": p}


def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion (percent units returned)."""
    if n == 0:
        return float("nan"), float("nan")
    phat = k / n
    denom = 1.0 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return (centre - half) * 100.0, (centre + half) * 100.0


__all__ = [name for name in dir() if not name.startswith("_")]
