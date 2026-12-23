"""tally CLI:  python3 -m tally add -12.50 food "lunch" | list | report 2026-11 | rm 3 | alias groceries food"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

from tally import categories, ledger, report
from tally.money import format_amount, parse_amount


def home() -> Path:
    return Path(os.environ.get("TALLY_HOME") or Path.home() / ".tally")


def cmd_add(a) -> int:
    day = dt.date.fromisoformat(a.day) if a.day else dt.date.today()
    e = ledger.add_entry(home(), day, parse_amount(a.amount), a.category, a.note or "", a.tag or [])
    print(f"added #{e.id}")
    return 0


def cmd_list(a) -> int:
    for e in sorted(ledger.load_entries(home()), key=lambda e: (e.day, e.id)):
        print(f"{e.id:>4}  {e.day}  {format_amount(e.amount):>10}  {e.category:<12} {e.note}")
    return 0


def cmd_report(a) -> int:
    y, m = (int(x) for x in a.month.split("-"))
    start, end = report.month_bounds(y, m)
    entries = ledger.between(ledger.load_entries(home()), start, end)
    s = report.monthly_summary(entries, categories.load_aliases(home()))
    print(f"{a.month}: spend {format_amount(s['spend'])}  income {format_amount(s['income'])}  net {format_amount(s['net'])}")
    for cat, total in sorted(s["by_category"].items(), key=lambda kv: kv[1]):
        print(f"  {cat:<12} {format_amount(total):>10}")
    return 0


def cmd_rm(a) -> int:
    if ledger.remove_entry(home(), a.id):
        print(f"removed #{a.id}")
        return 0
    print(f"no entry #{a.id}", file=sys.stderr)
    return 1


def cmd_alias(a) -> int:
    categories.set_alias(home(), a.alias, a.target)
    print(f"{a.alias} -> {a.target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tally")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("add"); s.add_argument("amount"); s.add_argument("category")
    s.add_argument("note", nargs="?"); s.add_argument("--day"); s.add_argument("--tag", action="append")
    s.set_defaults(fn=cmd_add)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    s = sub.add_parser("report"); s.add_argument("month"); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("rm"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_rm)
    s = sub.add_parser("alias"); s.add_argument("alias"); s.add_argument("target"); s.set_defaults(fn=cmd_alias)
    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
