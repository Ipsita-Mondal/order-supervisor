"""Final submission checks: handoff meaning, follow-up timing, the exact scenario, approval edge cases."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from supervisor import scenario
from supervisor.clock import SimClock
from supervisor.core import CANCELLED, PENDING, SENT, Supervisor
from supervisor.server import make_handler

EV = scenario.EVENTS
LEAD, OID = "support_lead", "SP-1042"


def new(at="09:00"):
    return Supervisor(SimClock("2026-12-07", at), runtime_dir=Path(tempfile.mkdtemp()))


def kinds(s):
    return [r["kind"] for r in s.trace]


class HandoffSemantics(unittest.TestCase):
    def setUp(self):
        self.s = new("09:20"); self.s.ingest_courier_event(EV["E-51"])

    def test_initial_assignment_is_not_a_handoff(self):
        self.assertEqual(self.s.orders[OID]["owner"], LEAD)
        self.assertEqual(self.s.handoff_count(OID), 0)
        self.assertEqual(kinds(self.s).count("ownership_assigned"), 1)
        self.assertEqual(kinds(self.s).count("ownership_transferred"), 0)
        a = next(r for r in self.s.trace if r["kind"] == "ownership_assigned")
        self.assertIsNone(a["prev_state"]); self.assertFalse(a["is_handoff"])

    def test_reminders_and_escalation_to_same_owner_are_not_handoffs(self):
        for t in ("10:20", "11:20", "12:20"):
            self.s.advance_to(t)
        out = [h["kind"] for h in self.s.outbox]
        self.assertIn("nudge", out); self.assertIn("escalation", out)
        self.assertEqual(self.s.handoff_count(OID), 0)
        self.assertEqual(self.s.orders[OID]["owner"], LEAD)

    def test_genuine_transfer_increments_exactly_once(self):
        self.assertTrue(self.s.reassign(OID, "support_agent_1", LEAD))
        self.assertEqual(self.s.handoff_count(OID), 1)
        self.assertFalse(self.s.reassign(OID, "support_agent_1", LEAD))    # same owner: no-op
        self.assertEqual(self.s.handoff_count(OID), 1)
        t = [r for r in self.s.trace if r["kind"] == "ownership_transferred"]
        self.assertEqual(len(t), 1)
        self.assertEqual((t[0]["prev_state"], t[0]["new_state"], t[0]["is_handoff"]), (LEAD, "support_agent_1", True))
        self.assertEqual([h["kind"] for h in self.s.outbox].count("handoff"), 1)
        self.assertTrue(self.s.reassign(OID, "support_agent_2", LEAD))     # second genuine transfer
        self.assertEqual(self.s.handoff_count(OID), 2)

    def test_closing_the_case_is_not_a_handoff(self):
        self.s.reassign(OID, "support_agent_1", LEAD)
        self.s.clock.set("11:00"); self.s.ingest_courier_event(EV["E-52"])
        self.assertEqual(self.s.handoff_count(OID), 1)
        self.assertIsNone(self.s.orders[OID]["owner"])


class FollowUpTiming(unittest.TestCase):
    def test_1020_owner_gets_attention_despite_1pm_customer_promise(self):
        s = new("09:20"); s.ingest_courier_event(EV["E-51"])
        self.assertIn("1:00 PM", s.queue[0]["message"])                     # promise to the customer
        self.assertEqual(s.clock.hhmm(s.orders[OID]["next_check"]), "10:20")  # internal follow-up timer
        s.advance_to("10:20")
        nudges = [h for h in s.outbox if h["kind"] == "nudge"]
        self.assertEqual(len(nudges), 1)
        self.assertEqual((nudges[0]["to"], nudges[0]["at"]), (LEAD, "10:20"))
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.customer_outbox, [])


class ExactScenario(unittest.TestCase):
    def test_four_steps_final_state(self):
        s = new()
        results = scenario.run_all(s)
        st, o = s.stats(), s.orders[OID]
        self.assertEqual([r["result"] for r in results], ["processed", "duplicate", "clock_advanced", "processed"])
        self.assertEqual(st["total_orders"], 1)
        self.assertEqual(st["cases_total"], 1)
        self.assertEqual(st["unique_events"], 2)
        self.assertEqual(st["duplicates_suppressed"], 1)
        self.assertEqual(st["ownership_handoffs"], 0)
        self.assertEqual(st["drafts_created"], 1)
        self.assertEqual(st["customer_messages_sent"], 0)
        self.assertEqual(st["drafts_pending"], 0)
        self.assertEqual(st["pending_reminders"], 0)
        self.assertEqual(st["open_exceptions"], 0)
        self.assertEqual(o["status"], "delivered")
        self.assertEqual(s.queue[0]["status"], CANCELLED)

    def test_approved_before_delivery_counts_one_sent(self):
        s = new()
        scenario.run_step(s, scenario.STEPS[0]); self.assertTrue(s.approve("D-1", LEAD))
        for st in scenario.STEPS[1:]:
            scenario.run_step(s, st)
        self.assertEqual(s.stats()["customer_messages_sent"], 1)
        self.assertEqual(s.queue[0]["status"], SENT)                         # a sent message is not "cancelled"
        self.assertEqual(s.stats()["drafts_pending"], 0)


class ApprovalOverHttp(unittest.TestCase):
    def setUp(self):
        self.holder = {"sup": new()}
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.holder))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.post("/api/step", {"step": "delay"})

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def approve(self, draft="D-1", actor=LEAD):
        return self.post(f"/api/drafts/{draft}/approve", {"actor": actor})[0]

    def test_approve_immediately_before_delivery(self):
        self.assertEqual(self.approve(), 200)
        self.post("/api/step", {"step": "delivery"})
        s = self.holder["sup"]
        self.assertEqual(len(s.customer_outbox), 1); self.assertEqual(s.queue[0]["status"], SENT)

    def test_approve_after_delivery_rejected(self):
        self.post("/api/step", {"step": "delivery"})
        self.assertEqual(self.approve(), 409)
        self.assertEqual(self.holder["sup"].customer_outbox, [])

    def test_approve_after_cancellation_rejected(self):
        # A new ETA cancels D-1 and replaces it with D-2.
        self.post("/webhooks/courier", {"event_id": "E-60", "tracking_id": "TR-77", "status": "delayed", "revised_eta": "9 Dec"})
        s = self.holder["sup"]
        self.assertEqual([d["status"] for d in s.queue], [CANCELLED, PENDING])
        self.assertEqual(self.approve("D-1"), 409)
        self.assertEqual(self.approve("D-2"), 200)
        self.assertEqual(len(s.customer_outbox), 1)

    def test_repeated_and_unauthorised_and_unknown_approvals_rejected(self):
        self.assertEqual(self.approve(actor="support_agent_1"), 409)
        self.assertEqual(self.approve(), 200)
        self.assertEqual(self.approve(), 409)
        self.assertEqual(self.approve("D-99"), 409)
        self.assertEqual(self.post("/api/drafts/D-1/reject", {"actor": LEAD})[0], 409)
        self.assertEqual(len(self.holder["sup"].customer_outbox), 1)


if __name__ == "__main__":
    unittest.main()
