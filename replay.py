#!/usr/bin/env python3
"""Replay the SP-1042 case end to end:  python3 replay.py   (add --json for the raw audit trail)"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from supervisor import scenario
from supervisor.clock import SimClock
from supervisor.core import Supervisor

SEP = "=" * 80
SHOW = {"event_received", "event_rejected", "duplicate_ignored", "stale_ignored", "conflicting_event",
        "event_id_conflict", "order_status_changed", "case_opened", "agent_decision", "ownership_assigned",
        "ownership_transferred", "draft_queued", "message_state", "staff_alert", "reminder_scheduled", "clock_advanced",
        "follow_up_due", "case_closed", "ownership_ended", "order_closed"}


def line(r: dict) -> str:
    k = r["kind"]
    if k == "event_received":
        e = r["event"]; return f"{e['event_id']} received: tracking={e['tracking_id']} status={e['status']} revised_eta={e['revised_eta']}"
    if k == "agent_decision":
        d, p = r["decision"], r["policy"]
        s = f"AI recommends {d['action']} [{d['reason_code']}] - {d['reason']}"
        s += f"\n{'':24}known: {'; '.join(d['known'])}"
        if d["unknown"]:
            s += f"\n{'':24}UNKNOWN: {'; '.join(d['unknown'])}"
        s += f"\n{'':24}policy: {'ALLOWED' if p['allowed'] else 'BLOCKED ' + str(p['blocked_reasons'])} -> owner {p['owner']}"
        return s
    if k == "order_status_changed":
        return f"order matched; status {r['prev_state']} -> {r['new_state']} (revised_eta={r['revised_eta']})"
    if k == "ownership_assigned":
        return f"initial owner: {r['new_state']} (first assignment, not a handoff; by {r['actor']})"
    if k == "ownership_transferred":
        return f"HANDOFF #{r['handoff_count']}: {r['prev_state']} -> {r['new_state']} (by {r['actor']})"
    if k == "message_state":
        return f"message {r['draft_id']}: {r['prev_state']} -> {r['new_state']} ({r['reason']})"
    if k == "staff_alert":
        return f"to {r['to']} [{r['alert_kind']}]: {r['reason']}"
    if k == "draft_queued":
        return f"{r['draft_id']} drafted for approval"
    if k in ("case_opened", "case_closed"):
        return f"{r['case_id']} {r['new_state']}"
    if k == "reminder_scheduled":
        return f"follow-up due {r['due']}"
    if k == "ownership_ended":
        return f"owner {r['prev_state']} released ({r['reason']})"
    if k == "order_closed":
        return f"cancelled: {', '.join(r['cancelled']) or 'nothing pending'}"
    if k == "clock_advanced":
        return f"{r['prev_state']} -> {r['new_state']}"
    return r.get("reason") or ""


def main() -> None:
    sup = Supervisor(SimClock("2026-12-07", "09:00"), runtime_dir=Path("runtime"))
    for step in scenario.STEPS:
        start = len(sup.trace)
        res = scenario.run_step(sup, step)
        print(f"\n{SEP}\n{step['title']}   -> result: {res['result']}\n{SEP}")
        for r in sup.trace[start:]:
            if r["kind"] in SHOW:
                print(f"{r['t']}  {r['kind']:<20} {r['order_id'] or '-':<8} {line(r)}")
        o = sup.orders["SP-1042"]
        print(f"\n  >> owner of next update: {o['owner'] or 'nobody (case closed)'} | handoffs: {o['handoff_count']} | "
              f"attention: {sup.attention(o)} | next follow-up: {sup.clock.hhmm(o['next_check']) if o['next_check'] else 'none'}")
        if step["id"] == "delay":
            d = sup.queue[0]
            print(f"  >> MESSAGE READY FOR REVIEW [{d['id']} {d['status']}], not sent:\n     \"{d['message']}\"")
            print("  >> KNOWN: payment confirmed, TR-77 = SP-1042, courier says delayed.  "
                  "UNKNOWN: revised delivery date (never guessed).")
    s, o = sup.stats(), sup.orders["SP-1042"]
    print(f"\n{SEP}\nFINAL SUMMARY\n{SEP}")
    rows = [("Total orders", s["total_orders"]), ("Unique events processed", s["unique_events"]),
            ("Duplicate events ignored", s["duplicates_suppressed"]), ("Support cases", s["cases_total"]),
            ("Customer drafts created", s["drafts_created"]), ("Open cases", s["open_exceptions"]),
            ("Ownership handoffs", s["ownership_handoffs"]), ("Pending approvals", s["awaiting_approval"]),
            ("Pending reminders", s["pending_reminders"]), ("Customer messages sent", s["customer_messages_sent"]),
            ("Final order status", f"{o['status']} (case {sup.cases[o['case_id']]['status']})"),
            ("Draft states", ", ".join(f"{d['id']}={d['status']}" for d in sup.queue))]
    for k, v in rows:
        print(f"  {k:<26} {v}")
    print("\nAudit trail: runtime/trace.jsonl   State: runtime/state.json")
    if "--json" in sys.argv:
        import json; print(json.dumps(sup.trace, indent=2))


if __name__ == "__main__":
    main()
