"""HTTP layer (stdlib).  [PORT=8080] python3 -m supervisor.server [--resume]  ->  http://127.0.0.1:8080

POST /webhooks/courier          courier webhook ENTRY POINT (optional HMAC: set WEBHOOK_SECRET, send X-Signature)
GET  /api/state                 everything the dashboard shows (all derived from real state)
POST /api/step                  {"step": "delay|replay|silence|delivery"}  run one scenario step
POST /api/run-all               reset, then run the whole scenario
POST /api/reset                 fresh simulation (state, trace and files)
POST /api/drafts/<id>/approve   {"actor": "support_lead"}
POST /api/drafts/<id>/reject    {"actor": "...", "reason": "..."}
POST /api/drafts/<id>/edit      {"actor": "...", "message": "..."}
POST /api/orders/<id>/reassign  {"actor": "...", "owner": "..."}
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import scenario
from .clock import SimClock
from .core import ROOT, Supervisor

INDEX = ROOT / "ui" / "index.html"


def new_supervisor(resume: bool = False) -> Supervisor:
    return Supervisor(SimClock("2026-12-07", "09:00"), resume=resume)


def state(sup: Supervisor) -> dict:
    with sup.lock:
        orders = []
        for o in sup.orders.values():
            last = next((r for r in reversed(sup.trace) if r["kind"] == "agent_decision" and r["order_id"] == o["order_id"]), None)
            orders.append({
                **{k: v for k, v in o.items() if k not in ("last_fp",)},
                "next_check": sup.clock.hhmm(o["next_check"]) if o["next_check"] else None,
                "attention": sup.attention(o),
                "approval_state": next((d["status"] for d in reversed(sup.queue) if d["order_id"] == o["order_id"]), None),
                "explanation": {
                    "what_happened": last["facts"]["courier"] if last else None,
                    "known": last["decision"]["known"] if last else [],
                    "unknown": last["decision"]["unknown"] if last else [],
                    "recommended": last["decision"]["action"] if last else None,
                    "reason_code": last["decision"]["reason_code"] if last else None,
                    "why": last["decision"]["reason"] if last else None,
                    "policy": last["policy"] if last else None,
                    "trigger": last["facts"]["trigger"] if last else None,
                } if last else None,
            })
        return {"now": sup.clock.hhmm(), "orders": orders, "cases": list(sup.cases.values()), "queue": sup.queue,
                "outbox": sup.outbox, "customer_outbox": sup.customer_outbox, "trace": sup.trace,
                "stats": sup.stats(), "steps": scenario.STEPS,
                "actors": sup.cfg["team"], "approvers": sup.cfg["approvers"]}


def make_handler(holder: dict):
    class H(BaseHTTPRequestHandler):
        def _send(self, code, obj, ctype="application/json"):
            body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length", 0)))

        def do_GET(self):
            try:
                if self.path in ("/", "/index.html"):
                    return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
                if self.path == "/api/state":
                    return self._send(200, state(holder["sup"]))
                if self.path == "/queue":
                    return self._send(200, holder["sup"].queue)
                self._send(404, {"error": "not found"})
            except Exception as e:   # surface, never swallow
                traceback.print_exc(); self._send(500, {"error": repr(e)})

        def do_POST(self):
            try:
                self._post()
            except Exception as e:
                traceback.print_exc(); self._send(500, {"error": repr(e)})

        def _post(self):
            sup, raw = holder["sup"], self._body()
            if self.path == "/webhooks/courier":
                secret = os.environ.get("WEBHOOK_SECRET")
                if secret:
                    want = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
                    if not hmac.compare_digest(want, self.headers.get("X-Signature", "")):
                        return self._send(401, {"error": "bad signature"})
                try:
                    ev = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "bad json"})
                res = sup.ingest_courier_event(ev)                       # <- ENTRY POINT
                return self._send(400 if res["result"] == "rejected" else 200, res)
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            if self.path == "/api/reset":
                holder["sup"] = new_supervisor(); return self._send(200, {"ok": True})
            if self.path == "/api/run-all":
                holder["sup"] = new_supervisor()
                return self._send(200, {"results": scenario.run_all(holder["sup"])})
            if self.path == "/api/step":
                step = next((s for s in scenario.STEPS if s["id"] == body.get("step")), None)
                if not step:
                    return self._send(400, {"error": "unknown step"})
                return self._send(200, scenario.run_step(sup, step))
            p = self.path.strip("/").split("/")
            actor = body.get("actor", "")
            if len(p) == 4 and p[:2] == ["api", "drafts"]:
                if p[3] == "approve":
                    ok = sup.approve(p[2], actor); return self._send(200 if ok else 409, {"ok": ok})
                if p[3] == "reject":
                    ok = sup.reject(p[2], actor, body.get("reason") or "rejected by support lead")
                    return self._send(200 if ok else 409, {"ok": ok})
                if p[3] == "edit":
                    ok, errs = sup.edit_draft(p[2], actor, body.get("message", ""))
                    return self._send(200 if ok else 409, {"ok": ok, "errors": errs})
            if len(p) == 4 and p[:2] == ["api", "orders"] and p[3] == "reassign":
                ok = sup.reassign(p[2], body.get("owner", ""), actor); return self._send(200 if ok else 409, {"ok": ok})
            self._send(404, {"error": "not found"})

        def log_message(self, *a): pass
    return H


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "127.0.0.1")  # set HOST=0.0.0.0 when deploying (e.g. Render)
    holder = {"sup": new_supervisor(resume="--resume" in sys.argv)}
    try:
        httpd = ThreadingHTTPServer((host, port), make_handler(holder))
    except OSError as e:
        sys.exit(f"Cannot listen on port {port} ({e.strerror}). Try another port, e.g.  PORT=8081 python3 -m supervisor.server")
    print(f"Order Supervisor dashboard + webhook: http://{host}:{port}   (Ctrl+C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
