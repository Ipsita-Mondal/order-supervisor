"""AI decision layer (offline stub).

Contract: structured facts in -> JSON recommendation out (see prompts/decision.md).
`recommend` is a deterministic stand-in for an LLM call: swap it for a model and keep everything
else. It only RECOMMENDS; policy.py decides, and it can never send a message.

Why no confidence score: every input here is either a verified fact from a feed or explicitly
missing, so a numeric confidence would be invented. Instead the output separates `known` from
`unknown`, and `reason_code` is machine-readable.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import policy

PROMPT = (Path(__file__).resolve().parent.parent / "prompts" / "decision.md").read_text()
ACTIONS = policy.ACTIONS


def build_prompt(facts: dict) -> str:
    return PROMPT.replace("{facts_json}", json.dumps(facts, indent=2, sort_keys=True))


def customer_message(order_id: str, eta: str | None, cfg: dict) -> str:
    # Wording rule: say only what the feeds tell us. The system alerts the owner to contact the courier;
    # it does not contact the courier itself, so the message says the team is following up.
    if eta:
        body = (f"the courier has let us know your parcel is delayed and now expects to deliver it by {eta}. "
                "We're keeping an eye on it and will message you if that changes.")
    else:
        body = ("the courier has let us know your parcel is delayed and hasn't shared a new delivery date yet. "
                f"Our support team is following up, and we'll message you again by {cfg['customer_update_promise']} "
                "today with an update, even if there's no new date by then.")
    return (f"Hi, a quick update on your order {order_id}: {body} "
            f"You don't need to do anything. Sorry for the wait, and thank you for your patience. "
            f"- {cfg['brand'].title()}")


def _known_unknown(facts: dict) -> tuple[list, list]:
    o, c = facts.get("order"), facts.get("courier") or {}
    known, unknown = [], []
    if o:
        known += [f"order {o['order_id']} matched to tracking {o['tracking_id']}",
                  f"payment: {o['payment_status']}", f"order status: {o['status']}"]
    else:
        unknown.append(f"which order tracking {c.get('tracking_id')} belongs to")
    if c.get("status"):
        known.append(f"courier status: {c['status']}")
    if c.get("revised_eta"):
        known.append(f"revised ETA (from courier): {c['revised_eta']}")
    elif c.get("status") == "delayed":
        unknown.append("revised delivery date (courier sent null)")
    if facts.get("conflict"):
        unknown.append(f"which courier update is true: {facts['conflict']}")
    return known, unknown


def recommend(facts: dict, cfg: dict) -> dict:
    trig, c, draft = facts["trigger"], facts.get("courier") or {}, facts.get("draft")
    known, unknown = _known_unknown(facts)
    base = {"draft": None, "next_check_minutes": None, "internal_actions": [],
            "known": known, "unknown": unknown, "sends_message": False}

    def r(action, code, reason, **kw):
        return {**base, "action": action, "reason_code": code, "reason": reason, **kw}

    if trig == "unmatched":
        return r("investigate_unmatched", "UNKNOWN_ORDER",
                 "Tracking ID matches no order; investigate before telling anyone anything.")
    if trig == "conflict":
        return r("request_human_review", "CONFLICTING_EVENT",
                 "Courier data contradicts what we already recorded; a person should decide.")
    order = facts["order"]
    if c.get("status") == "delivered":
        return r("close_order", "DELIVERED", "Courier reports delivered; close the case and cancel open work.")
    if trig == "webhook" and c.get("status") == "delayed":
        msg = customer_message(order["order_id"], c.get("revised_eta"), cfg)
        wait = cfg["reminder_after_minutes"]
        if draft and draft["status"] == "PENDING_APPROVAL":
            if draft.get("eta") != c.get("revised_eta"):
                return r("revise_draft", "ETA_CHANGED", "Courier sent a different ETA while a draft was pending.",
                         draft=msg, next_check_minutes=wait)
            return r("no_action", "DRAFT_ALREADY_PENDING", "A draft with these facts is already pending.")
        if c.get("revised_eta"):
            return r("queue_customer_draft", "DELAY_ETA_KNOWN", "Delay with a verified ETA: tell the customer that date.",
                     draft=msg, next_check_minutes=wait)
        return r("queue_customer_draft", "DELAY_ETA_UNKNOWN",
                 "Delay with no ETA: chase the courier and queue a cautious holding message.",
                 draft=msg, next_check_minutes=wait, internal_actions=["chase_courier_for_eta"])
    if trig == "timer":
        if draft and draft["status"] == "PENDING_APPROVAL":
            if facts["reminders_sent"] == 0:
                return r("nudge_owner", "APPROVAL_OVERDUE",
                         "Draft unapproved past the follow-up deadline: get the owner's attention, no new draft.",
                         next_check_minutes=cfg["reminder_after_minutes"])
            return r("escalate", "APPROVAL_OVERDUE_AGAIN", "Second missed deadline: escalate to the backup contact.")
        if draft and draft["status"] == "SENT_SIMULATED":
            return r("chase_courier", "AWAITING_COURIER_ETA",
                     "Customer has been told; owner should get a revised ETA from the courier.",
                     next_check_minutes=cfg["reminder_after_minutes"])
        return r("nudge_owner", "FOLLOW_UP_DUE", "Follow-up due with no customer update yet.",
                 next_check_minutes=cfg["reminder_after_minutes"])
    return r("no_action", "NO_ACTION_NEEDED", f"Status {c.get('status')!r} needs no action.")


# Back-compat names used by earlier code/tests.
decide = recommend


def validate(decision: dict, facts: dict, cfg: dict | None = None) -> list[str]:
    return policy.violations(decision, facts, cfg)
