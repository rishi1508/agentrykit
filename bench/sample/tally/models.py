from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field


@dataclass
class Entry:
    id: int
    day: dt.date
    amount: int          # cents; negative = spend, positive = income
    category: str
    note: str = ""
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"id": self.id, "day": self.day.isoformat(), "amount": self.amount,
                "category": self.category, "note": self.note, "tags": list(self.tags)}

    @classmethod
    def from_dict(cls, d: dict) -> "Entry":
        return cls(id=d["id"], day=dt.date.fromisoformat(d["day"]), amount=d["amount"],
                   category=d["category"], note=d.get("note", ""), tags=list(d.get("tags", [])))
