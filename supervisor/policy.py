"""Deterministic policy engine.

The AI (agent.py) only RECOMMENDS. This module decides what is allowed. It never calls a model,
so business rules hold no matter what the recommendation says.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

DEFAULT_TZ = timezone(timedelta(hours=5, minutes=30))   # merchant timezone (IST) for naive timestamps


def parse_occurred_at(value: str) -> datetime:
    """Strict ISO 8601 -> aware UTC datetime. Naive values are read as merchant time (IST)."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?", value):
        raise ValueError(f"occurred_at is not ISO 8601: {value!r}")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=DEFAULT_TZ)).astimezone(timezone.utc)

ACTIONS = {
    "queue_customer_draft", "revise_draft", "nudge_owner", "escalate", "chase_courier",
    "close_order", "investigate_unmatched", "request_human_review", "no_action",
}
CUSTOMER_FACING = {"queue_customer_draft", "revise_draft"}
STATUSES = {"in_transit", "out_for_delivery", "delayed", "delivered"}
# Explicit order transitions for this pilot. "delivered" is terminal.
TRANSITIONS = {
    "shipped": STATUSES,
    "in_transit": STATUSES,
    "out_for_delivery": STATUSES,
    "delayed": STATUSES,
    "delivered": set(),
}

_MONTHS = r"jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(t(ember)?)?|oct(ober)?|nov(ember)?|dec(ember)?"
_DATE_PATTERNS = [
    rf"\b\d{{1,2}}(st|nd|rd|th)?\s+(of\s+)?({_MONTHS})\b",
    rf"\b({_MONTHS})\s+\d{{1,2}}\b",
    r"\b(mon|tues|wednes|thurs|fri|satur|sun)day\b",
    r"\btomorrow\b",
    r"\b\d{1,2}[/-]\d{1,2}([/-]\d{2,4})?\b",
    r"\b(arrive|arriving|deliver(ed|y)?)\s+(on|by)\b",
    r"\bwithin\s+\d+\s+(hours?|days?)\b",
]


def validate_event(event) -> list[str]:
    """Shape check for an incoming courier webhook. Returns a list of errors (empty = valid)."""
    if not isinstance(event, dict):
        return ["payload must be a JSON object"]
    errs = []
    for f in ("event_id", "tracking_id", "status"):
        if not isinstance(event.get(f), str) or not event.get(f).strip():
            errs.append(f"missing or empty {f}")
    if isinstance(event.get("status"), str) and event["status"] not in STATUSES:
        errs.append(f"unknown status {event['status']!r}")
    eta = event.get("revised_eta")
    if eta is not None and (not isinstance(eta, str) or not eta.strip()):
        errs.append("revised_eta must be a non-empty string or null")
    occ = event.get("occurred_at")
    if occ is not None:
        try:
            parse_occurred_at(occ if isinstance(occ, str) else "")
        except ValueError:
            errs.append("occurred_at must be an ISO 8601 timestamp or null")
    return errs


def canonical_event(event: dict) -> dict:
    """The facts that define an event. Missing vs null, key order and extra fields don't change it."""
    occ = event.get("occurred_at")
    return {"event_id": event["event_id"], "tracking_id": event["tracking_id"].strip(),
            "status": event["status"], "revised_eta": event.get("revised_eta"),
            "occurred_at": parse_occurred_at(occ).isoformat() if occ else None}


def message_violations(text: str, eta: str | None, cfg: dict) -> list[str]:
    """Customer-message safety: no date the courier did not give us; a known ETA must be stated."""
    if not text or not text.strip():
        return ["message is empty"]
    errs, scan = [], text.lower()
    scan = scan.replace(f"by {cfg['customer_update_promise']} today".lower(), "")  # our own update promise, not an ETA
    if eta:
        if eta.lower() not in scan:
            errs.append("message omits the verified ETA")
        scan = scan.replace(eta.lower(), "")
    for p in _DATE_PATTERNS:
        if re.search(p, scan):
            errs.append("message states a delivery date/time the courier never gave")
            break
    return errs


def violations(rec: dict, facts: dict, cfg: dict | None = None) -> list[str]:
    """Rules any recommendation must pass before the system acts on it."""
    cfg = cfg or {"customer_update_promise": "1:00 PM"}
    errs, act = [], rec.get("action")
    if act not in ACTIONS:
        errs.append(f"unknown action {act!r}")
    order, draft = facts.get("order"), facts.get("draft")
    eta = (facts.get("courier") or {}).get("revised_eta")
    if act in CUSTOMER_FACING:
        if not facts.get("order", True):
            errs.append("no customer message for an unmatched order")
        if order and order.get("status") == "delivered":
            errs.append("no customer message for a delivered order")
        if facts.get("conflict"):
            errs.append("no customer message while courier data conflicts")
        if act == "queue_customer_draft" and draft and draft.get("status") == "PENDING_APPROVAL":
            errs.append("duplicate draft while one is pending")
        errs += message_violations(rec.get("draft") or "", eta, cfg)
    elif rec.get("draft"):
        errs.append("draft text attached to a non-customer action")
    if rec.get("sends_message"):
        errs.append("the agent may never send a customer message")
    return errs


def enforce(rec: dict, facts: dict, cfg: dict) -> dict:
    """Decide what actually happens. Ownership is a policy decision, not an AI one."""
    order = facts.get("order") or {}
    owner = order.get("owner") or cfg["support_lead"]
    errs = violations(rec, facts, cfg)
    return {"allowed": not errs, "blocked_reasons": errs,
            "final_action": rec["action"] if not errs else "request_human_review",
            "owner": owner if facts.get("order") else cfg["support_lead"]}
