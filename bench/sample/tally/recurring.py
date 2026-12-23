"""Recurring entries: rent on the 1st, a subscription every 30 days, salary on the last day."""
from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass


@dataclass
class Rule:
    category: str
    amount: int
    kind: str          # "monthly" (on `day`, clamped to month end), "every" (every `days` from `start`), "last"
    day: int = 1
    days: int = 30
    start: dt.date | None = None


def occurrences(rule: Rule, start: dt.date, end: dt.date) -> list[dt.date]:
    """Dates in [start, end] (inclusive) on which the rule fires, oldest first."""
    if end < start:
        return []
    if rule.kind == "every":
        if rule.days <= 0:
            raise ValueError("days must be positive")
        anchor = rule.start or start
        d = anchor
        if d < start:
            skip = (start - d).days // rule.days
            d = d + dt.timedelta(days=skip * rule.days)
            if d < start:
                d += dt.timedelta(days=rule.days)
        out = []
        while d <= end:
            out.append(d)
            d += dt.timedelta(days=rule.days)
        return out
    if rule.kind not in ("monthly", "last"):
        raise ValueError(f"unknown kind: {rule.kind}")
    out = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        last = calendar.monthrange(y, m)[1]
        day = last if rule.kind == "last" else min(rule.day, last)
        d = dt.date(y, m, day)
        if start <= d <= end:
            out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def due_total(rules: list[Rule], start: dt.date, end: dt.date) -> int:
    return sum(r.amount * len(occurrences(r, start, end)) for r in rules)
