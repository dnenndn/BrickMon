# Telegram filter, "not running for 20 min", offline outbox — short design (approved 2026-11-29)

## Intent
The user wants Telegram to carry only what he acts on, to know when a machine has been idle for a long time
whatever the reason, and to be sure that reports and alerts created while the plant has no internet still reach
him when the connection is back.

## Decisions (user)
- Telegram keeps only: pillar alerts, breakdown messages (stopped / running again), shift reports, weekly AI
  analysis, plus the new "not running" messages. Other alarms leave Telegram only (screen, history, e-mail,
  webhook and WhatsApp unchanged).
- New message when a machine has not been running for 20 min (any reason), and when it runs again.
- Reports (and messages) created offline are delivered when back online.

## Design
1. **Telegram filter** — `[notify] telegram_alerts = ["pillar", "breakdown", "not_running"]`. Category of an alert:
   key `PILLAR*` → pillar; severity `breakdown` → breakdown; key `NOTRUN*` → not_running; else its severity.
   Reports always go to Telegram when `telegram` is in `report_channels`.
2. **Not running** — per machine: no operating group in RUN. When this has lasted `[breakdowns]
   not_running_after_min = 20` → one message (severity `info`, key `NOTRUN<start>`), body: since when, state of
   each group, the explanation of the latest stop. When a group runs again → "running again after N min"
   (key `NOTRUNEND<start>`). Skipped (both) when a breakdown message was already sent for a stop of this idle
   period. Machine offline (no PLC data) does not count as "not running" (that is a separate alarm).
3. **Outbox** — every Telegram / e-mail / webhook send goes through a persistent queue
   (`var/outbox_<machine>.db`, one row per message × channel × Telegram chat). A worker sends due rows oldest first;
   on failure the row is retried after 60 s and later rows of that channel wait (order kept). Survives restarts.
   Delivered more than 2 min after creation → text prefixed `⏳ created HH:MM, sent HH:MM` (date added if another
   day). Alerts older than 48 h are dropped (marked expired, logged); reports never expire. System page /
   `/api/notify/log` shows the number waiting.

4. **Weekly AI report catch-up** (added by the user) — writing the report needs the Claude API. If it fails
   (no internet), retry every 15 min, also on the following days, until it is written; the report covers the
   week up to the scheduled time; the week is marked done only after success. Sending then uses the outbox.

## Approaches considered
Late alerts dropped, only reports kept — rejected: a late pillar/breakdown alert with its time still tells what
happened. In-memory retry — rejected: lost on restart, which is exactly when the PC was off.

## Left to the builder
Retry period and expiry as config (`outbox_retry_s = 60`, `outbox_alert_max_h = 48`); WhatsApp keeps its own queue.
