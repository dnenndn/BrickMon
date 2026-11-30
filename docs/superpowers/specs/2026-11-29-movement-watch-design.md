# Movement watch – design (piece 1 of 4)

Date: 29 Nov 2026 · Status: waiting for approval

## Why
The plant loses time to breakdowns whose cause is unclear, to slow cycles and to wear that nobody sees coming.
A pneumatic movement (valve output → end-of-travel sensor) that gets slower or does not finish is the most common
root of all three. BrickMon already times 25 movements on B2 and reads SABO's own supervision, but **B3 has none**:
about 76 valve outputs and 82 sensors, and the PLC's own time-outs for them (block FC176, 42 calls) are switched off
with an `OFF` contact. Pieces 2–4 (breakdown explanation, slow cycles, wear) build on these timings.

## Goals
- Time every B3 movement whose valve and end sensor can be identified, with the same supervision B2 has today:
  travel time per movement, learned normal time, "getting slower" warning, time-out alarm when the sensor never comes.
- Use the PLC's own time-out values (FC176 `VAL_SET`) as limits where they exist, and say which PLC time-outs are disabled.
- Find the movements that cannot be paired from the names, from the logged data, and propose them for confirmation.
- Show it on the Maintenance page (already has the cylinder table) and in Insights.

## Non-goals
- No change to any PLC program; BrickMon stays read-only.
- No new hardware or faster PLC communication beyond a configuration option.
- Breakdown explanation, cycle analysis and wear trends are pieces 2–4.

## Anti-goals (would make it a failure even if it works)
- Alarms that fire every cycle because a pair is wrong (pairs from guesses must not raise alarms until confirmed).
- Hiding a disabled PLC safety time-out: it must stay visible as a finding.

## Constraints
- Timing resolution = poll cycle (B3: 500 ms, so ±0.25 s per sample). Trends use medians of many samples, which is
  reliable; single-movement time-outs keep a margin. `poll_ms = 200` is offered as an option for B3 (S7-1500 can take it).
- B3 is not connected yet (IP + PUT/GET pending): everything is verified in the simulator until then.

## Approaches considered
1. **Pairs from symbol names only** – 31 certain pairs (`4LAP_PINZA 1` Q80.6 ↔ `4KAP_PINZA 1` I80.0 …). Quick, safe,
   but leaves ~45 outputs (gripper close `4LCH_PINZA n`, rollers, teeth, barriers) unwatched.
2. **Names + PLC time-out blocks + learned pairs (chosen)** – (a) the 31 name pairs; (b) the FC176 networks: the
   contacts wired into each block's `SET` input name the valve and sensor and the block gives the limit (`VAL_SET`) and
   whether it is disabled (`OFF`). This needs a parser improvement: the TIA reader does not yet record contacts wired
   into a box input (same gap that hid the FB190 count pulse); (c) after a few days of real data, BrickMon proposes
   further pairs where an input reliably follows an output within 0.1–15 s, shown in Insights for the engineer to confirm.
3. **Learned pairs only** – no extraction work, but nothing until weeks of real data, and pairs would be guesses.

## Design (approach 2)
- Parser: record boolean expressions wired into LAD box inputs (`SET`, `Imp_conteggio` …) as call parameters.
- Extractor (`extract_b3.py`): build `cylinders` from name pairs (direction words SU/GIU, AV/IND, AP/SAP, CH/SCH,
  ROT…) and from FC176 calls; limit = `VAL_SET`/10 s where known, else the monitor default; flag `plc_timeout_disabled`.
- Engine: unchanged supervision (already generic); add early-warning ratio per movement and `source`
  (name / PLC time-out / learned) on each movement; learned pairs never alarm until confirmed.
- Learning: Insights section "Movements found in the data" with confirm button (engineer PIN) → stored in
  `var/` and merged into the movement list at start.
- Other machines: run the same name/learning search on SABO and B2 and list any unwatched movement found.
- Simulator: B3 movements simulated like B2 cylinders, with one slowly degrading head.

## Left to the builder
Exact direction-word table, default limits per movement family, layout of the confirm list.
