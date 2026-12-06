from __future__ import annotations

import json, tempfile, threading, unittest, urllib.request
from http.server import ThreadingHTTPServer as HTTPServer
from pathlib import Path

from supervisor import agent
from supervisor.clock import SimClock
from supervisor.core import Supervisor, ROOT
from supervisor.server import make_handler

EV = json.loads((ROOT / "fixtures" / "courier_events.json").read_text())


def sup():
    return Supervisor(SimClock("2026-12-07", "09:20"), runtime_dir=Path(tempfile.mkdtemp()))


class T(unittest.TestCase):
    def test_replay_is_idempotent(self):
        s = sup(); s.ingest_courier_event(EV["E-51"]); s.clock.set("09:21")
        self.assertEqual(s.ingest_courier_event(EV["E-51"])["result"], "duplicate")
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.handoff_count("SP-1042"), 0)

    def test_same_update_new_event_id_is_duplicate(self):
        s = sup(); s.ingest_courier_event(EV["E-51"])
        self.assertEqual(s.ingest_courier_event({**EV["E-51"], "event_id": "E-51b"})["result"], "duplicate")
        self.assertEqual(len(s.queue), 1)

    def test_null_eta_never_invents_date(self):
        s = sup(); s.ingest_courier_event(EV["E-51"])
        self.assertIn("hasn't shared a new delivery date", s.queue[0]["message"])

    def test_changed_input_changes_result(self):
        s = sup(); s.ingest_courier_event({**EV["E-51"], "revised_eta": "9 Dec"})
        self.assertIn("9 Dec", s.queue[0]["message"])
        self.assertNotIn("1:00 PM", s.queue[0]["message"])

    def test_prompt_contains_facts(self):
        s = sup(); s.ingest_courier_event(EV["E-51"])
        p = next(r for r in s.trace if r["kind"] == "agent_decision")["prompt"]
        self.assertIn('"revised_eta": null', p); self.assertIn("ONE owner", p)

    def test_silence_nudges_owner_without_new_draft(self):
        s = sup(); s.ingest_courier_event(EV["E-51"]); s.advance_to("10:20")
        self.assertEqual(len(s.queue), 1)
        self.assertEqual([h["kind"] for h in s.outbox if h["kind"] in ("assign", "nudge")], ["assign", "nudge"])
        self.assertEqual(s.handoff_count("SP-1042"), 0)

    def test_delivery_closes_and_withdraws(self):
        s = sup(); s.ingest_courier_event(EV["E-51"]); s.advance_to("10:20"); s.clock.set("11:00")
        s.ingest_courier_event(EV["E-52"]); o = s.orders["SP-1042"]
        self.assertFalse(o["open"]); self.assertIsNone(o["next_check"])
        self.assertEqual(s.queue[0]["status"], "CANCELLED")
        s.advance_to("12:30")   # no reminder fires after close
        self.assertEqual(sum(h["kind"] == "nudge" for h in s.outbox), 1)

    def test_approved_draft_is_not_withdrawn_on_delivery(self):
        s = sup(); s.ingest_courier_event(EV["E-51"]); s.approve("D-1", "support_lead")
        s.ingest_courier_event(EV["E-52"]); self.assertEqual(s.queue[0]["status"], "SENT_SIMULATED")

    def test_unknown_tracking_goes_to_human(self):
        s = sup(); r = s.ingest_courier_event({"event_id": "E-9", "tracking_id": "TR-??", "status": "delayed"})
        self.assertEqual(r["result"], "unmatched"); self.assertEqual(s.outbox[0]["kind"], "investigate")

    def test_late_delay_after_delivery_ignored(self):
        s = sup(); s.ingest_courier_event(EV["E-52"])
        self.assertEqual(s.ingest_courier_event({**EV["E-51"], "event_id": "E-60"})["result"], "ignored")
        self.assertEqual(len(s.queue), 0)

    def test_guardrail_blocks_invented_date(self):
        f = {"courier": {"revised_eta": None}, "draft": None}
        self.assertTrue(agent.validate({"action": "queue_customer_draft", "owner": "x",
                                        "draft": "It will arrive tomorrow"}, f))

    def test_http_webhook_entry(self):
        s = sup(); srv = HTTPServer(("127.0.0.1", 0), make_handler({"sup": s}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/webhooks/courier",
                                     json.dumps(EV["E-51"]).encode(), {"Content-Type": "application/json"})
        self.assertEqual(json.load(urllib.request.urlopen(req))["result"], "processed")
        srv.shutdown(); srv.server_close(); self.assertEqual(len(s.queue), 1)

    def test_new_eta_supersedes_pending_draft(self):
        s = sup(); s.ingest_courier_event(EV["E-51"])
        s.ingest_courier_event({**EV["E-51"], "event_id": "E-53", "revised_eta": "9 Dec"})
        self.assertEqual([d["status"] for d in s.queue], ["CANCELLED", "PENDING_APPROVAL"])
        self.assertIn("9 Dec", s.queue[1]["message"]); self.assertEqual(s.handoff_count("SP-1042"), 0)

    def test_out_of_order_event_is_stale(self):
        s = sup(); s.ingest_courier_event({**EV["E-51"], "occurred_at": "2026-12-07T09:10"})
        r = s.ingest_courier_event({**EV["E-51"], "event_id": "E-0", "revised_eta": "8 Dec", "occurred_at": "2026-12-07T08:00"})
        self.assertEqual(r["result"], "stale"); self.assertEqual(len(s.queue), 1)

    def test_cannot_approve_withdrawn_draft(self):
        s = sup(); s.ingest_courier_event(EV["E-51"]); s.ingest_courier_event(EV["E-52"])
        self.assertFalse(s.approve("D-1", "support_lead")); self.assertEqual(s.queue[0]["status"], "CANCELLED")

    def test_reject_draft(self):
        s = sup(); s.ingest_courier_event(EV["E-51"])
        self.assertTrue(s.reject("D-1", "support_lead")); self.assertEqual(s.queue[0]["status"], "REJECTED")

    def test_restart_keeps_dedup_and_owner(self):
        d = Path(tempfile.mkdtemp()); s = Supervisor(SimClock("2026-12-07", "09:20"), runtime_dir=d)
        s.ingest_courier_event(EV["E-51"])
        s2 = Supervisor(SimClock("2026-12-07", "09:00"), runtime_dir=d, resume=True)
        self.assertEqual(s2.ingest_courier_event(EV["E-51"])["result"], "duplicate")
        self.assertEqual(s2.orders["SP-1042"]["owner"], "support_lead"); self.assertEqual(len(s2.queue), 1)
        self.assertIsNotNone(s2.orders["SP-1042"]["next_check"])

    def test_concurrent_duplicate_webhooks_create_one_draft(self):
        s = sup(); ts = [threading.Thread(target=s.ingest_courier_event, args=(EV["E-51"],)) for _ in range(20)]
        [x.start() for x in ts]; [x.join() for x in ts]
        self.assertEqual(len(s.queue), 1); self.assertEqual(s.handoff_count("SP-1042"), 0)

    def test_signature_required_when_secret_set(self):
        import hashlib, hmac, os, urllib.error
        os.environ["WEBHOOK_SECRET"] = "k"
        try:
            s = sup(); srv = HTTPServer(("127.0.0.1", 0), make_handler({"sup": s}))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            body = json.dumps(EV["E-51"]).encode(); u = f"http://127.0.0.1:{srv.server_port}/webhooks/courier"
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(u, body))
            self.assertEqual(e.exception.code, 401)
            e.exception.close()
            sig = hmac.new(b"k", body, hashlib.sha256).hexdigest()
            r = urllib.request.urlopen(urllib.request.Request(u, body, {"X-Signature": sig}))
            self.assertEqual(json.load(r)["result"], "processed"); srv.shutdown(); srv.server_close()
        finally:
            del os.environ["WEBHOOK_SECRET"]


if __name__ == "__main__":
    unittest.main()
