"""Simulated clock so replays are deterministic."""
from __future__ import annotations

from datetime import datetime, timedelta


class SimClock:
    def __init__(self, date: str, hhmm: str = "09:00"):
        self.date = date
        self.now = self._parse(hhmm)

    def _parse(self, hhmm: str) -> datetime:
        return datetime.strptime(f"{self.date} {hhmm}", "%Y-%m-%d %H:%M")

    def set(self, hhmm: str) -> None:
        new = self._parse(hhmm)
        if new < self.now:   # audit time must never run backwards
            raise ValueError(f"simulated clock cannot move backwards ({self.hhmm()} -> {hhmm})")
        self.now = new

    def is_past(self, hhmm: str) -> bool:
        return self._parse(hhmm) < self.now

    def hhmm(self, dt: datetime | None = None) -> str:
        return (dt or self.now).strftime("%H:%M")

    def plus(self, minutes: int) -> datetime:
        return self.now + timedelta(minutes=minutes)
