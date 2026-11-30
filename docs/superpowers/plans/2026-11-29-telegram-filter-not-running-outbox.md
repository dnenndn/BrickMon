# Telegram filter, not running, outbox Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Telegram carries only pillar / breakdown / not-running alerts and reports; a machine idle 20 min is announced; every outgoing message survives an internet or PC outage.

**Architecture:** `core/outbox.py` (SQLite queue, pure send loop with injectable senders) used by `Notifier`; Notifier decides channels per message (Telegram filter); Engine tracks the machine's idle period and sends the not-running pair.

**Tech Stack:** Python stdlib, SQLite.

**Spec:** `docs/superpowers/specs/2026-11-29-telegram-filter-not-running-outbox-design.md`

## Global Constraints
- `[notify] telegram_alerts = ["pillar", "breakdown", "not_running"]` default; e-mail/webhook/WhatsApp routing unchanged.
- `[breakdowns] not_running_after_min = 20`.
- Outbox: one row per message × channel × Telegram chat; retry `outbox_retry_s = 60`; alerts expire after `outbox_alert_max_h = 48`; reports never; late (> 120 s) text prefixed `⏳ created HH:MM, sent HH:MM`.
- No new dependencies.

## Review Focus
1. Telegram down, e-mail up → e-mail sent now, Telegram later; no duplicate e-mail (Task 1).
2. Two Telegram chats, one fails → only the failed chat is retried (Task 1).
3. Restart with unsent rows → sent after restart (Task 1).
4. Machine PLC offline (no data) → no "not running" message (Task 3).
5. Idle period with an announced breakdown → no not-running pair (Task 3).

---

### Task 1: Outbox
**Files:** Create `app/core/outbox.py`; Test `tests/test_outbox.py`.
**Produces:** `Outbox(path)`; `.add(kind: 'alert'|'report', channel: str, target: str, payload: dict, ts: float|None=None) -> int`;
`.run_once(senders: dict[str, callable(target, payload, late_prefix: str)], now: float, retry_s=60, alert_max_h=48) -> dict(sent, failed, expired)`;
`.pending() -> int`.
- [ ] Tests: `test_sent_once`, `test_failure_retried_after_retry_s`, `test_order_kept_per_channel` (row 2 not tried while row 1 of same channel failing), `test_other_channel_not_blocked` (RF1), `test_per_chat_rows` (RF2), `test_survives_reopen` (RF3), `test_alert_expires_report_not`, `test_late_prefix` (`'⏳ created'` passed when now − ts > 120).
- [ ] Run, FAIL; implement; run, PASS.

### Task 2: Notifier on the outbox + Telegram filter
**Files:** Modify `app/core/notify.py`, `app/brickmon.py` (pass `outbox_path`), `app/web/server.py` (`/api/notify/log` → `{'sent': …, 'pending': n}` compatible: keep list, add header `X-Pending` and `/api/notify/pending`); Test `tests/test_notify_filter.py`.
**Produces:** `Notifier.category(key, severity) -> str`; `Notifier.channels_for(kind, key, severity) -> list[str]`; alert/report enqueue rows instead of sending; worker calls `run_once` every 5 s and right after an enqueue.
- [ ] Tests: `test_pillar_breakdown_notrun_go_to_telegram`, `test_other_alarm_not_to_telegram_but_email` (critical PLC alarm → `['email']`), `test_reports_to_telegram`, `test_enqueue_rows_per_chat` (2 chats → 2 telegram rows + 1 email row).
- [ ] Run, FAIL; implement; full suite PASS.

### Task 3: Not running for 20 min
**Files:** Modify `app/core/engine.py` (idle tracking in the group-state loop; `_not_running_check(now)` called next to `_breakdown_live`); Test `tests/test_not_running.py`.
**Produces:** `Engine.idle_since: float|None`; messages `f'{machine} not running for {N} min'` (severity `info`, key `NOTRUN{int(start)}`), body: since HH:MM, each group's state, latest stop explanation; end `f'{machine} running again after {N} min'` key `NOTRUNEND{int(start)}`.
- [ ] Tests: `test_message_after_20_min_once`, `test_running_again_message`, `test_short_idle_nothing`, `test_no_plc_data_not_idle` (RF4), `test_skipped_when_breakdown_announced` (RF5).
- [ ] Run, FAIL; implement; full suite PASS.

### Task 4: Weekly AI report catch-up (added by the user 21:55)
**Files:** Modify `app/core/ai.py` (`scheduler` → testable `weekly_due(now: datetime) -> datetime|None` and `scheduler_tick(now)`; `weekly_report(days=None, send=None, end=None)`; `gather(days, end=None)`); Test `tests/test_ai_weekly_catchup.py`.
**Produces:** week key `weekly@<ISO year>-W<week>`; marked done only after success; failure → next try after `[ai.weekly_report] retry_min = 15`; period ends at the scheduled time.
- [ ] Tests: `test_due_after_scheduled_time_same_week`, `test_still_due_next_day_if_not_done`, `test_not_due_when_done`, `test_failure_not_marked_done_and_retry_waits`, `test_period_ends_at_scheduled_time`.
- [ ] Run, FAIL; implement; full suite PASS.

### Task 5: Config, docs, simulator check, delivery
- [ ] `config.toml` keys + comments; README rows (Notifications, Breakdowns); spec doc (Claude Docs) section.
- [ ] Simulator: Telegram/e-mail unreachable (fake token / host) → rows pending, no crash; `not_running_after_min = 0.2` → not-running pair in notify log on a machine that idles.
- [ ] Full suite; package `notify_update.zip` + full `brickmon.zip`; stop simulator.
