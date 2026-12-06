# Late-parcel follow-up: pilot recap

**To:** Support Lead  **Re:** Proposed first pilot, and how it handled order SP-1042

## In brief
- **The problem:** when a parcel is late, shoppers chase you on WhatsApp, and your team either double-replies
  or nobody replies.
- **The pilot:** for every late parcel, one named owner and an honest update ready for your approval before
  the shopper has to ask.
- **The test case:** order SP-1042 was delayed, the courier repeated itself, then the parcel arrived. The
  pilot kept one case and one owner, ignored the repeat, reminded the owner, and closed everything on
  delivery. No message went out, because none was approved before the parcel arrived.
- **It is a working demo on sample data**, not yet connected to your WhatsApp, courier or store.

## The problem
When a parcel is late, shoppers message you on WhatsApp. Sometimes two teammates reply; sometimes nobody does,
because each assumes the other has it. The courier makes it harder: it sometimes sends the same update twice,
and sometimes doesn't say when the parcel will now arrive. The shopper ends up chasing you.

## What I'd pilot first, and why
**Late parcels where the courier gives no new delivery date.** These are the cases where shoppers are most
likely to chase, and where a rushed reply is most likely to promise a date nobody can keep. The pilot only
prepares a holding message for you to approve; it never issues refunds or reships.

## What happened to order SP-1042

| Time | Courier | What the pilot did |
|---|---|---|
| 09:20 | Parcel TR-77 **delayed**, no new date | Matched it to order SP-1042 (payment confirmed). Opened one case. Made **you** the owner. Put the message below in your approval queue. Sent you a note to ask the courier for a new date. Set a follow-up for 10:20. |
| 09:21 | Sent the **same update again** | Recognised the repeat and did nothing: no second case, owner, message or reminder. |
| 10:20 | Nothing new | The message was still waiting, so it **reminded you**. It did not involve a second teammate or write a new message. |
| 11:00 | Parcel **delivered** | Closed the case, cancelled the follow-up that was due at 11:20, and **withdrew the unsent message**, so the shopper won't be told "delayed" after the parcel has arrived. |

**Result:** one case, one owner throughout, 0 handoffs, the repeat ignored, 0 messages sent.

## The message submitted for your approval
> Hi, a quick update on your order SP-1042: the courier has let us know your parcel is delayed and hasn't shared a new delivery date yet. Our support team is following up, and we'll message you again by 1:00 PM today with an update, even if there's no new date by then. You don't need to do anything. Sorry for the wait, and thank you for your patience. - The Team

This is the exact text the pilot generates. It says only what the courier told us and invents no date. Two
things to know before approving it:
- **"Our support team is following up"** depends on the owner contacting the courier. The pilot sends the owner
  a note to do this; it does not contact the courier itself.
- **"By 1:00 PM today"** is a fixed time set for this pilot. The pilot does not check that the promised update
  happens, so it should only be approved if someone can keep it.

## Who owns the next update
**You, from the moment the delay arrives**, and nobody else unless you pass it on.
- Being given the case is **not** a handoff. In this example there were **0 handoffs**.
- If you pass the case to a teammate, that is **one handoff**, and from then on reminders go to them. Only you
  (the support lead) can pass a case on.
- If the message is still waiting at the first follow-up (60 minutes after the delay), the owner is reminded.
  If it is still waiting an hour after that, your backup contact is told once. The case stays with the owner,
  and no further reminders are sent.

## Why every message needs your approval
You asked for it, and it lets us see whether the drafts are reliably right before anything goes out
automatically. In the pilot:
- Only the support lead can approve, edit or reject a message.
- When you approve, the pilot re-checks against the latest courier update it has received. If the parcel has
  since been delivered, or the courier has sent a new date, the old message is withdrawn instead of sent.
  (When a new date arrives, a corrected message is prepared for you.)
- Messages that state a delivery date the courier never gave are blocked, including after edits.
- Approving the same message twice does not send it twice.

## How repeated and late courier updates are handled
- The same update sent twice, even under a new reference number, is ignored.
- If the courier reuses a reference number with different details, the pilot keeps the original and flags it
  to you.
- Once a parcel is delivered, a later "delayed" update cannot reopen the case; it is flagged for you to check.
- If the courier includes the time each update happened, older updates that arrive late are ignored. The
  courier updates in this test don't include that time, so they are handled in the order they arrive.

## What I'd ask you
1. Who is on shift to own delays, and how quickly can a message realistically be approved?
2. After a delay, how long do shoppers usually wait before messaging you?
3. Should a delay with no new date go to the shopper straight away, or only after a few hours?
4. Which couriers most often leave out the date or repeat updates?

## Assumption I used to proceed
A "delayed" update with no new date means **the date is unknown**, not that the parcel is fine. We say so
honestly and tell the shopper when they'll hear from us next, rather than guess.

## How we'd measure success
**Main measure: the share of delayed orders where the shopper contacts support before receiving an update
from us.**

| Measure | What it tells us |
|---|---|
| Shopper contacts us first (% of delayed orders) | Whether we're getting ahead of the shopper (main measure) |
| Duplicate replies per delayed order | Whether two people are still answering the same shopper |
| Delayed cases with an assigned owner (%) | Whether every case has someone responsible |
| Median time from delay to approved update | How quickly shoppers hear from us |
| Promised follow-ups completed on time (%) | Whether we keep promises like "by 1:00 PM" |

**Setting the baseline:** take the last 2–4 weeks of late parcels from the courier reports and find each
shopper's WhatsApp conversation. For each one, note whether the shopper wrote first, how many teammates
replied, whether one person clearly owned it, how long until the first update, and whether any promised
follow-up happened on time. A shared spreadsheet is enough. **We don't have these numbers yet;** targets should
be agreed together once the baseline is in.

During the pilot, the pilot's own record shows when each case was opened, who owned it and when a message was
approved. The other measures still come from your WhatsApp conversations, because the pilot is not connected
to WhatsApp.

## What would make me pause the pilot
- Any message reaching a shopper without your approval.
- A message sent about the wrong order, or one stating a date the courier never gave.
- A shopper getting a "delayed" message after their parcel was delivered.
- Promised update times regularly passing with nothing sent.
- More than roughly 20% of drafts rejected or heavily edited in a week (a starting point we'd agree together).

## Deferred
Sending without approval, and anything involving money (refunds, reships). Both wait until the approval
history shows the drafts are reliably right.

## What isn't finished
- **Not connected to your real WhatsApp, courier or store.** It runs on sample data and only records what it
  *would* send.
- **The "AI" step is a set of written rules**, not a live AI model. It follows the same format a model would,
  so every run is predictable and checkable. A real model would first be tested on your past cases.
- **Data is saved in a local file** on one computer, not in production-grade storage.
- **There's no login.** Who may approve is set in a settings file.
- **No personalisation yet:** no shopper name, language or quiet hours.
- **The 1:00 PM promise isn't enforced.** The pilot reminds the owner while a message waits for approval, but
  does not check that the promised update is actually sent.
- **It doesn't contact the courier.** It tells the owner to.
