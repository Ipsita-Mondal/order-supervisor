"""Business-behaviour tests written from the brief, not from the implementation."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from supervisor import agent, policy, scenario
from supervisor.clock import SimClock
from supervisor.core import CANCELLED, PENDING, REJECTED, SENT, Supervisor
from supervisor.server import make_handler

EV = scenario.EVENTS
LEAD = "support_lead"
OID = "SP-1042"


def new(dirpath=None, resume=False, at="09:00"):
    return Supervisor(SimClock("2026-12-07", at), runtime_dir=Path(dirpath or tempfile.mkdtemp()), resume=resume)


def delayed(**kw):
    return {**EV["E-51"], **kw}


def at(s, hhmm, ev):
    s.clock.set(hhmm)
    return s.ingest_courier_event(ev)


def kinds(s):
    return [r["kind"] for r in s.trace]


class RequiredScenario(unittest.TestCase):
    def setUp(self):
        self.s = new()
        self.res = [scenario.run_step(self.s, st) for st in scenario.STEPS[:1]]

    def test_0920_delay_creates_one_case_one_owner_one_pending_message(self):
        s = self.s
        self.assertEqual(self.res[0]["result"], "processed")
        self.assertEqual(len(s.cases), 1)
        self.assertEqual(s.orders[OID]["owner"], LEAD)
        self.assertEqual(s.handoff_count(OID), 0)                     # first assignment is not a handoff
        self.assertEqual([d["status"] for d in s.queue], [PENDING])
        self.assertEqual(s.customer_outbox, [])
        self.assertIsNone(s.orders[OID]["revised_eta"])
        self.assertEqual(s.clock.hhmm(s.orders[OID]["next_check"]), "10:20")

    def test_0921_replay_has_no_side_effects(self):
        s = self.s
        before = (len(s.queue), len(s.outbox), len(s.cases), s.handoff_count(OID), s.orders[OID]["next_check"])
        self.assertEqual(scenario.run_step(s, scenario.STEPS[1])["result"], "duplicate")
        self.assertEqual(before, (len(s.queue), len(s.outbox), len(s.cases), s.handoff_count(OID), s.orders[OID]["next_check"]))

    def test_1020_silence_notifies_existing_owner_without_new_message_or_handoff(self):
        s = self.s
        scenario.run_step(s, scenario.STEPS[1]); scenario.run_step(s, scenario.STEPS[2])
        nudges = [h for h in s.outbox if h["kind"] == "nudge"]
        self.assertEqual(len(nudges), 1); self.assertEqual(nudges[0]["to"], LEAD)
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.handoff_count(OID), 0)
        self.assertEqual(s.customer_outbox, [])

    def test_1100_delivery_closes_case_and_cancels_everything(self):
        s = self.s
        for st in scenario.STEPS[1:]:
            scenario.run_step(s, st)
        o = s.orders[OID]
        self.assertEqual(o["status"], "delivered"); self.assertFalse(o["open"])
        self.assertIsNone(o["owner"]); self.assertIsNone(o["next_check"])
        self.assertEqual(s.cases[o["case_id"]]["status"], "closed")
        self.assertEqual(s.queue[0]["status"], CANCELLED)
        st = s.stats()
        self.assertEqual((st["pending_reminders"], st["awaiting_approval"], st["customer_messages_sent"]), (0, 0, 0))
        self.assertEqual(st["ownership_handoffs"], 0)


class Idempotency(unittest.TestCase):
    def test_old_event_id_replayed_after_state_moved_is_still_duplicate(self):
        # Only the event-id check can catch this: the status/ETA fingerprint has changed in between.
        s = new(); at(s, "09:20", EV["E-51"])
        at(s, "09:30", {"event_id": "E-53", "tracking_id": "TR-77", "status": "in_transit", "revised_eta": None})
        self.assertEqual(at(s, "09:40", EV["E-51"])["result"], "duplicate")
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.orders[OID]["status"], "in_transit")

    def test_same_id_different_payload_is_conflict_not_duplicate(self):
        s = new(); at(s, "09:20", delayed())
        r = at(s, "09:25", delayed(revised_eta="9 Dec"))
        self.assertEqual(r["result"], "conflict")
        self.assertIsNone(s.orders[OID]["revised_eta"])           # original kept, not overwritten
        self.assertIn("event_id_conflict", kinds(s))
        self.assertEqual(len(s.queue), 1)

    def test_missing_tracking_id_rejected_without_state_change(self):
        s = new(); r = s.ingest_courier_event({"event_id": "E-1", "status": "delayed"})
        self.assertEqual(r["result"], "rejected"); self.assertEqual(s.orders[OID]["status"], "shipped")
        self.assertEqual(s.inbox, {})

    def test_invalid_payloads_rejected(self):
        s = new()
        for bad in ([], "x", {"event_id": "E-1", "tracking_id": "TR-77", "status": "teleported"},
                    {"event_id": "E-1", "tracking_id": "TR-77", "status": "delayed", "revised_eta": 5},
                    {"event_id": "", "tracking_id": "TR-77", "status": "delayed"}):
            self.assertEqual(s.ingest_courier_event(bad)["result"], "rejected", bad)
        self.assertEqual(s.queue, []); self.assertEqual(s.orders[OID]["status"], "shipped")

    def test_unknown_tracking_is_investigated_never_messaged(self):
        s = new(); r = at(s, "09:20", delayed(event_id="E-9", tracking_id="TR-404"))
        self.assertEqual(r["result"], "unmatched"); self.assertEqual(s.queue, [])
        d = next(x for x in s.trace if x["kind"] == "agent_decision")
        self.assertEqual(d["decision"]["action"], "investigate_unmatched")

    def test_repeat_delivery_closes_only_once(self):
        s = new(); at(s, "09:20", EV["E-51"]); at(s, "11:00", EV["E-52"])
        r = at(s, "11:05", {**EV["E-52"], "event_id": "E-52b"})
        self.assertEqual(r["result"], "duplicate")
        self.assertEqual(kinds(s).count("order_closed"), 1); self.assertEqual(kinds(s).count("case_closed"), 1)

    def test_delay_after_delivery_is_conflict_and_cannot_reopen(self):
        s = new(); at(s, "09:20", EV["E-51"]); at(s, "11:00", EV["E-52"])
        r = at(s, "11:30", delayed(event_id="E-70"))
        self.assertTrue(r.get("conflict")); self.assertEqual(s.orders[OID]["status"], "delivered")
        self.assertFalse(s.orders[OID]["open"]); self.assertIn("conflicting_event", kinds(s))
        d = [x for x in s.trace if x["kind"] == "agent_decision"][-1]
        self.assertEqual(d["decision"]["action"], "request_human_review")
        self.assertEqual(len(s.queue), 1)

    def test_crash_mid_processing_then_restart_processes_exactly_once(self):
        d = tempfile.mkdtemp(); s = new(d, at="09:20")
        with mock.patch.object(Supervisor, "_queue_draft", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                s.ingest_courier_event(EV["E-51"])
        self.assertEqual(s.queue, []); self.assertEqual(s.orders[OID]["owner"], None)   # rolled back
        s2 = new(d, resume=True)                                                          # restart
        self.assertEqual(len(s2.queue), 1); self.assertEqual(s2.handoff_count(OID), 0)
        self.assertEqual(s2.ingest_courier_event(EV["E-51"])["result"], "duplicate")

    def test_retry_after_failure_in_same_process(self):
        s = new(at="09:20")
        with mock.patch.object(Supervisor, "_queue_draft", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                s.ingest_courier_event(EV["E-51"])
        self.assertEqual(s.ingest_courier_event(EV["E-51"])["result"], "processed")
        self.assertEqual(len(s.queue), 1)


class EtaHandling(unittest.TestCase):
    def test_valid_eta_updates_order_and_message_uses_only_it(self):
        s = new(); at(s, "09:20", delayed(revised_eta="9 Dec"))
        self.assertEqual(s.orders[OID]["revised_eta"], "9 Dec")
        self.assertIn("9 Dec", s.queue[0]["message"])
        self.assertEqual(policy.message_violations(s.queue[0]["message"], "9 Dec", s.cfg), [])

    def test_eta_then_new_delay_without_eta_makes_date_unknown_again(self):
        s = new(); at(s, "09:20", delayed(revised_eta="9 Dec")); at(s, "09:40", delayed(event_id="E-60"))
        self.assertIsNone(s.orders[OID]["revised_eta"])
        self.assertNotIn("9 Dec", s.queue[-1]["message"])
        self.assertEqual([d["status"] for d in s.queue], [CANCELLED, PENDING])

    def test_guardrail_catches_fabricated_dates(self):
        cfg = {"customer_update_promise": "1:00 PM"}
        for bad in ("Arriving Friday", "It will be delivered by 12 Dec", "Expect it on Dec 12",
                    "Should arrive tomorrow", "Delivery on 12/12", "within 2 days"):
            self.assertTrue(policy.message_violations(bad, None, cfg), bad)
        self.assertEqual(policy.message_violations("We'll update you by 1:00 PM today.", None, cfg), [])


class Approval(unittest.TestCase):
    def setUp(self):
        self.s = new(); at(self.s, "09:20", EV["E-51"])

    def test_unauthorised_actor_cannot_approve(self):
        self.assertFalse(self.s.approve("D-1", "support_agent_1"))
        self.assertEqual(self.s.queue[0]["status"], PENDING); self.assertEqual(self.s.customer_outbox, [])

    def test_approval_sends_simulated_once(self):
        self.assertTrue(self.s.approve("D-1", LEAD))
        self.assertFalse(self.s.approve("D-1", LEAD))                 # duplicate approval
        self.assertEqual(len(self.s.customer_outbox), 1)
        self.assertTrue(self.s.customer_outbox[0]["simulated"])
        self.assertEqual(self.s.queue[0]["status"], SENT)
        states = [h["state"] for h in self.s.queue[0]["history"]]
        self.assertEqual(states, [PENDING, "APPROVED", SENT])

    def test_rejected_cannot_be_approved(self):
        self.assertTrue(self.s.reject("D-1", LEAD, "tone"))
        self.assertFalse(self.s.approve("D-1", LEAD))
        self.assertEqual(self.s.queue[0]["status"], REJECTED); self.assertEqual(self.s.customer_outbox, [])

    def test_approval_after_delivery_refused(self):
        at(self.s, "11:00", EV["E-52"])
        self.assertFalse(self.s.approve("D-1", LEAD)); self.assertEqual(self.s.customer_outbox, [])

    def test_approval_revalidates_against_current_eta(self):
        # ETA arrives while D-1 is pending -> D-1 cancelled and replaced; approving the old one fails
        at(self.s, "09:40", delayed(event_id="E-60", revised_eta="9 Dec"))
        self.assertFalse(self.s.approve("D-1", LEAD))
        self.assertTrue(self.s.approve("D-2", LEAD))
        self.assertIn("9 Dec", self.s.customer_outbox[0]["message"])

    def test_edit_is_checked_by_policy(self):
        ok, errs = self.s.edit_draft("D-1", LEAD, "Hi, your parcel arrives tomorrow!")
        self.assertFalse(ok); self.assertTrue(errs)
        ok, _ = self.s.edit_draft("D-1", LEAD, "Hi, your order SP-1042 is delayed; we'll update you by 1:00 PM today.")
        self.assertTrue(ok); self.assertTrue(self.s.approve("D-1", LEAD))
        self.assertIn("we'll update you", self.s.customer_outbox[0]["message"])

    def test_no_message_leaves_while_pending(self):
        self.s.advance_to("10:20"); self.s.advance_to("11:20")
        self.assertEqual(self.s.customer_outbox, [])


class Ownership(unittest.TestCase):
    def test_reassignment_counts_one_handoff_and_one_owner(self):
        s = new(); at(s, "09:20", EV["E-51"])
        self.assertTrue(s.reassign(OID, "support_agent_1", LEAD))
        self.assertFalse(s.reassign(OID, "support_agent_1", LEAD))   # no-op, not a second handoff
        self.assertEqual(s.handoff_count(OID), 1); self.assertEqual(s.orders[OID]["owner"], "support_agent_1")
        self.assertEqual(s.queue[0]["owner"], "support_agent_1")

    def test_only_lead_can_reassign_and_only_to_team(self):
        s = new(); at(s, "09:20", EV["E-51"])
        self.assertFalse(s.reassign(OID, "support_agent_1", "support_agent_2"))
        self.assertFalse(s.reassign(OID, "stranger", LEAD))
        self.assertEqual(s.handoff_count(OID), 0)

    def test_concurrent_reassignments_leave_one_owner(self):
        s = new(); at(s, "09:20", EV["E-51"])
        ts = [threading.Thread(target=s.reassign, args=(OID, o, LEAD)) for o in ["support_agent_1", "support_agent_2"] * 10]
        [t.start() for t in ts]; [t.join() for t in ts]
        transfers = [r for r in s.trace if r["kind"] == "ownership_transferred"]
        self.assertEqual(s.handoff_count(OID), len(transfers))
        self.assertEqual(s.orders[OID]["owner"], transfers[-1]["new_state"])
        self.assertTrue(all(t["prev_state"] != t["new_state"] for t in transfers))

    def test_nudges_are_not_handoffs_and_closed_order_cannot_be_reassigned(self):
        s = new(); at(s, "09:20", EV["E-51"]); s.advance_to("10:20"); s.advance_to("11:20")
        self.assertEqual(s.handoff_count(OID), 0)
        at(s, "11:30", EV["E-52"])
        self.assertFalse(s.reassign(OID, "support_agent_1", LEAD))


class FollowUps(unittest.TestCase):
    def test_deadline_fires_once_even_if_clock_set_again(self):
        s = new(); at(s, "09:20", EV["E-51"]); s.advance_to("10:20"); s.advance_to("10:20"); s.advance_to("10:50")
        self.assertEqual(sum(h["kind"] == "nudge" for h in s.outbox), 1)

    def test_second_miss_escalates_then_stops(self):
        s = new(); at(s, "09:20", EV["E-51"])
        for t in ("10:20", "11:20", "12:20", "13:20"):
            s.advance_to(t)
        kinds_ = [h["kind"] for h in s.outbox]
        self.assertEqual((kinds_.count("nudge"), kinds_.count("escalation")), (1, 1))
        self.assertEqual(len(s.queue), 1)

    def test_restart_does_not_duplicate_follow_up(self):
        d = tempfile.mkdtemp(); s = new(d); at(s, "09:20", EV["E-51"]); s.advance_to("10:20")
        s2 = new(d, resume=True); s2.advance_to("10:20")
        self.assertEqual(sum(h["kind"] == "nudge" for h in s2.outbox), 1)
        self.assertEqual(s2.clock.hhmm(s2.orders[OID]["next_check"]), "11:20")

    def test_delivery_cancels_reminder(self):
        s = new(); at(s, "09:20", EV["E-51"]); at(s, "10:00", EV["E-52"]); s.advance_to("12:00")
        self.assertEqual(sum(h["kind"] in ("nudge", "escalation") for h in s.outbox), 0)


class DecisionEngine(unittest.TestCase):
    cfg = {"brand": "x", "support_lead": LEAD, "reminder_after_minutes": 60, "customer_update_promise": "1:00 PM"}

    def facts(self, trigger="webhook", status="delayed", eta=None, order=True, draft=None, conflict=None):
        o = {"order_id": OID, "tracking_id": "TR-77", "payment_status": "confirmed", "status": status,
             "revised_eta": eta, "owner": None, "case_id": None} if order else None
        return {"trigger": trigger, "order": o, "draft": draft, "reminders_sent": 0, "conflict": conflict,
                "courier": {"event_id": "E", "tracking_id": "TR-77", "status": status, "revised_eta": eta}}

    def test_five_variations_give_distinct_recommendations(self):
        out = {
            "missing_eta": agent.recommend(self.facts(), self.cfg),
            "known_eta": agent.recommend(self.facts(eta="9 Dec"), self.cfg),
            "delivered": agent.recommend(self.facts(status="delivered"), self.cfg),
            "unknown_order": agent.recommend(self.facts(trigger="unmatched", order=False), self.cfg),
            "conflict": agent.recommend(self.facts(trigger="conflict", conflict="delayed after delivered"), self.cfg),
        }
        self.assertEqual(out["missing_eta"]["reason_code"], "DELAY_ETA_UNKNOWN")
        self.assertIn("chase_courier_for_eta", out["missing_eta"]["internal_actions"])
        self.assertIn("revised delivery date (courier sent null)", out["missing_eta"]["unknown"])
        self.assertEqual(out["known_eta"]["reason_code"], "DELAY_ETA_KNOWN"); self.assertIn("9 Dec", out["known_eta"]["draft"])
        self.assertEqual(out["delivered"]["action"], "close_order")
        self.assertEqual(out["unknown_order"]["action"], "investigate_unmatched"); self.assertIsNone(out["unknown_order"]["draft"])
        self.assertEqual(out["conflict"]["action"], "request_human_review")
        self.assertEqual(len({o["reason_code"] for o in out.values()}), 5)
        self.assertFalse(any(o["sends_message"] for o in out.values()))

    def test_policy_blocks_bad_recommendation(self):
        f = self.facts()
        bad = {"action": "queue_customer_draft", "draft": "It arrives tomorrow", "sends_message": False}
        v = policy.enforce(bad, f, {**self.cfg, "support_lead": LEAD})
        self.assertFalse(v["allowed"]); self.assertEqual(v["final_action"], "request_human_review")
        self.assertTrue(policy.violations({"action": "no_action", "sends_message": True}, f, self.cfg))
        self.assertTrue(policy.violations({"action": "queue_customer_draft", "draft": "ok"}, self.facts(trigger="unmatched", order=False), self.cfg))

    def test_trace_exposes_prompt_input_output_and_policy(self):
        s = new(); at(s, "09:20", EV["E-51"])
        d = next(r for r in s.trace if r["kind"] == "agent_decision")
        for k in ("facts", "prompt", "decision", "policy"):
            self.assertIn(k, d)
        self.assertIn('"revised_eta": null', d["prompt"])


class Audit(unittest.TestCase):
    def test_audit_records_have_required_fields_and_are_append_only(self):
        d = tempfile.mkdtemp(); s = new(d); scenario.run_all(s)
        for r in s.trace:
            for k in ("seq", "t", "kind", "order_id", "event_id", "actor", "prev_state", "new_state", "reason"):
                self.assertIn(k, r)
        self.assertEqual([r["seq"] for r in s.trace], list(range(1, len(s.trace) + 1)))
        lines = [json.loads(l) for l in (Path(d) / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(lines, s.trace)
        s2 = new(d, resume=True); s2.advance_to("12:00")
        lines2 = [json.loads(l) for l in (Path(d) / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(lines2[:len(lines)], lines)   # earlier records untouched

    def test_replay_is_deterministic(self):
        a, b = new(), new(); scenario.run_all(a); scenario.run_all(b)
        self.assertEqual(a.trace, b.trace); self.assertEqual(a.queue, b.queue); self.assertEqual(a.outbox, b.outbox)


class Http(unittest.TestCase):
    def setUp(self):
        self.holder = {"sup": new()}
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.holder))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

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

    def test_full_flow_over_http(self):
        self.assertEqual(self.post("/api/run-all", {})[0], 200)
        with urllib.request.urlopen(self.base + "/api/state") as r:
            st = json.load(r)
        self.assertEqual(st["stats"]["ownership_handoffs"], 0)
        self.assertEqual(st["orders"][0]["attention"], "closed")

    def test_invalid_webhook_is_400_and_unauthorised_approval_409(self):
        self.assertEqual(self.post("/webhooks/courier", {"event_id": "E-1"})[0], 400)
        self.post("/api/step", {"step": "delay"})
        self.assertEqual(self.post("/api/drafts/D-1/approve", {"actor": "support_agent_1"})[0], 409)
        self.assertEqual(self.post("/api/drafts/D-1/approve", {"actor": LEAD})[0], 200)

    def test_reset_clears_everything(self):
        self.post("/api/step", {"step": "delay"}); self.post("/api/reset", {})
        s = self.holder["sup"]
        self.assertEqual((s.queue, s.outbox, s.cases, s.inbox), ([], [], {}, {}))


if __name__ == "__main__":
    unittest.main()
