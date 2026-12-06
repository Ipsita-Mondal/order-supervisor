"""Adversarial tests: written to break the implementation, from the evaluator's point of view."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from supervisor import scenario
from supervisor.clock import SimClock
from supervisor.core import CANCELLED, PENDING, SENT, Supervisor
from supervisor.server import make_handler

EV = scenario.EVENTS
LEAD, OID = "support_lead", "SP-1042"


def new(d=None, resume=False, at="09:00"):
    return Supervisor(SimClock("2026-12-07", at), runtime_dir=Path(d or tempfile.mkdtemp()), resume=resume)


def at(s, hhmm, ev):
    s.clock.set(hhmm)
    return s.ingest_courier_event(ev)


def count(s, kind):
    return sum(1 for r in s.trace if r["kind"] == kind)


# ---------------------------------------------------------------- duplicates with conflicting payloads
class ConflictingPayloads(unittest.TestCase):
    def test_retry_omitting_null_field_is_duplicate_not_conflict(self):
        # Couriers often drop null fields on retry. Same facts -> same event, not a conflict.
        s = new(); at(s, "09:20", EV["E-51"])
        retry = {k: v for k, v in EV["E-51"].items() if k != "revised_eta"}
        self.assertEqual(at(s, "09:21", retry)["result"], "duplicate")
        self.assertEqual(count(s, "event_id_conflict"), 0)
        self.assertEqual([h["kind"] for h in s.outbox].count("review"), 0)

    def test_retry_with_reordered_keys_and_extra_whitespace_free_fields_is_duplicate(self):
        s = new(); at(s, "09:20", EV["E-51"])
        reordered = dict(reversed(list(EV["E-51"].items())))
        self.assertEqual(at(s, "09:21", reordered)["result"], "duplicate")

    def test_real_conflict_keeps_original_and_alerts_once_per_attempt(self):
        s = new(); at(s, "09:20", EV["E-51"])
        bad = {**EV["E-51"], "status": "delivered"}
        self.assertEqual(at(s, "09:21", bad)["result"], "conflict")
        self.assertEqual(s.orders[OID]["status"], "delayed")       # original wins
        self.assertTrue(s.orders[OID]["open"])
        self.assertEqual(s.queue[0]["status"], PENDING)             # nothing cancelled by the fake delivery


# ---------------------------------------------------------------- concurrent webhook requests
class ConcurrentWebhooks(unittest.TestCase):
    def setUp(self):
        self.holder = {"sup": new(at="09:20")}
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.holder))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def post(self, path, body):
        req = urllib.request.Request(self.url + path, json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_25_parallel_identical_webhooks_one_side_effect(self):
        with ThreadPoolExecutor(25) as ex:
            res = list(ex.map(lambda _: self.post("/webhooks/courier", EV["E-51"])[1]["result"], range(25)))
        s = self.holder["sup"]
        self.assertEqual(res.count("processed"), 1); self.assertEqual(res.count("duplicate"), 24)
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.handoff_count(OID), 0); self.assertEqual(len(s.cases), 1)

    def test_parallel_delay_and_delivery_end_consistent(self):
        with ThreadPoolExecutor(2) as ex:
            list(ex.map(lambda e: self.post("/webhooks/courier", e), [EV["E-51"], EV["E-52"]]))
        s = self.holder["sup"]; o = s.orders[OID]
        self.assertEqual(o["status"], "delivered"); self.assertFalse(o["open"]); self.assertIsNone(o["owner"])
        self.assertFalse(any(d["status"] == PENDING for d in s.queue))
        self.assertIsNone(o["next_check"])

    def test_parallel_duplicate_approvals_over_http_send_once(self):
        self.post("/webhooks/courier", EV["E-51"])
        with ThreadPoolExecutor(20) as ex:
            codes = list(ex.map(lambda _: self.post("/api/drafts/D-1/approve", {"actor": LEAD})[0], range(20)))
        self.assertEqual(codes.count(200), 1); self.assertEqual(codes.count(409), 19)
        self.assertEqual(len(self.holder["sup"].customer_outbox), 1)


# ---------------------------------------------------------------- approval racing with delivery
class ApprovalVsDelivery(unittest.TestCase):
    def test_race_never_sends_and_cancels_the_same_message(self):
        for _ in range(40):
            s = new(at="09:20"); s.ingest_courier_event(EV["E-51"])
            go = threading.Barrier(2)
            def approve(): go.wait(); s.approve("D-1", LEAD)
            def deliver(): go.wait(); s.ingest_courier_event(EV["E-52"])
            ts = [threading.Thread(target=approve), threading.Thread(target=deliver)]
            [t.start() for t in ts]; [t.join() for t in ts]
            d = s.queue[0]
            self.assertIn(d["status"], (SENT, CANCELLED))
            self.assertEqual(len(s.customer_outbox), 1 if d["status"] == SENT else 0)
            self.assertFalse(s.orders[OID]["open"])

    def test_approve_and_reject_race_one_wins(self):
        for _ in range(40):
            s = new(at="09:20"); s.ingest_courier_event(EV["E-51"])
            go = threading.Barrier(2); out = {}
            def a(): go.wait(); out["a"] = s.approve("D-1", LEAD)
            def r(): go.wait(); out["r"] = s.reject("D-1", LEAD)
            ts = [threading.Thread(target=a), threading.Thread(target=r)]
            [t.start() for t in ts]; [t.join() for t in ts]
            self.assertEqual(sorted(out.values()), [False, True])

    def test_failed_commit_during_approval_does_not_leave_a_phantom_send(self):
        s = new(at="09:20"); s.ingest_courier_event(EV["E-51"])
        with mock.patch.object(Supervisor, "_write_snapshot", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                s.approve("D-1", LEAD)
        self.assertEqual(s.customer_outbox, []); self.assertEqual(s.queue[0]["status"], PENDING)
        self.assertTrue(s.approve("D-1", LEAD)); self.assertEqual(len(s.customer_outbox), 1)


# ---------------------------------------------------------------- restart during pending follow-up
class RestartDuringFollowUp(unittest.TestCase):
    def test_restarts_around_deadline_fire_exactly_once(self):
        d = tempfile.mkdtemp(); s = new(d, at="09:20"); s.ingest_courier_event(EV["E-51"])
        s = new(d, resume=True); s.advance_to("10:00")                     # before deadline
        s = new(d, resume=True); s.advance_to("10:20")                     # deadline
        s = new(d, resume=True); s.advance_to("10:20"); s.advance_to("10:45")
        self.assertEqual(sum(h["kind"] == "nudge" for h in s.outbox), 1)
        s = new(d, resume=True); s.clock.set("10:50"); s.ingest_courier_event(EV["E-52"])
        s = new(d, resume=True); s.advance_to("13:00")
        self.assertEqual(sum(h["kind"] in ("nudge", "escalation") for h in s.outbox), 1)

    def test_crash_between_audit_write_and_state_commit_leaves_no_ghost_records(self):
        d = tempfile.mkdtemp(); s = new(d, at="09:20")
        real, calls = Supervisor._write_snapshot, []

        def first_ok_then_crash(self, snap):          # receipt commit succeeds, processing commit dies
            calls.append(1)
            if len(calls) == 1:
                return real(self, snap)
            raise OSError("power cut")
        with mock.patch.object(Supervisor, "_write_snapshot", first_ok_then_crash):
            with self.assertRaises(OSError):
                s.ingest_courier_event(EV["E-51"])
        s2 = new(d, resume=True)                                            # restart recovers the event
        self.assertEqual(len(s2.queue), 1)
        self.assertEqual(count(s2, "draft_queued"), 1)                      # no duplicate audit of the same action
        self.assertEqual(count(s2, "ownership_assigned"), 1)
        self.assertEqual([r["seq"] for r in s2.trace], list(range(1, len(s2.trace) + 1)))

    def test_clock_cannot_go_backwards(self):
        s = new(at="09:20"); s.ingest_courier_event(EV["E-51"]); s.advance_to("10:20")
        with self.assertRaises(ValueError):
            s.advance_to("09:30")
        with self.assertRaises(ValueError):
            s.clock.set("09:21")
        self.assertEqual(s.clock.hhmm(), "10:20")

    def test_ui_step_clicked_out_of_order_does_not_rewind_time(self):
        s = new(); scenario.run_step(s, scenario.STEPS[0]); scenario.run_step(s, scenario.STEPS[2])
        scenario.run_step(s, scenario.STEPS[1])                             # "09:21 replay" clicked after 10:20
        self.assertEqual(s.clock.hhmm(), "10:20")
        times = [r["t"] for r in s.trace]
        self.assertEqual(times, sorted(times))


# ---------------------------------------------------------------- stale events after delivery
class StaleAfterDelivery(unittest.TestCase):
    def test_timezone_aware_ordering(self):
        # 04:00Z is 09:30 IST: LATER than 09:10 IST, so it must be applied, not called stale.
        s = new(); at(s, "09:20", {**EV["E-51"], "occurred_at": "2026-12-07T09:10:00+05:30"})
        r = at(s, "09:35", {"event_id": "E-60", "tracking_id": "TR-77", "status": "delayed",
                            "revised_eta": "9 Dec", "occurred_at": "2026-12-07T04:00:00Z"})
        self.assertEqual(r["result"], "processed")

    def test_unpadded_timestamp_not_misordered(self):
        s = new(); at(s, "09:20", {**EV["E-51"], "occurred_at": "2026-12-07T9:10"})
        r = at(s, "10:05", {"event_id": "E-60", "tracking_id": "TR-77", "status": "delayed",
                            "revised_eta": "9 Dec", "occurred_at": "2026-12-07T10:00"})
        self.assertNotEqual(r["result"], "stale")

    def test_garbage_occurred_at_rejected(self):
        s = new()
        self.assertEqual(at(s, "09:20", {**EV["E-51"], "occurred_at": "yesterday"})["result"], "rejected")

    def test_every_late_status_after_delivery_is_inert(self):
        s = new(); at(s, "09:20", EV["E-51"]); at(s, "11:00", EV["E-52"])
        for i, st in enumerate(["delayed", "in_transit", "out_for_delivery"]):
            at(s, f"11:{10 + i}", {"event_id": f"L-{i}", "tracking_id": "TR-77", "status": st, "revised_eta": None})
        o = s.orders[OID]
        self.assertEqual((o["status"], o["open"], o["owner"], o["next_check"]), ("delivered", False, None, None))
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.customer_outbox, [])
        self.assertEqual(count(s, "conflicting_event"), 3)
        self.assertFalse(s.reassign(OID, "support_agent_1", LEAD))


# ---------------------------------------------------------------- repeated approvals and other human actions
class RepeatedHumanActions(unittest.TestCase):
    def test_twenty_threads_approving_send_once(self):
        s = new(at="09:20"); s.ingest_courier_event(EV["E-51"])
        with ThreadPoolExecutor(20) as ex:
            ok = list(ex.map(lambda _: s.approve("D-1", LEAD), range(20)))
        self.assertEqual(ok.count(True), 1); self.assertEqual(len(s.customer_outbox), 1)

    def test_edit_after_approval_is_refused_and_audited(self):
        s = new(at="09:20"); s.ingest_courier_event(EV["E-51"]); s.approve("D-1", LEAD)
        ok, _ = s.edit_draft("D-1", LEAD, "changed")
        self.assertFalse(ok); self.assertEqual(count(s, "edit_refused"), 1)
        self.assertEqual(s.customer_outbox[0]["message"], s.queue[0]["message"])

    def test_reassign_without_an_open_case_is_refused(self):
        s = new()
        self.assertFalse(s.reassign(OID, "support_agent_1", LEAD))
        self.assertEqual(s.handoff_count(OID), 0)

    def test_approving_unknown_draft_is_refused_and_audited(self):
        s = new()
        self.assertFalse(s.approve("D-99", LEAD)); self.assertEqual(count(s, "approval_refused"), 1)


if __name__ == "__main__":
    unittest.main()
