"""Wall-clock limits for speed tests that hold on a loaded machine.

A speed test states the limit an idle machine meets. On a busy one (the gate runs niced, beside other gates
and workers) the limit stretches by `slack()`: the 1-minute load per CPU, times 1.5 when this process runs
niced, capped at 3x, so a real slowdown (an O(n^2) path, a lost index: 10x and more) still fails.
Time the work with `best_of`, which keeps the fastest of a few runs, so one descheduled run does not count."""
import os
import time

MAX_SLACK = 3.0


def slack() -> float:
    """How much to stretch an idle-machine limit right now: 1.0 idle and un-niced, at most MAX_SLACK."""
    try:
        per_cpu = os.getloadavg()[0] / (os.cpu_count() or 1)
    except OSError:
        per_cpu = 1.0
    f = max(1.0, per_cpu) * (1.5 if os.nice(0) > 0 else 1.0)
    return min(f, MAX_SLACK)


def best_of(fn, tries: int = 3) -> float:
    """Seconds the fastest of `tries` calls of fn() took."""
    best = float("inf")
    for _ in range(tries):
        t0 = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t0)
    return best


def assert_fast(tc, took: float, limit: float, what: str = "") -> None:
    """Fail `tc` unless `took` seconds is under `limit` (idle-machine seconds) stretched by slack()."""
    s = slack()
    tc.assertLess(took, limit * s, f"{what} took {took:.2f} s; limit {limit} s x load slack {s:.2f}")
