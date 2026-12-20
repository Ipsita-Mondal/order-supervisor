# Order Supervisor

A first-release pilot, built for the Sagepilot "Order Supervisor" take-home. When a courier reports a late
parcel, Order Supervisor connects the courier update to the order, gives the case **exactly one owner**,
drafts an honest WhatsApp update that **waits for the support lead's approval**, chases the owner if nothing
happens, and closes everything when the parcel arrives. Every step is recorded in an audit trail.

## Fastest way to run the demo

Requirements: **Python 3.9 or newer**. Nothing to install, no API keys, no internet.

```bash
cd order-supervisor
python3 replay.py                        # the brief's four-step scenario, printed step by step (≈1 second)
python3 -m unittest discover -s tests    # 90 automated tests (≈10 seconds)
python3 -m supervisor.server             # dashboard at http://127.0.0.1:8080  (Ctrl+C to stop)
```
If port 8080 is busy: `PORT=8081 python3 -m supervisor.server`.

The merchant-facing summary is in [`RECAP.md`](RECAP.md).

## Screenshots

All screenshots are of the real application running the brief's scenario (captured from
`python3 -m supervisor.server` and `python3 replay.py`; nothing is mocked up).

**09:20, delay received.** One case, one owner (`support_lead`), revised ETA shown as *Unknown*, 0 handoffs.
The right panel explains the decision (known vs unknown facts, AI recommendation, policy verdict) and holds the
customer message waiting for approval.

![Dashboard at 09:20 after the delay event](docs/screenshots/02-delay-0920.png)

**10:20, no new courier update.** The 09:21 replay was ignored (1 duplicate prevented). The follow-up timer
reminded the same owner; no new message, no reassignment.

![Dashboard at 10:20 after the follow-up reminder](docs/screenshots/03-reminder-1020.png)

**11:00, delivered.** The case is closed, the owner released, the 11:20 reminder cancelled and the unsent draft
withdrawn (shown struck through with the reason). 0 messages sent, 0 handoffs.

![Dashboard at 11:00 after delivery](docs/screenshots/04-delivered-1100.png)

**One-command replay** (`python3 replay.py`): the same four steps in the terminal, ending with the summary.

![Terminal output of python3 replay.py](docs/screenshots/05-replay-terminal.png)

<details><summary>Starting state (before any courier event)</summary>

![Dashboard before any event](docs/screenshots/01-start.png)
</details>

---

## 1. The business problem

When a parcel is late, shoppers message the brand on WhatsApp. Today two teammates sometimes both reply, or
each assumes the other is handling it and nobody does, so the shopper has to chase. The courier makes this
worse: it sometimes sends the **same update twice** and sometimes **leaves out the new delivery date**. The
merchant requires that **a person approves every message** sent to a shopper.

**Objective of this pilot:** for every late parcel, make sure exactly one named person owns the follow-up,
an accurate message is ready for approval before the shopper has to ask, nobody is chased twice for the same
courier update, and the case closes itself when the parcel is delivered.

## 2. What Order Supervisor does

| Capability | In one line |
|---|---|
| Connects the records | Courier events (identified by tracking ID) are matched to the order. |
| One owner per case | A delay opens a case and assigns one owner; reminders go to that same person. |
| Honest drafts | If the courier gives no date, the message says so; it never invents one. |
| Human approval | Messages wait in an approval queue; only the support lead can approve, edit or reject. |
| Duplicate protection | The same courier event (or the same update under a new ID) has no second effect. |
| Follow-up | If the draft sits unapproved past the deadline, the owner is reminded (then a backup, once). |
| Automatic close | A "delivered" event closes the case and cancels the pending reminder and unsent draft. |
| Explainable decisions | Each decision records known facts, unknown facts, the AI recommendation and the policy verdict. |

### Simulated vs genuinely implemented

| Genuinely implemented and tested | Simulated or stubbed for the take-home |
|---|---|
| Webhook endpoint (`POST /webhooks/courier`) with validation and optional HMAC signature | The courier itself: events come from `fixtures/courier_events.json`, the replay, or `curl` |
| Order ↔ courier matching, case lifecycle, ownership and handoff counting | The order feed: one order in `fixtures/orders.json` |
| Duplicate, out-of-order and conflicting-event handling | Time: a simulated clock, so the scenario is repeatable |
| Approval queue, message states, approval re-checks, authorisation by role | WhatsApp: an approved message is recorded as `SENT_SIMULATED`; nothing leaves the machine |
| Deterministic policy engine (blocks invented dates, unsafe actions) | The AI step: an offline rule-based stand-in (`agent.recommend`) with the same input/output contract a language model would have. No model is called. |
| Follow-up timers, crash-safe processing, persistence across restarts | Login: roles come from `config.json`; the dashboard's "acting as" selector is for the demo |
| Append-only audit trail, dashboard, 90 automated tests | Storage: a local JSON snapshot (`runtime/state.json`), not a database |

## 3. Architecture

```mermaid
flowchart TB
    C[Courier webhook<br/>POST /webhooks/courier] --> V[Validate payload]
    V --> I[Inbox<br/>durable receipt + dedupe]
    I --> R[State rules<br/>match order, ordering,<br/>terminal 'delivered', case open/close]
    R --> A[AI recommendation<br/>agent.recommend<br/>offline stub]
    A --> P[Policy engine<br/>allow / block,<br/>choose owner]
    P --> X[Actions]
    T[Simulated clock<br/>follow-up timers] --> R
    X --> Q[Approval queue<br/>PENDING_APPROVAL]
    Q -- support lead approves --> W[Customer outbox<br/>SENT_SIMULATED]
    X --> S[Staff notifications<br/>assign / reminder / handoff / alerts]
    X --> L[(Audit trail<br/>runtime/trace.jsonl)]
    X --> D[(State snapshot<br/>runtime/state.json)]
    D --> UI[Dashboard<br/>http://127.0.0.1:8080]
    L --> UI
```

| File | Responsibility |
|---|---|
| `supervisor/core.py` | State, inbox, transactions, cases, ownership, approval, follow-ups, audit trail |
| `supervisor/agent.py` | AI recommendation step (offline stub) and prompt rendering |
| `supervisor/policy.py` | Deterministic rules: payload validation, transitions, message safety, allow/block |
| `prompts/decision.md` | The prompt and JSON decision contract |
| `supervisor/scenario.py` | The brief's four steps, shared by the replay, the dashboard and the tests |
| `supervisor/server.py`, `ui/index.html` | Webhook endpoint, dashboard API and single-page dashboard |
| `supervisor/clock.py` | Simulated clock (only moves forward) |
| `config.json` | Team, approvers, follow-up interval, the update time promised to shoppers |
| `replay.py` | One-command scenario replay |

## 4. End-to-end workflow

1. **Event arrives** at `POST /webhooks/courier` (or from the replay). It is validated and saved to the inbox
   before anything else happens.
2. **Duplicate check.** Same event ID already processed → ignored. Same ID with different content → flagged
   as a conflict. Same status and ETA under a new ID → ignored.
3. **Match and update.** The tracking ID finds the order; the order status changes; a delay opens a case.
4. **Recommend.** The AI step receives structured facts and returns a JSON recommendation with known and
   unknown facts and a reason code.
5. **Enforce.** The policy engine allows or blocks the recommendation and decides the owner.
6. **Act.** Assign the owner, queue the customer draft, notify staff, schedule the follow-up.
7. **Follow up.** When the simulated clock passes the deadline with the draft still unapproved, the owner is
   reminded once; if missed again, the backup contact is notified once.
8. **Close.** A "delivered" event closes the case, releases the owner, and cancels the reminder and any unsent
   draft.
9. **Commit.** Audit records are appended and the state snapshot is saved atomically.

## 5. Tech stack

Python standard library only: `http.server` for the webhook and dashboard API, `json` files for state and
audit, `threading` for locking, `unittest` for tests. The dashboard is one HTML file with plain JavaScript and
CSS (no build step, no external assets). Tested on Python 3.9.6, 3.11 and 3.14 on macOS.

## 6. Setup

```bash
unzip order-supervisor.zip
cd order-supervisor
python3 --version          # 3.9 or newer
```
There is nothing to install. The app writes its state to `order-supervisor/runtime/` (created automatically,
safe to delete).

## 7. Replay the scenario

```bash
python3 replay.py
```
It runs the brief's four steps from a clean state, prints what happened at each step, and ends with a summary.
Output is identical on every run.

### Expected output (abridged; real output also shows the full message and every audit record)

```
09:20 / DELAY: process courier event E-51   -> result: processed
  order matched; status shipped -> delayed (revised_eta=None)
  CASE-1 open
  AI recommends queue_customer_draft [DELAY_ETA_UNKNOWN]; UNKNOWN: revised delivery date (courier sent null)
  initial owner: support_lead (first assignment, not a handoff)
  message D-1: DRAFT -> PENDING_APPROVAL
  staff_alert to support_lead [chase_courier]; follow-up due 10:20
09:21 / REPLAY: the same webhook arrives again   -> result: duplicate
  duplicate_ignored: event_id already processed; no side effects
10:20 / SILENCE: clock advances, no webhook   -> result: clock_advanced
  follow_up_due -> AI recommends nudge_owner [APPROVAL_OVERDUE]
  staff_alert to support_lead [nudge]; follow-up due 11:20
11:00 / DELIVERY: courier event E-52 (delivered)   -> result: processed
  message D-1: PENDING_APPROVAL -> CANCELLED; CASE-1 closed; owner released
  order_closed: cancelled reminder due 11:20, unsent draft D-1

FINAL SUMMARY
  Total orders               1
  Unique events processed    2
  Duplicate events ignored   1
  Support cases              1
  Customer drafts created    1
  Open cases                 0
  Ownership handoffs         0
  Pending approvals          0
  Pending reminders          0
  Customer messages sent     0
  Final order status         delivered (case closed)
  Draft states               D-1=CANCELLED
```

**How to read it:** the delay creates one case, one owner and one draft. The 09:21 replay changes nothing.
At 10:20 the same owner is reminded; nobody else is pulled in. At 11:00 delivery closes the case and cancels
the reminder and the unsent draft. **No message was sent**, because nobody approved one in this scenario.
**Handoffs are 0**: the first assignment is not a handoff (see section 9).

`python3 replay.py --json` also prints the full audit trail as JSON. The trail is saved to
`runtime/trace.jsonl` either way.

## 8. Dashboard

```bash
python3 -m supervisor.server               # http://127.0.0.1:8080
PORT=8081 python3 -m supervisor.server     # if 8080 is taken
python3 -m supervisor.server --resume      # continue from the saved state instead of starting fresh
```
Open the URL, then either click **Run full scenario** (green card, left) or click the four step chips in order
(09:20 → 09:21 → 10:20 → 11:00) to watch each step. **Reset simulation** starts over. The page shows:

- **Counts row:** open cases, awaiting approval, overdue follow-ups, duplicates prevented, handoffs, messages
  sent, closed orders. All come from the live state.
- **Orders table:** the order, tracking ID, payment, revised ETA (or "Unknown"), owner, handoffs, status.
- **Right panel:** the owner of the next update, why the AI recommended what it did, what policy allowed,
  known and unknown facts, and the customer message with **Approve / Edit / Reject**.
- **Tabs:** the audit timeline (click any row for full details, including the prompt), staff notifications,
  simulated customer messages, and approval history.

You can also send a webhook by hand while the server runs:
```bash
curl -X POST localhost:8080/webhooks/courier -d '{"event_id":"E-51","tracking_id":"TR-77","status":"delayed","revised_eta":null}'
```

## 9. How human approval and ownership work

- **Message states:** `DRAFT → PENDING_APPROVAL → APPROVED → SENT_SIMULATED`, or `→ REJECTED` / `→ CANCELLED`.
- **Who can act:** only roles listed under `approvers` in `config.json` (`support_lead`) can approve, edit,
  reject or hand off. Others are refused, and the refusal is recorded.
- **Approval re-checks the current state:** the order must still be open, the ETA unchanged since the draft
  was written, and the text must pass the policy check. Otherwise the draft is cancelled with the reason.
- **No double sends:** a second approval, or approving a rejected or cancelled message, is refused.
- **Edits** are re-checked by the same policy (for example, an edited message cannot promise "tomorrow").
- **Handoffs:** a handoff is responsibility moving **from one existing owner to another** (the lead handing the
  case to a teammate), counted +1 each time. The first assignment, reminders, escalation notices and closing
  the case are **not** handoffs. The audit trail records `ownership_assigned` (first owner) and
  `ownership_transferred` (a handoff) separately.
- **Two different times:** the *follow-up timer* (60 minutes, `reminder_after_minutes`) is an internal
  deadline that reminds the owner at 10:20. The *1:00 PM* in the message (`customer_update_promise`) is what
  the shopper is told; it schedules nothing and does not affect the 10:20 reminder.

## 10. Reliability mechanisms

| Concern | How it is handled |
|---|---|
| Idempotency | Every event is stored by `event_id` before processing. A processed ID is ignored. The same ID with different content is flagged as a conflict and never overwrites the original. The same status and ETA under a new ID is ignored. Events are compared on their facts, so a retry that omits a `null` field is still a duplicate. |
| Event ordering | Optional `occurred_at` (ISO 8601, converted to UTC; times without an offset are read as IST). Older events are ignored as stale. "Delivered" is final: later "delayed" or "in transit" events cannot reopen the order and are flagged for human review. |
| Persistence | State is saved atomically to `runtime/state.json` after each action. With `--resume`, cases, owners, drafts, reminders and processed event IDs survive a restart. |
| Crash safety | Each event, approval and hand-off is a transaction: if saving fails, in-memory state rolls back. An event received but not finished is completed exactly once on restart. Audit lines from a failed save are discarded on load, with a note. |
| Concurrency | One lock serialises events, timers and human actions. Tested with 25 identical webhooks in parallel (one effect) and approval racing delivery (never both sent and cancelled). |
| Follow-ups | Each deadline fires once, including across restarts. The clock only moves forward. |
| Audit trail | Append-only `runtime/trace.jsonl`. Each record has time, event ID, order ID, action, previous and new state, actor and reason; AI decisions also store the input facts, the full prompt, the recommendation and the policy verdict. |

## 11. AI decision contract

Input: structured facts (trigger, order or null, courier event, latest draft, reminders sent, conflict).
Output, as defined in `prompts/decision.md`:
```json
{"action": "queue_customer_draft", "reason_code": "DELAY_ETA_UNKNOWN", "reason": "...",
 "known": ["..."], "unknown": ["revised delivery date (courier sent null)"],
 "internal_actions": ["chase_courier_for_eta"], "draft": "...", "next_check_minutes": 60, "sends_message": false}
```

| Situation | Recommendation |
|---|---|
| Delayed, no ETA | Queue a cautious holding message and ask the owner to chase the courier |
| Delayed, ETA given | Queue a message stating only that ETA |
| ETA changes while a draft is pending | Replace the draft (old one cancelled) |
| Delivered | Close the case |
| Unknown tracking ID | Investigate; no customer message |
| Conflicting courier data | Human review |
| Follow-up due, draft still pending | Remind the owner, then escalate once |

The AI step only recommends; the policy engine decides. There is no confidence score, because every input is
either a value from a feed or explicitly missing, so a number would be invented.

## 12. Tests

```bash
python3 -m unittest discover -s tests        # all 90
python3 -m unittest tests.test_final -v      # just the submission checks
```

| File | Tests | Covers |
|---|---|---|
| `tests/test_final.py` | 11 | Handoff meaning, the 10:20 reminder, the exact four-step end state, approval over HTTP before and after delivery, after cancellation, repeated, unauthorised |
| `tests/test_business.py` | 39 | Behaviour written from the brief: each timestamp, duplicates, invalid and unknown events, ETA rules, approval, ownership, follow-ups, AI variations, audit fields, replay determinism |
| `tests/test_adversarial.py` | 21 | Attempts to break it: conflicting payloads, parallel webhooks and approvals, approval racing delivery, crashes mid-save, timezone ordering, clock rewinds, late events after delivery |
| `tests/test_supervisor.py` | 19 | The original baseline tests |

The adversarial tests found 10 real bugs during development, all fixed. To check the tests can fail, key
rules were deliberately broken in a copy of the code; each break failed at least one test.

## 13. Limitations and what production would need

This is a pilot demo, not a production system.

- **Integrations:** no real WhatsApp, courier or order-system connection. Production needs the WhatsApp
  Business API (with template messages), the courier's webhook and the store's order API.
- **AI:** the recommendation step is a rule-based stand-in. A real model would need an evaluation set built
  from past cases before going live, with the policy engine kept as the safety net.
- **Storage and scale:** one JSON file behind one process lock, for one order. Production needs a database
  (unique constraint on event ID, per-order locking) and a job scheduler for follow-ups.
- **Identity:** no login. Roles come from `config.json`; the "acting as" selector is for the demo.
- **Messages:** no customer name, language or quiet hours; one generic template.
- **The 1:00 PM promise** is fixed text; nothing checks that the promised update actually happens.
- **Event times:** without `occurred_at`, arrival order is trusted (the brief's events have none).

## Deploy (Render)

The app is pure Python standard library, so deployment is one click on [Render](https://render.com):

1. Push this repo to GitHub (already done) and open Render, then **New, Blueprint**, and pick this repository.
2. Render reads `render.yaml`, starts `python3 -m supervisor.server`, and generates a `WEBHOOK_SECRET` for you.
3. Open the service URL to see the dashboard. Courier webhooks go to `POST /webhooks/courier` and must be signed with the secret in an `X-Signature` header (HMAC-SHA256 of the raw body).

The server listens on `$PORT` (set by Render) and on `$HOST` (`0.0.0.0` in `render.yaml`; defaults to `127.0.0.1` locally). On the free plan the service sleeps when idle and its queue and outbox files reset on restart, which is fine for a demo.
