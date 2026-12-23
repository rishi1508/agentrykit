"""Mutants of tally/recurring.py for the test-writing task: (name, old, new). A good test file kills most."""
MUTANTS = [
    ("every-skip-off", "if d < start:\n                d += dt.timedelta(days=rule.days)", "pass"),
    ("every-le-end", "while d <= end:", "while d < end:"),
    ("every-no-raise", 'raise ValueError("days must be positive")', "return []"),
    ("monthly-no-clamp", "min(rule.day, last)", "rule.day if rule.day <= 28 else 28"),
    ("last-off", 'last if rule.kind == "last"', 'last - 1 if rule.kind == "last"'),
    ("start-exclusive", "if start <= d <= end:", "if start < d <= end:"),
    ("anchor-ignored", "anchor = rule.start or start", "anchor = start"),
    ("unknown-kind", 'raise ValueError(f"unknown kind: {rule.kind}")', "return []"),
    ("dec-rollover", "(y + 1, 1) if m == 12", "(y + 1, 2) if m == 12"),
    ("due-total", "r.amount * len(occurrences(r, start, end))", "r.amount"),
]
