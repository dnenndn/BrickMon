# Breakdown explanation — design

Piece 2 of 4 of the diagnostics work (1 movement watch ✔, 2 breakdown explanation, 3 slow cycles, 4 wear).

## Intent

When a machine stops, the plant engineer (the user) wants to know **why, in words he can act on**, at two moments:

1. **While it is happening** — on his phone, only for stops that matter.
2. **When he reads the shift report** — every stop of the shift, explained, with the causes that cost the most on top.

Today BrickMon already has the pieces but they sit in different places: the `stops` table (first critical alarm, or "No alarm. Missing: …" from the logic trace), the flight-recorder incident (first-out signals, trace), movement watch (travel times vs normal), and the alarm/stop history. Nothing joins them into one explanation, and nothing is sent when a stop drags on.

## Decisions taken with the user

- Reader: the user himself, live and in the report.
- Live: **only stops longer than 10 minutes** (setting), one message when the 10 minutes are reached and a second short one when the machine runs again. Shorter stops appear only in the report.
- Live: **only fault stops** (stops with an alarm). MANUAL stops and "no alarm" stops (AUTO but waiting) are never sent live; they are explained in the report only.
- My call, consistent with "only alarms": BrickMon's own movement time-out alarm counts as an alarm. On B3, 13 PLC time-outs are switched off, so a stuck movement stops the line without a PLC alarm; when the explanation finds a movement that timed out (cause 2a with the BrickMon time-out active), the stop is upgraded to `fault` and is sent live.
- Approach 3 (hybrid): live message built by fixed rules (offline, instant, nothing invented); in the shift report the same facts plus a short AI paragraph "likely reasons and what to check" (Claude API, switchable).

## Goals

- One **explanation** object per stop, built from data BrickMon already has, that reads as a short paragraph:
  *"B3 › Déchargeur – Zone 4 gripper stopped 11:42 (12 min so far). Cause: Z4 PINZA 3 did not reach its end sensor I80.2 (6.0 s, normal 1.5 s, PLC limit 8 s). Same cause 4× this week, 38 min lost. Check first: air pressure on zone 4, valve Q81.2, reed switch I80.2."*
- Live messages through the existing `Notifier` (Telegram / e-mail / webhook / WhatsApp when configured), severity of their own (`breakdown`) so people can opt in per channel and per WhatsApp recipient.
- Shift report: a **"Breakdowns explained"** section: stops grouped by cause, sorted by minutes lost, each with the explanation; every stop ≥ 10 min listed individually; AI paragraph per cause group when AI is enabled.
- Explanation also visible in the app where stops are already shown (Production / Overview stop list) — click a stop → explanation + link to its flight recording.

## Non-goals

- Changing how a stop is detected or how its cause is first attributed (`_stop_begin` / `_refine_stops` stay).
- Pieces 3 (slow cycles) and 4 (wear).
- Technicians typing what they repaired (possible later; would feed "what fixed it last time").
- Writing anything to a PLC.

## Anti-goals (failure even if it works)

- A live message that states something the data does not show. Every sentence in the live text must come from a recorded value.
- Message noise: more than one "stopped" message per breakdown, or messages for short stops.
- The live message depending on internet / the AI.
- A missing or failed AI paragraph breaking or delaying the shift report.

## The explanation — what it contains (rules, in this order)

Built by a pure function from the stop row plus what the engine recorded around it:

1. **What stopped** — machine, group name/area, start time, duration (or "so far").
2. **Cause** (first that applies):
   a. a **movement that did not finish**: a watched movement whose valve was ON at the stop without its end sensor, or whose last travel before the stop exceeded the "getting slow" level → name, sensor, time vs normal vs limit;
   b. the **first critical alarm** attributed to the stop (existing `cause_key/cause_text`), with the **first-out signal** from its flight recording when one exists;
   c. **no alarm** → the existing trace result "Missing: <inputs>";
   d. **manual / operator** → "Stopped by the operator (MANUAL) – no fault".
3. **History** — same cause key in the last 7 days: count and minutes lost; "first time in 7 days" otherwise.
4. **Check first** — fixed advice list chosen by cause type:
   - slow / unfinished movement: air pressure of the zone, the valve (output address), the end sensor (input address), mechanical binding;
   - drive alarm (Danfoss): the drive's fault/warning bits shown, check motor, load and the drive display;
   - PROFIBUS / safety / supply rule alarms: the station / module named in the alarm;
   - sensor in "Missing" list: sensor dirty, misaligned or cable;
   - other PLC alarm: the alarm's trigger condition from the program (already known per alarm).
   Advice lists live in one table in code, overridable per machine in `config.toml`.

Machine-specific wording is not invented: names and addresses come from the extracted model.

## Live messages

- Engine checks open **fault** stops each cycle (kind is settled by then: `_refine_stops` re-attributes within 6 s); when a stop reaches `[breakdowns] live_after_min` (default **10**) it sends **one** "stopped" message with the explanation so far.
- Several groups of the same machine stopping within 60 s count as **one breakdown** (one message, the first group's cause; the others listed as "also stopped").
- When the group (all of the breakdown's groups) runs again, one short message: "running again after N min – cause: …".
- A stop that ends before the threshold sends nothing.
- If BrickMon restarts during a stop, it does not resend for stops already announced (flag stored with the stop).

## Shift report

- New section after the stop Pareto: **Breakdowns explained**.
- Cause groups (same cause key / same movement / same missing inputs) sorted by minutes lost; each shows count, minutes, the rule explanation of the longest one, and the AI paragraph.
- AI paragraph: one Claude call per report with the facts of the top ≤ 5 cause groups (not raw data), asked for ≤ 3 sentences per cause, marked "AI" in the report. Uses the existing `[ai]` key/model; off if AI is disabled or `[breakdowns] ai_in_report = false`. Timeout/failure → section without AI paragraphs and a one-line note.

## Settings (`config.toml`)

```
[breakdowns]
live_after_min = 10      # send a live message when a stop lasts longer than this
live = true
ai_in_report = true
history_days = 7
```

## Constraints

- No new dependencies. Python stdlib + what the app already uses.
- Must work for all four machines; SABO / B2 without movement watch simply skip cause 2a when they have no data.
- Historian DB schema change only additive (new columns with defaults / new table).
- Live check cheap: once per second at most, no heavy queries in the fast poll path.

## Approaches considered

1. **Fixed rules only** — offline, instant, never invents; plain wording and generic advice.
2. **AI writes everything** — richer text; needs internet + key, seconds of delay, small cost per stop, may state unsupported things.
3. **Hybrid (chosen)** — rules for live and for the facts in the report; AI adds a short paragraph only in the report. Chosen because the message during a breakdown must be reliable without internet, and the report is where there is time for a fuller reading.

## Left to the builder (my calls, correctable)

- Where the explanation is stored (a column on `stops` vs a new table) — builder's choice, additive.
- Severity name `breakdown` for notifier routing and WhatsApp `alerts` lists; WhatsApp template reuse.
- Exact "slow" test for cause 2a reuses movement watch's flag (0.7 × limit or 1.5 × baseline).
- Grouping window 60 s and history 7 days are defaults in config.
