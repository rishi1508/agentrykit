from __future__ import annotations

import datetime as dt
from collections import defaultdict

from tally.categories import resolve
from tally.models import Entry


def month_bounds(year: int, month: int) -> tuple[dt.date, dt.date]:
    start = dt.date(year, month, 1)
    nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
    return start, nxt - dt.timedelta(days=1)


def totals_by_category(entries: list[Entry], aliases: dict[str, str] | None = None) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for e in entries:
        out[resolve(aliases or {}, e.category)] += e.amount
    return dict(out)


def monthly_summary(entries: list[Entry], aliases: dict[str, str] | None = None) -> dict:
    spend = sum(e.amount for e in entries if e.amount < 0)
    income = sum(e.amount for e in entries if e.amount > 0)
    return {"spend": spend, "income": income, "net": spend + income,
            "by_category": totals_by_category([e for e in entries if e.amount < 0], aliases)}
