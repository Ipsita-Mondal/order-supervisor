"""The brief's SP-1042 scenario, shared by replay.py, the UI and the tests."""
from __future__ import annotations

import json

from .core import ROOT, Supervisor

EVENTS = json.loads((ROOT / "fixtures" / "courier_events.json").read_text())

STEPS = [
    {"id": "delay", "label": "09:20 · Delay E-51", "clock": "09:20", "event_id": "E-51",
     "title": "09:20 / DELAY: process courier event E-51"},
    {"id": "replay", "label": "09:21 · Replay E-51", "clock": "09:21", "event_id": "E-51",
     "title": "09:21 / REPLAY: the same webhook arrives again"},
    {"id": "silence", "label": "10:20 · Silence", "advance": "10:20",
     "title": "10:20 / SILENCE: clock advances, no webhook"},
    {"id": "delivery", "label": "11:00 · Delivered E-52", "clock": "11:00", "event_id": "E-52",
     "title": "11:00 / DELIVERY: courier event E-52 (delivered)"},
]


def run_step(sup: Supervisor, step: dict) -> dict:
    """Steps can be clicked in any order in the UI; time only moves forward."""
    t = step.get("advance") or step["clock"]
    late = sup.clock.is_past(t)
    if step.get("advance"):
        if late:
            return {"result": "skipped", "reason": f"clock is already {sup.clock.hhmm()}"}
        sup.advance_to(t)
        return {"result": "clock_advanced"}
    with sup.lock:
        if not late:
            sup.clock.set(t)
        res = sup.ingest_courier_event(EVENTS[step["event_id"]])
    return {**res, "ran_at": sup.clock.hhmm()} if late else res


def run_all(sup: Supervisor) -> list[dict]:
    return [run_step(sup, s) for s in STEPS]
