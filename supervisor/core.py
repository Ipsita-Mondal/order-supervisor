"""Order Supervisor core.

ENTRY POINT  : `Supervisor.ingest_courier_event(event)`  (called by POST /webhooks/courier and the replay)
EXIT POINTS  : customer messages -> approval queue (`queue`); after approval -> `customer_outbox`
               (SENT_SIMULATED, never really sent).  Staff notifications (owner assignment, transfers, reminders, alerts) -> `outbox`.
AUDIT        : append-only `trace` -> runtime/trace.jsonl

Processing is transactional: an event is durably recorded in the inbox first, then processed, then
committed. If processing raises, in-memory state is rolled back to the last commit and the event stays
"received", so a retry (or a restart with resume=True) processes it exactly once.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

from . import agent, policy
from .clock import SimClock

ROOT = Path(__file__).resolve().parent.parent

# Customer message lifecycle
DRAFT, PENDING, APPROVED, REJECTED, CANCELLED, SENT = (
    "DRAFT", "PENDING_APPROVAL", "APPROVED", "REJECTED", "CANCELLED", "SENT_SIMULATED")


def _event_hash(event: dict) -> str:
    return hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()[:16]


class Supervisor:
    def __init__(self, clock: SimClock, runtime_dir: Path | None = None, cfg: dict | None = None, resume: bool = False):
        self.cfg = cfg or json.loads((ROOT / "config.json").read_text())
        self.clock = clock
        self.runtime = Path(runtime_dir or ROOT / "runtime")
        self.runtime.mkdir(exist_ok=True)
        self.lock = threading.RLock()   # serialises events, timers and approvals: no two writers race
        self._fresh_state()
        if resume and (self.runtime / "state.json").exists():
            self._load_state()
            self._recover_inbox()
        else:
            for f in ("trace.jsonl", "queue.json", "outbox.json", "state.json"):
                (self.runtime / f).unlink(missing_ok=True)

    def _fresh_state(self) -> None:
        orders = json.loads((ROOT / "fixtures" / "orders.json").read_text())
        self.orders = {o["order_id"]: {
            **o, "revised_eta": None, "owner": None, "last_owner": None, "handoff_count": 0,
            "case_id": None, "open": True, "reminders_sent": 0, "next_check": None,
            "last_fp": None, "last_occurred": None, "courier": None} for o in orders}
        self.by_tracking = {o["tracking_id"]: o["order_id"] for o in orders}
        self.inbox: dict[str, dict] = {}       # event_id -> {hash, status, result}
        self.cases: dict[str, dict] = {}
        self.queue: list[dict] = []            # customer messages (approval queue)
        self.customer_outbox: list[dict] = []  # simulated sends, only after approval
        self.outbox: list[dict] = []           # staff handoffs / alerts
        self.trace: list[dict] = []
        self._unflushed: list[dict] = []

    @property
    def seen_events(self) -> set:
        return {k for k, v in self.inbox.items() if v["status"] == "processed"}

    # ---------- audit + persistence ----------
    def log(self, kind: str, order_id: str | None, *, actor: str = "system", event_id: str | None = None,
            prev_state=None, new_state=None, reason: str | None = None, **detail) -> dict:
        rec = {"seq": len(self.trace) + 1, "t": self.clock.hhmm(), "kind": kind, "order_id": order_id,
               "event_id": event_id, "actor": actor, "prev_state": prev_state, "new_state": new_state,
               "reason": reason, **detail}
        self.trace.append(rec)
        self._unflushed.append(rec)
        return rec

    def _flush(self) -> None:
        """Commit: append new audit records, then atomically replace the state snapshot."""
        if self._unflushed:
            with open(self.runtime / "trace.jsonl", "a") as f:
                for rec in self._unflushed:
                    f.write(json.dumps(rec) + "\n")
            self._unflushed = []
        orders = {k: {**v, "next_check": v["next_check"].isoformat() if v["next_check"] else None}
                  for k, v in self.orders.items()}
        snap = {"orders": orders, "inbox": self.inbox, "cases": self.cases, "queue": self.queue,
                "customer_outbox": self.customer_outbox, "outbox": self.outbox, "now": self.clock.now.isoformat(),
                "trace_len": len(self.trace)}
        self._write_snapshot(snap)
        (self.runtime / "queue.json").write_text(json.dumps(self.queue, indent=2))
        (self.runtime / "outbox.json").write_text(json.dumps(self.outbox, indent=2))

    def _write_snapshot(self, snap: dict) -> None:
        tmp = self.runtime / "state.json.tmp"
        tmp.write_text(json.dumps(snap, default=list))
        tmp.replace(self.runtime / "state.json")

    def _load_state(self) -> None:
        s = json.loads((self.runtime / "state.json").read_text())
        self.orders = {k: {**v, "next_check": datetime.fromisoformat(v["next_check"]) if v["next_check"] else None,
                           "last_fp": tuple(v["last_fp"]) if v.get("last_fp") else None}
                       for k, v in s["orders"].items()}
        self.by_tracking = {o["tracking_id"]: k for k, o in self.orders.items()}
        self.inbox, self.cases, self.queue = s["inbox"], s["cases"], s["queue"]
        self.customer_outbox, self.outbox = s["customer_outbox"], s["outbox"]
        self.clock.now = datetime.fromisoformat(s["now"])
        tp = self.runtime / "trace.jsonl"
        lines = tp.read_text().splitlines() if tp.exists() else []
        committed = s.get("trace_len", len(lines))
        self.trace, self._unflushed = [json.loads(l) for l in lines[:committed]], []
        if len(lines) > committed:   # audit lines written for a commit that never completed
            tp.write_text("".join(l + "\n" for l in lines[:committed]))
            self.log("uncommitted_audit_discarded", None, reason=f"{len(lines) - committed} audit record(s) "
                     "belonged to a commit that failed; the event will be reprocessed", discarded=lines[committed:])
            # this record is saved with the next successful commit (no write inside a rollback)

    def _rollback(self) -> None:
        now = self.clock.now
        if (self.runtime / "state.json").exists():
            self._load_state()
        else:
            self._fresh_state()
        self.clock.now = now

    def _recover_inbox(self) -> None:
        """After a crash: finish any event that was received but never committed."""
        for eid, rec in list(self.inbox.items()):
            if rec["status"] == "received":
                self.log("event_recovered", None, event_id=eid, reason="received before restart, not yet processed")
                self.ingest_courier_event(rec["payload"])

    # ---------- ENTRY: courier webhook ----------
    def ingest_courier_event(self, event) -> dict:
        with self.lock:
            try:
                return self._ingest(event)
            except Exception:
                self._rollback()   # never leave half-applied state; the event stays "received" for retry
                raise

    def _ingest(self, event) -> dict:
        errs = policy.validate_event(event)
        eid = event.get("event_id") if isinstance(event, dict) else None
        self.log("event_received", None, event_id=eid if isinstance(eid, str) else None, event=event)
        if errs:
            self.log("event_rejected", None, event_id=eid if isinstance(eid, str) else None,
                     reason="invalid payload", errors=errs)
            self._flush()
            return {"result": "rejected", "errors": errs}
        event = policy.canonical_event(event)
        h = _event_hash(event)
        prior = self.inbox.get(eid)
        if prior:
            if prior["hash"] != h:   # same id, different content: never overwrite silently
                self.log("event_id_conflict", None, event_id=eid, reason="event_id reused with a different payload",
                         original=prior["payload"], incoming=event)
                self._alert(self.by_tracking.get(event["tracking_id"]), self.cfg["support_lead"], "review",
                            f"Courier reused event id {eid} with different data; check with courier.")
                self._flush()
                return {"result": "conflict"}
            if prior["status"] == "processed":
                self.log("duplicate_ignored", self.by_tracking.get(event["tracking_id"]), event_id=eid,
                         reason="event_id already processed; no side effects")
                self._flush()
                return {"result": "duplicate"}
            self.log("event_retry", None, event_id=eid, reason="previous attempt did not commit")
        else:
            self.inbox[eid] = {"hash": h, "status": "received", "payload": event, "received_at": self.clock.hhmm()}
            self._flush()   # durable receipt before any side effect
        result = self._apply(event, eid)
        self.inbox[eid].update(status="processed", result=result["result"])
        self._flush()
        return result

    def _apply(self, event: dict, eid: str) -> dict:
        oid = self.by_tracking.get(event["tracking_id"])
        courier = {k: event.get(k) for k in ("event_id", "tracking_id", "status", "revised_eta")}
        if not oid:   # incomplete data: investigate, never message a customer
            self._run_agent(None, "unmatched", courier, eid)
            return {"result": "unmatched"}
        order = self.orders[oid]
        occ = event.get("occurred_at")   # canonical: UTC ISO 8601, so string order == time order
        if occ and order["last_occurred"] and occ < order["last_occurred"]:
            self.log("stale_ignored", oid, event_id=eid, reason=f"occurred_at {occ} is older than {order['last_occurred']}",
                     prev_state=order["status"], new_state=order["status"])
            return {"result": "stale"}
        if order["status"] == "delivered":     # terminal
            if event["status"] == "delivered":
                self.log("duplicate_ignored", oid, event_id=eid, reason="repeat delivery; case already closed")
                return {"result": "duplicate"}
            self.log("conflicting_event", oid, event_id=eid, prev_state="delivered", new_state="delivered",
                     reason=f"courier says {event['status']!r} after delivery; delivered is terminal",
                     incoming=courier)
            self._run_agent(order, "conflict", courier, eid,
                            conflict=f"{event['status']} received after delivered")
            return {"result": "ignored", "conflict": True}
        fp = (event["status"], event.get("revised_eta"))
        if order["last_fp"] == fp:
            self.log("duplicate_ignored", oid, event_id=eid, reason="same status and ETA already handled under another event id")
            return {"result": "duplicate"}
        if event["status"] not in policy.TRANSITIONS[order["status"]]:
            self.log("transition_rejected", oid, event_id=eid, prev_state=order["status"], new_state=event["status"],
                     reason="transition not allowed")
            return {"result": "rejected"}
        prev = order["status"]
        order.update(status=event["status"], last_fp=fp, courier=courier, last_occurred=occ or order["last_occurred"])
        if event["status"] == "delayed":
            order["revised_eta"] = event.get("revised_eta")   # a new delay without an ETA makes the date unknown again
        self.log("order_status_changed", oid, event_id=eid, prev_state=prev, new_state=event["status"],
                 reason="courier update", revised_eta=order["revised_eta"])
        if event["status"] == "delayed" and not order["case_id"]:
            cid = f"CASE-{len(self.cases) + 1}"
            self.cases[cid] = {"case_id": cid, "order_id": oid, "status": "open", "opened_at": self.clock.hhmm(),
                               "closed_at": None, "reason": "courier delay"}
            order["case_id"] = cid
            self.log("case_opened", oid, event_id=eid, prev_state=None, new_state="open", case_id=cid,
                     reason="delay detected")
        self._run_agent(order, "webhook", courier, eid)
        return {"result": "processed", "order_id": oid}

    # ---------- TIMER: simulated clock ----------
    def advance_to(self, hhmm: str) -> None:
        with self.lock:
            if self.clock.is_past(hhmm):
                raise ValueError(f"simulated clock cannot move backwards ({self.clock.hhmm()} -> {hhmm})")
            try:
                self._advance(hhmm)
            except Exception:
                self._rollback()
                raise

    def _advance(self, hhmm: str) -> None:
        prev = self.clock.hhmm()
        self.clock.set(hhmm)
        self.log("clock_advanced", None, prev_state=prev, new_state=hhmm, reason="simulated clock")
        for order in self.orders.values():
            due = order["next_check"]
            if order["open"] and due and due <= self.clock.now:
                order["next_check"] = None   # each deadline fires exactly once
                self.log("follow_up_due", order["order_id"], reason=f"deadline {self.clock.hhmm(due)} reached")
                self._run_agent(order, "timer", order["courier"] or {}, None)
        self._flush()

    # ---------- human actions (each is one transaction) ----------
    def _txn(self, fn, *args):
        with self.lock:
            try:
                return fn(*args)
            except Exception:
                self._rollback()   # never leave a phantom approval/send in memory
                raise

    def _authorised(self, actor: str, action: str, ref: str, order_id: str | None) -> bool:
        if actor in self.cfg["approvers"]:
            return True
        self.log("action_refused", order_id, actor=actor, reason=f"{actor!r} is not authorised to {action}", ref=ref)
        self._flush()
        return False

    def _find_draft(self, draft_id: str) -> dict | None:
        return next((x for x in self.queue if x["id"] == draft_id), None)

    def _set_msg_state(self, d: dict, new: str, actor: str, reason: str) -> None:
        prev = d["status"]
        d["status"] = new
        d["history"].append({"t": self.clock.hhmm(), "state": new, "actor": actor, "reason": reason})
        self.log("message_state", d["order_id"], actor=actor, prev_state=prev, new_state=new, reason=reason,
                 draft_id=d["id"])

    def approve(self, draft_id: str, actor: str) -> bool:
        return self._txn(self._approve, draft_id, actor)

    def _approve(self, draft_id: str, actor: str) -> bool:
        d = self._find_draft(draft_id)
        if not self._authorised(actor, "approve messages", draft_id, d and d["order_id"]):
            return False
        if not d or d["status"] != PENDING:   # covers duplicate approval, rejected, cancelled
            self.log("approval_refused", d["order_id"] if d else None, actor=actor, draft_id=draft_id,
                     reason=f"message is {d['status'] if d else 'unknown'}, not {PENDING}")
            self._flush()
            return False
        order = self.orders[d["order_id"]]
        problems = []   # revalidate against CURRENT state, not the state when drafted
        if not order["open"]:
            problems.append("order is closed")
        if d.get("eta") != order["revised_eta"]:
            problems.append("ETA changed since the draft was written")
        problems += policy.message_violations(d["message"], order["revised_eta"], self.cfg)
        if problems:
            self._set_msg_state(d, CANCELLED, actor, f"approval blocked: {'; '.join(problems)}")
            self._flush()
            return False
        self._set_msg_state(d, APPROVED, actor, "approved by support lead")
        self.customer_outbox.append({"draft_id": d["id"], "order_id": d["order_id"], "channel": "whatsapp",
                                     "message": d["message"], "at": self.clock.hhmm(), "simulated": True})
        self._set_msg_state(d, SENT, "system", "simulated WhatsApp send (no real message leaves this app)")
        self._flush()
        return True

    def reject(self, draft_id: str, actor: str, reason: str = "rejected by support lead") -> bool:
        return self._txn(self._reject, draft_id, actor, reason)

    def _reject(self, draft_id: str, actor: str, reason: str) -> bool:
        d = self._find_draft(draft_id)
        if not self._authorised(actor, "reject messages", draft_id, d and d["order_id"]):
            return False
        if not d or d["status"] != PENDING:
            self.log("rejection_refused", d["order_id"] if d else None, actor=actor, draft_id=draft_id,
                     reason=f"message is {d['status'] if d else 'unknown'}, not {PENDING}")
            self._flush()
            return False
        self._set_msg_state(d, REJECTED, actor, reason)
        self._flush()
        return True

    def edit_draft(self, draft_id: str, actor: str, text: str) -> tuple[bool, list[str]]:
        return self._txn(self._edit, draft_id, actor, text)

    def _edit(self, draft_id: str, actor: str, text: str) -> tuple[bool, list[str]]:
        d = self._find_draft(draft_id)
        if not self._authorised(actor, "edit messages", draft_id, d and d["order_id"]):
            return False, ["not authorised"]
        if not d or d["status"] != PENDING:
            why = f"message is {d['status'] if d else 'unknown'}, not {PENDING}"
            self.log("edit_refused", d["order_id"] if d else None, actor=actor, draft_id=draft_id, reason=why)
            self._flush()
            return False, [why]
        errs = policy.message_violations(text, self.orders[d["order_id"]]["revised_eta"], self.cfg)
        if errs:
            self.log("edit_refused", d["order_id"], actor=actor, draft_id=draft_id, reason="; ".join(errs))
            self._flush()
            return False, errs
        d.setdefault("original_message", d["message"])
        d["message"], d["edited_by"] = text, actor
        self.log("message_edited", d["order_id"], actor=actor, draft_id=draft_id, reason="edited before approval",
                 new_message=text)
        self._flush()
        return True, []

    def reassign(self, order_id: str, new_owner: str, actor: str) -> bool:
        """Support lead takes over or hands the case to a teammate: owner -> new owner is exactly one handoff."""
        return self._txn(self._reassign, order_id, new_owner, actor)

    def _reassign(self, order_id: str, new_owner: str, actor: str) -> bool:
        if not self._authorised(actor, "reassign orders", order_id, order_id):
            return False
        order = self.orders.get(order_id)
        case_open = bool(order and order["case_id"] and self.cases[order["case_id"]]["status"] == "open")
        if not order or not order["open"] or not case_open or new_owner not in self.cfg["team"]:
            self.log("reassign_refused", order_id, actor=actor,
                     reason="no open case on this order, or owner not on the team")
            self._flush()
            return False
        changed = self._assign(order, new_owner, actor, f"reassigned by {actor}")
        self._flush()
        return changed

    # ---------- internals ----------
    def _facts(self, order: dict | None, trigger: str, courier: dict, conflict: str | None) -> dict:
        d = None
        if order:
            d = next((x for x in reversed(self.queue) if x["order_id"] == order["order_id"]), None)
        return {"trigger": trigger, "now": self.clock.hhmm(),
                "order": {k: order[k] for k in ("order_id", "tracking_id", "payment_status", "status",
                                                "revised_eta", "owner", "case_id")} if order else None,
                "courier": {k: courier.get(k) for k in ("event_id", "tracking_id", "status", "revised_eta")},
                "draft": {"id": d["id"], "status": d["status"], "eta": d.get("eta")} if d else None,
                "reminders_sent": order["reminders_sent"] if order else 0,
                "conflict": conflict}

    def _run_agent(self, order: dict | None, trigger: str, courier: dict, eid: str | None,
                   conflict: str | None = None) -> None:
        oid = order["order_id"] if order else None
        facts = self._facts(order, trigger, courier, conflict)
        prompt = agent.build_prompt(facts)
        rec = agent.recommend(facts, self.cfg)
        verdict = policy.enforce(rec, facts, self.cfg)
        self.log("agent_decision", oid, event_id=eid, actor="ai_recommender+policy", reason=rec["reason"],
                 facts=facts, prompt=prompt, decision=rec, policy=verdict,
                 guardrail_errors=verdict["blocked_reasons"])
        act, owner = verdict["final_action"], verdict["owner"]
        if not verdict["allowed"]:
            self._alert(oid, self.cfg["support_lead"], "review",
                        f"Policy blocked {rec['action']}: {'; '.join(verdict['blocked_reasons'])}")
            return
        if act in ("queue_customer_draft", "revise_draft"):
            self._assign(order, owner, "system", "delay needs a single owner")
            if act == "revise_draft":
                for d in self.queue:
                    if d["order_id"] == oid and d["status"] == PENDING:
                        self._set_msg_state(d, CANCELLED, "system", "superseded: courier sent a new ETA")
            self._queue_draft(order, rec, courier)
            for ia in rec["internal_actions"]:
                if ia == "chase_courier_for_eta":
                    self._alert(oid, owner, "chase_courier", "Ask the courier for a revised delivery date.")
        elif act == "nudge_owner":
            order["reminders_sent"] += 1
            self._alert(oid, owner, "nudge", "Follow-up due: customer update still awaiting your approval."
                        if facts["draft"] and facts["draft"]["status"] == PENDING else "Follow-up due on this order.")
        elif act == "escalate":
            order["reminders_sent"] += 1
            self._alert(oid, self.cfg["escalation_contact"], "escalation",
                        f"Second missed deadline; owner is still {owner}.")
        elif act == "chase_courier":
            self._alert(oid, owner, "chase_courier", "Customer informed; get a revised ETA from the courier.")
        elif act == "close_order":
            self._close(order, eid)
        elif act == "investigate_unmatched":
            self._alert(None, self.cfg["support_lead"], "investigate",
                        f"Courier event {courier.get('event_id')} has unknown tracking_id {courier.get('tracking_id')}.")
        elif act == "request_human_review":
            self._alert(oid, (order or {}).get("last_owner") or self.cfg["support_lead"], "review",
                        f"Conflicting courier data: {conflict}.")
        if rec.get("next_check_minutes") and act not in ("close_order",) and order and order["open"]:
            order["next_check"] = self.clock.plus(rec["next_check_minutes"])
            self.log("reminder_scheduled", oid, due=self.clock.hhmm(order["next_check"]), reason=rec["reason_code"])

    def _queue_draft(self, order: dict, rec: dict, courier: dict) -> None:
        did = f"D-{len(self.queue) + 1}"
        d = {"id": did, "order_id": order["order_id"], "status": DRAFT, "created": self.clock.hhmm(),
             "message": rec["draft"], "owner": order["owner"], "eta": courier.get("revised_eta"),
             "why": rec["reason"], "reason_code": rec["reason_code"], "history": []}
        self.queue.append(d)
        self.log("draft_queued", order["order_id"], draft_id=did, message=rec["draft"], reason=rec["reason_code"],
                 new_state=DRAFT)
        self._set_msg_state(d, PENDING, "system", "policy checks passed; waiting for human approval")

    def _assign(self, order: dict, owner: str, actor: str, reason: str) -> bool:
        if order["owner"] == owner:
            return False
        prev = order["owner"]
        # A handoff is responsibility moving from one existing owner to another.
        # The first assignment, reminders, escalations and closing the case are not handoffs.
        is_handoff = prev is not None
        order["owner"], order["last_owner"] = owner, owner
        if is_handoff:
            order["handoff_count"] += 1
        for d in self.queue:
            if d["order_id"] == order["order_id"] and d["status"] == PENDING:
                d["owner"] = owner
        self.outbox.append({"order_id": order["order_id"], "to": owner, "kind": "handoff" if is_handoff else "assign",
                            "note": f"{prev} handed this order to you; you own all follow-up." if is_handoff
                            else "You own all follow-up on this order.", "at": self.clock.hhmm()})
        self.log("ownership_transferred" if is_handoff else "ownership_assigned", order["order_id"], actor=actor,
                 prev_state=prev, new_state=owner, reason=reason, is_handoff=is_handoff,
                 handoff_count=order["handoff_count"])
        return True

    def _alert(self, oid: str | None, to: str, kind: str, note: str) -> None:
        """Staff-facing message leaving the system (Slack/helpdesk in production). Not a handoff."""
        self.outbox.append({"order_id": oid, "to": to, "kind": kind, "note": note, "at": self.clock.hhmm()})
        self.log("staff_alert", oid, to=to, alert_kind=kind, reason=note)

    def _close(self, order: dict, eid: str | None) -> None:
        oid, cancelled = order["order_id"], []
        if order["next_check"]:
            cancelled.append(f"reminder due {self.clock.hhmm(order['next_check'])}")
            order["next_check"] = None
        for d in self.queue:
            if d["order_id"] == oid and d["status"] in (DRAFT, PENDING):
                self._set_msg_state(d, CANCELLED, "system", "parcel delivered; message no longer needed")
                cancelled.append(f"unsent draft {d['id']}")
        order["open"] = False
        if order["case_id"]:
            c = self.cases[order["case_id"]]
            c.update(status="closed", closed_at=self.clock.hhmm())
            self.log("case_closed", oid, event_id=eid, prev_state="open", new_state="closed", case_id=c["case_id"],
                     reason="delivered")
        if order["owner"]:
            self.log("ownership_ended", oid, prev_state=order["owner"], new_state=None, reason="case closed")
            order["owner"] = None
        self.log("order_closed", oid, event_id=eid, reason="delivered", cancelled=cancelled)

    # ---------- reporting (all derived from real state) ----------
    def attention(self, order: dict) -> str:
        if not order["open"]:
            return "closed"
        if order["next_check"] and order["next_check"] <= self.clock.now:
            return "overdue"
        if any(d["order_id"] == order["order_id"] and d["status"] == PENDING for d in self.queue):
            return "owner_notified" if order["reminders_sent"] else "awaiting_approval"
        return "on_track" if order["case_id"] else "no_exception"

    def stats(self) -> dict:
        k = lambda kind: sum(1 for r in self.trace if r["kind"] == kind)
        opened = [o for o in self.orders.values() if o["open"]]
        return {
            "total_orders": len(self.orders),
            "events_received": k("event_received"),
            "unique_events": sum(1 for v in self.inbox.values() if v["status"] == "processed"),
            "duplicates_suppressed": k("duplicate_ignored"),
            "stale_ignored": k("stale_ignored"),
            "conflicts": k("conflicting_event") + k("event_id_conflict"),
            "rejected_events": k("event_rejected"),
            "cases_total": len(self.cases),
            "open_exceptions": sum(1 for c in self.cases.values() if c["status"] == "open"),
            "delayed_orders": sum(1 for o in opened if o["status"] == "delayed"),
            "awaiting_approval": sum(d["status"] == PENDING for d in self.queue),
            "drafts_created": len(self.queue),
            "drafts_pending": sum(d["status"] == PENDING for d in self.queue),
            "overdue_followups": sum(1 for o in opened if o["next_check"] and o["next_check"] <= self.clock.now),
            "pending_reminders": sum(1 for o in opened if o["next_check"]),
            "closed_orders": sum(1 for o in self.orders.values() if not o["open"]),
            "active_owners": sum(1 for o in opened if o["owner"]),
            "ownership_handoffs": sum(o["handoff_count"] for o in self.orders.values()),
            "nudges": sum(1 for h in self.outbox if h["kind"] == "nudge"),
            "customer_messages_sent": len(self.customer_outbox),
        }

    def handoff_count(self, oid: str) -> int:
        return self.orders[oid]["handoff_count"]
