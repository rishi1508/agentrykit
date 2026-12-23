"""Amounts are kept as integer paise/cents to avoid float drift."""
from __future__ import annotations


def parse_amount(text: str) -> int:
    """'12.5' -> 1250, '-3' -> -300, '0.07' -> 7. Raises ValueError on junk."""
    s = text.strip()
    if not s:
        raise ValueError("empty amount")
    neg = s.startswith("-")
    if neg:
        s = s[1:]
    if "." in s:
        whole, frac = s.split(".", 1)
    else:
        whole, frac = s, ""
    if not whole.isdigit() or (frac and not frac.isdigit()) or len(frac) > 2:
        raise ValueError(f"bad amount: {text!r}")
    cents = int(whole) * 100 + int(frac.ljust(2, "0") or 0)
    return -cents if neg else cents


def format_amount(cents: int) -> str:
    """1250 -> '12.50', -7 -> '-0.07'."""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"
