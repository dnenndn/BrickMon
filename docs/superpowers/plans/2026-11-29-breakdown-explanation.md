# Breakdown explanation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every stop gets a plain-language explanation (cause, history, what to check); fault stops longer than 10 min are announced live and again when the machine runs; the shift report gets a "Breakdowns explained" section with an optional AI paragraph per cause.

**Architecture:** A pure module `core/breakdowns.py` builds explanations from facts; the engine collects the facts at stop begin, stores the explanation in a new `breakdowns` table and runs the live check; the report groups stored explanations and asks the AI for short notes through a hook that may be absent or fail.

**Tech Stack:** Python 3.11 stdlib, SQLite (Historian), Flask, vanilla JS; anthropic SDK already used by `core/ai.py`.

**Spec:** `docs/superpowers/specs/2026-11-29-breakdown-explanation-design.md`

## Global Constraints

- No new dependencies.
- Historian schema change additive only: new table `breakdowns(stop_id INTEGER PRIMARY KEY, data TEXT, announced REAL, ended_sent REAL)`.
- Live messages: fault stops only (`kind == 'fault'`), threshold `[breakdowns] live_after_min = 10`, `live = true`; one "stopped" message per breakdown, one "running again" message; nothing for stops ending before the threshold.
- A stop with an active BrickMon movement time-out (`engine.cyl_timeouts[(i, d)] == 1`) at stop begin is upgraded to `kind='fault'`, `cause_key=f'CYL{i}{d}'`.
- Groups of the same machine stopping within 60 s of an announced stop = one breakdown (`[breakdowns] group_window_s = 60`).
- History window `[breakdowns] history_days = 7`; AI in report `[breakdowns] ai_in_report = true`.
- Live text contains only recorded values; no AI in the live path.
- AI failure/timeout never blocks or breaks the report.
- Notifier severity `breakdown` (routed like critical; WhatsApp category `breakdown`, opt-in per recipient or `all`).
- Live check at most once per second.

## Review Focus

1. Stop that ends before 10 min → no message at all (pinned in Task 2).
2. BrickMon restarted while an announced stop is open → no second "stopped" message (pinned in Task 2).
3. Two groups stopping 20 s apart → one message naming the second as "also stopped" (pinned in Task 2).
4. AI raises or times out → report renders the section without AI notes plus a one-line note (pinned in Task 3).
5. Machine without movements and stop without alarm or trace (SABO/B2 operator stop) → explanation still a valid sentence, no exception (pinned in Task 1).

---

### Task 1: Explanation module

**Files:**
- Create: `app/core/breakdowns.py`
- Test: `tests/test_breakdowns.py`

**Interfaces:**
- Produces:
  - `ADVICE: dict[str, list[str]]` keys `movement, drive, bus, supply, sensor, plc_alarm, manual, other`.
  - `cause_type(cause_key: str|None, kind: str, movement: dict|None) -> str` — `movement` if movement given or key starts `CYL`; `DRV`→drive; `DP`/`PN`→bus; `PWR`→supply; kind `manual`→manual; no key and kind contains `no alarm`→sensor; other key→plc_alarm; else other.
  - `explain(stop: dict, facts: dict, now: float, advice: dict|None = None) -> dict` with keys `cause_type, cause_key, cause, check: list[str], history: {'n','min'}, movement, first_out, also: list[str], text, fault: bool`.
    `stop`: `{'id','grp','start','end','kind','cause_key','cause_text'}`. `facts`: `{'machine','group','movement': dict|None, 'first_out': list[str], 'history': {'n','min'}, 'also': list[str]}`; `movement`: `{'name','dir','valve','sensor','elapsed','baseline','limit','timed_out'}`.
  - `history(db, cause_key: str|None, cause_text: str|None, now: float, days: float) -> dict` — `{'n': int, 'min': float}` of stops with the same `cause_key` (or same `cause_text` when key empty) since `now - days*86400`, open stops counted up to `now`.
  - `group_for_report(items: list[dict]) -> list[dict]` — items are `explain()` dicts plus `dur`; groups by `cause_key or cause`, each `{'key','cause','cause_type','n','min','longest': item,'check','items'}`, sorted by `min` desc.

- [ ] **Step 1: Write the failing tests** in `tests/test_breakdowns.py`:
  - `test_movement_text`: movement `{'name':'Z4 PINZA 3','dir':'UP','valve':'Q81.2','sensor':'I80.2','elapsed':6.0,'baseline':1.5,'limit':8.0,'timed_out':False}`, history `{'n':4,'min':38}`, stop open since `now-720` → `cause_type=='movement'`; `'Z4 PINZA 3'`, `'I80.2'`, `'6.0 s'`, `'normal 1.5 s'`, `'limit 8 s'`, `'4× in 7 days'`, `'38 min'`, `'12 min so far'` all in `text`; `check[0]` mentions `'air pressure'`; `'Q81.2'` in a check line.
  - `test_alarm_text_with_first_out`: kind fault, cause_key `'ALL.042'`, cause_text `'Thermal fan zone 2'`, first_out `['I12.3 Thermal M201']` → `cause_type=='plc_alarm'`, both strings in text.
  - `test_no_alarm_no_history_no_movement` (Review Focus 5): kind `'operator/no alarm'`, cause_text `''`, facts with `movement None, first_out [], history {'n':1,'min':0}` → no exception, `text` non-empty, contains `'first time in 7 days'`, `fault is False`.
  - `test_cause_type_mapping`: DRV3→drive, DP5→bus, PWR1→supply, CYL4UP→movement, kind manual→manual.
  - `test_advice_override`: `explain(..., advice={'movement':['Check X']})` → `check == ['Check X', ...addresses]` (override replaces generic lines; address lines still appended).
  - `test_history_counts` with a temp Historian: three stops same key (one open) and one other key → `n==3`, minutes include the open one up to `now`.
  - `test_group_for_report_sorted`: two causes, minutes 5 and 30 → first group has `min==30`, `n` counted.
- [ ] **Step 2:** Run `python -m pytest tests/test_breakdowns.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `app/core/breakdowns.py`. Text format (exact order, sentences joined by spaces):
  `"{machine} – {group} stopped {HH:MM} ({N} min so far|lasted N min)."` · cause sentence (movement: `"Cause: {name} {dir} did not reach its end sensor {sensor} ({elapsed:.1f} s, normal {baseline:.1f} s, limit {limit:g} s)."`; timed_out adds `" – BrickMon time-out"`; alarm: `"Cause: {cause_text}."` + `" First signal: {first_out[0]}."` when present; sensor: `"No alarm. {cause_text}."` or `"No alarm and no missing input found."`; manual: `"Stopped by the operator (MANUAL) – no fault."`) · history (`"Same cause {n}× in {days} days, {min} min lost."` or `"First time in {days} days."`) · `"Also stopped: …."` when `also` · `"Check first: " + "; ".join(check) + "."`.
  Durations: whole minutes (round), `baseline` may be None → omit `", normal …"`.
- [ ] **Step 4:** Run the same command — Expected: 7 passed.
- [ ] **Step 5:** Ledger line (no git).

### Task 2: Engine — record, upgrade, live messages

**Files:**
- Modify: `app/core/historian.py` (schema line for `breakdowns`)
- Modify: `app/core/engine.py` (`_stop_begin`, stop end in group-state loop, new `movement_status`, `_breakdown_live`, call in cycle near `_refine_stops`; `_refine_stops` re-explains after re-attribution)
- Modify: `app/core/notify.py` (`_icon`: `'breakdown': '🛠'`), `app/core/whatsapp.py` (`ICON['breakdown'] = '🛠'`)
- Test: `tests/test_engine_breakdowns.py`

**Interfaces:**
- Consumes: Task 1 `explain`, `history`.
- Produces:
  - `Engine.movement_status(now: float) -> list[dict]` — per confirmed movement direction currently moving or flagged: `{'index','name','dir','valve','sensor','elapsed','baseline','limit','timed_out','slow'}`.
  - `Engine.explain_stop(stop_id: int, now: float) -> dict` — builds facts, calls `explain`, upserts `breakdowns.data` (JSON), returns it.
  - `Engine._breakdown_live(now: float) -> None`.
  - Messages via `self.notifier.alert(title, body, severity='breakdown', key=...)`; title `f"{machine} stopped – {cause short}"`, key `f'BD{stop_id}'`; end: title `f"{machine} running again after {N} min"`, body `f"Cause: {cause}"`, key `f'BDEND{stop_id}'`.
- Movement chosen for a stop: a timed-out one first, else one moving with `elapsed > 0.7*limit` or `elapsed > 1.5*baseline`, else the most recent slow flag in the same group's area; none → None.

- [ ] **Step 1: Write failing tests** (`tests/test_engine_breakdowns.py`, reuse `make_engine`/`movement` helpers from `tests/test_engine_movements.py` by import; a `RecNotifier` storing calls):
  - `test_stop_with_timed_out_movement_becomes_fault`: set `eng.cyl_timeouts[(900,'UP')]=1`, call `_stop_begin(group, now, 'STOPPED')` → stops row `kind=='fault'`, `cause_key=='CYL900UP'`; `breakdowns.data` present.
  - `test_live_after_threshold_once`: fault stop at t0; `_breakdown_live(t0+599)` → 0 alerts; `t0+601` → 1 alert severity `breakdown`; `t0+700` → still 1.
  - `test_short_stop_sends_nothing` (RF1): fault stop ends at t0+300 → after `_breakdown_live(t0+700)` 0 alerts and no end message.
  - `test_running_again_message`: announced stop then end → 1 extra alert whose title contains `'running again after'`.
  - `test_non_fault_never_live`: kind manual / no alarm, 20 min → 0 alerts.
  - `test_restart_no_resend` (RF2): announce, build a second Engine on the same DB, put the open stop id in its `open_stops`, `_breakdown_live(t0+900)` → 0 alerts.
  - `test_two_groups_one_message` (RF3): fault stops for groups 1 and 2 at t0 and t0+20 → one "stopped" alert, body contains `'Also stopped'` and group 2's title.
- [ ] **Step 2:** `python -m pytest tests/test_engine_breakdowns.py -q` — Expected: FAIL.
- [ ] **Step 3:** Implement. `announced`/`ended_sent` persisted in `breakdowns`; `_breakdown_live` reads open fault stops from `self.open_stops` and `breakdowns`, throttled to 1/s; group window from config; advice override from `self.cfg['breakdowns']['advice']` (per machine through the existing `deep_merge`). Stop end path: if announced and not ended_sent → end message, set `ended_sent`; always re-explain with final duration.
- [ ] **Step 4:** Run Task 2 tests and the whole suite `python -m pytest tests -q` — Expected: all pass.
- [ ] **Step 5:** Ledger line.

### Task 3: Shift report section + AI notes

**Files:**
- Modify: `app/core/report.py` (`compute`: `res['breakdowns']`; `render_html`: section after the Pareto; `render_text`: top 3 causes)
- Modify: `app/core/breakdowns.py` (`AI_NOTES` hook, `add_ai_notes`)
- Modify: `app/core/ai.py` (`Assistant.breakdown_notes(machine: str, groups: list[dict]) -> dict[str, str]`)
- Modify: `app/brickmon.py` (`make_report` calls `add_ai_notes`; main sets `B.AI_NOTES = assistant.breakdown_notes` when AI enabled)
- Test: `tests/test_report_breakdowns.py`

**Interfaces:**
- Produces: `res['breakdowns'] = {'groups': group_for_report(...), 'ai': None|'ok'|'<note>'}`; each stop in `res['stops']` gains `'id'`.
  `add_ai_notes(res: dict, machine: str, enabled: bool, timeout_s: float = 60) -> None` — calls `AI_NOTES(machine, top5)` in a thread with timeout; sets `group['ai']` text; on exception/timeout sets `res['breakdowns']['ai'] = 'AI notes unavailable this time (<reason>)'`.
  `breakdown_notes` sends only the groups' facts (cause, n, min, longest text, check), asks for JSON `{key: "≤3 sentences"}`, model from `[ai]`.
- [ ] **Step 1: Write failing tests:** `test_compute_has_groups` (engine with two stored explained stops → `res['breakdowns']['groups']` length 2, sorted); `test_html_section_present` (`'Breakdowns explained'` in HTML, longest text present); `test_ai_notes_added` (fake `AI_NOTES` returning `{key: 'Likely air leak.'}` → HTML contains `'Likely air leak.'` and an `AI` label); `test_ai_failure_safe` (RF4: fake raises → HTML still rendered, contains `'AI notes unavailable'`); `test_ai_disabled` (`enabled=False` → hook not called).
- [ ] **Step 2:** `python -m pytest tests/test_report_breakdowns.py -q` — Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full suite — Expected: all pass.
- [ ] **Step 5:** Ledger line.

### Task 4: App view, config, docs, simulator check, delivery

**Files:**
- Modify: `app/web/server.py` (`GET /api/stops/<int:sid>/explain` → stored data, or built on demand via `explain_stop`; includes incident id of `cause_key` alarm within ±20 s if any)
- Modify: `app/web/static/app.js` (Production stops table: row click → modal/expand with `text`, check list, link to flight recording)
- Modify: `app/config.toml` (`[breakdowns]` block from the spec, commented), `README.md`, spec doc (Claude Docs `9db6ddea-…`), `app/sim/simulator.py` only if needed to produce a > 10 min fault stop (config `sim_breakdown_after_s`)
- Test: simulator run

- [ ] **Step 1:** Endpoint test in `tests/test_report_breakdowns.py::test_explain_endpoint` with Flask test client (`create_app(machine)`) → 200, `text` present; unknown id → 404. Run, watch fail, implement, pass.
- [ ] **Step 2:** UI + config + README.
- [ ] **Step 3:** Simulator with `live_after_min = 0.5` and a forced fault stop: one "stopped" notification logged (`/api/notify/sent` or notifier log), one "running again"; screenshot Production stop explanation; no tracebacks in log.
- [ ] **Step 4:** Full suite; package `breakdown_explanation_update.zip` + full `brickmon.zip` (exclude `app/var`, delete `*_sim.db*`), stop simulator.
- [ ] **Step 5:** Ledger line.
