# Movement watch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Time every identifiable B3 pneumatic movement (valve output → end sensor) with BrickMon's existing cylinder supervision, using the PLC's own (disabled) FC176 time-outs as limits, and propose further movements learned from logged data on every machine.

**Architecture:** Movements are found offline by the B3 extractor (name pairs + FC176 networks) and written into `machine.json` → `cylinders` in the format the engine already supervises. Learned pairs are computed by Insights from the `events` table, confirmed by an engineer, stored in `app/var/<machine_id>_movements.json` and merged into `cylinders` at engine start. Unconfirmed pairs never raise alarms.

**Tech Stack:** Python 3.11+, pdfplumber (parser), Flask, SQLite, vanilla JS. Tests: pytest (`python -m pytest tests`).

**Spec:** `docs/superpowers/specs/2026-11-29-movement-watch-design.md`

## Global Constraints

- BrickMon stays read-only towards the PLCs; no PLC program change.
- Pairs from guesses (learned) must not raise alarms until confirmed (engineer PIN).
- A disabled PLC time-out stays visible as a finding.
- B3 timing resolution = poll cycle (500 ms default); offer `poll_ms = 200` for B3 in `config.toml` comments only.
- The project is not a git repository and the user has not asked for commits: "save" instead of commit.
- Movement record format = existing `cylinders` entries: `index, title, name, area, Q_UP, I_UP, Q_DN, I_DN ({addr, alt, neg, name}), err_up, err_dn, sp_word, cnt_word, timeout_s, timeout_src`, plus new keys `source` (`name` | `plc_timeout` | `learned`), `confirmed` (bool), `plc_timeout_disabled` (bool).

## Review Focus

- A valve held on for a long time (output stays 1, e.g. clamp kept closed) must give one travel time, not repeated time-outs → test in Task 4.
- Sensor already reached when the output switches on (re-command) must not record a 0 s travel → existing `fb0` logic; test in Task 4.
- Movement with only one direction paired (only `Q_UP/I_UP`) must work → test in Task 2.
- A learned pair with too few samples (< 20) or inconsistent delay must not be proposed → test in Task 5.
- PLC offline (values `None`) must not create time-outs → existing guard; test in Task 4.

---

### Task 1: Parser records logic wired into block inputs

**Files:**
- Modify: `tools/tia_pdf_model.py` (box handling in `parse_network`, ~line 488)
- Test: `tests/test_tia_b3.py` (create)

**Interfaces:**
- Produces: every call dict gets `pin_exprs: dict[str, expr]` for input pins wired from contacts (pin ≠ `EN`); leaves of those expressions are added to the network's reads (so `xref_read` lists them).

- [ ] **Step 1: Write the failing test** – parse only the pages of B3 `FC16` (find them with `pdftotext` or the `page` field of an existing FC16 call in `app/machines/B3/dechargeur/model_base.json`) into a temp model; skip if `../b3/dechargeur.pdf` is missing.

```python
def test_fc176_set_pin_is_recorded(b3_fc16_model):
    c = next(c for c in b3_fc16_model['calls'] if c['caller'] == 'FC16' and c['net'] == 6)
    leaves = leaves_of(c['pin_exprs']['SET'])
    assert {'Q51.2', 'I53.5', 'M1.3'} <= leaves
    assert c['params']['VAL_SET'] == '100' and c['params']['ON_TIMER'] == 'M1217.5'
```

- [ ] **Step 2: Run** `python -m pytest tests/test_tia_b3.py -v` → FAIL (`KeyError: 'pin_exprs'`).
- [ ] **Step 3: Implement** in the `if el['block'] or el['instance']:` branch: `pin_exprs = {k: expr(p['net']) for k, p in ins.items() if not p['op'] and p.get('net') is not None and k != 'EN'}`; store on the call; `reads |= leaves(...)` for each.
- [ ] **Step 4: Run** the test → PASS; run the full B3 parse (`python tools/tia_pdf_model.py --pdf ../b3/dechargeurB3.pdf --tags ../b3/bb48f864-PLCTags.xlsx --out /tmp/b3/model_base.json`) and check the summary line still reports 127 blocks / 1000 networks.
- [ ] **Step 5: Save** and install the new model in `app/machines/B3/dechargeur/`.

### Task 2: Movement finder (names + PLC time-outs)

**Files:**
- Create: `tools/movements.py`
- Test: `tests/test_movements.py`

**Interfaces:**
- Consumes: model dict (`symbols`, `calls` with `pin_exprs`, `params`).
- Produces: `name_pairs(symbols: dict) -> list[dict]`, `plc_timeout_movements(model: dict, block='FC176') -> list[dict]`, `build_cylinders(name: list, plc: list, start_index=0) -> list[dict]` (cylinders format above, `source`, `confirmed=True`, `plc_timeout_disabled`).

Direction table (my call, labels only): up-type `SU, AV, AP, CH, ROT90` → `UP`; down-type `GIU, IND, SAP, SCH, ROT0` → `DN`. Name rule: `^(\d)L(<dir>)[ _.]?(<device>)$` output ↔ `^(\d)K(<dir>)[ _.]?(<device>)$` input, device compared after removing non-alphanumerics. Area = zone digit → B3 zone name (`Zone 1 …` from `machine.json` groups). FC176: valve = `Q` leaves of `pin_exprs['SET']`, sensor = `I` leaves; disabled if `M1.3` is among the leaves; `timeout_s = int(VAL_SET) / 10`.

- [ ] **Step 1: Write the failing tests**

```python
def test_name_pair_both_directions():
    S = {'Q77.0': {'name': '1LSU BARRIERA CENTR.'}, 'I53.5': {'name': '1KSU BARRIERA CENTR.'},
         'Q77.1': {'name': '1LGIU BARRIERA CENTR.'}, 'I53.6': {'name': '1KGIU BARRIERA CENTR.'}}
    [m] = build_cylinders(name_pairs(S), [])
    assert (m['Q_UP']['addr'], m['I_UP']['addr'], m['Q_DN']['addr'], m['I_DN']['addr']) == ('Q77.0', 'I53.5', 'Q77.1', 'I53.6')
    assert m['source'] == 'name' and m['confirmed'] is True

def test_single_direction_pair():
    S = {'Q80.6': {'name': '4LAP_PINZA 1'}, 'I80.0': {'name': '4KAP_PINZA 1'}}
    [m] = build_cylinders(name_pairs(S), [])
    assert m['Q_UP']['addr'] == 'Q80.6' and m['Q_DN'] is None

def test_plc_timeout_gives_limit_and_disabled_flag():
    model = {'symbols': {...}, 'calls': [{'callee_id': 'FC176', 'caller': 'FC16', 'net': 6,
             'params': {'VAL_SET': '100', 'ON_TIMER': 'M1217.5'},
             'pin_exprs': {'SET': AND(bit('M11.0'), OR(AND(bit('Q51.2'), NOT(bit('I53.5'))), AND(bit('Q51.3'), NOT(bit('I53.6')))), bit('M1.3'))}}]}
    [m] = plc_timeout_movements(model)
    assert m['timeout_s'] == 10.0 and m['plc_timeout_disabled'] is True and m['alarm'] == 'M1217.5'
```

- [ ] **Step 2: Run** `python -m pytest tests/test_movements.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** the three functions; `build_cylinders` merges a PLC time-out movement into the name pair with the same valve (keeps the name pair's labels, takes `timeout_s`, `timeout_src = 'PLC FC16 N6 (VAL_SET 100, disabled)'`), and adds PLC-only movements as new entries.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Save.**

### Task 3: B3 extractor uses the movement finder

**Files:**
- Modify: `tools/extract_b3.py` (cylinders, findings)
- Test: `tests/test_movements.py` (add)

**Interfaces:**
- Consumes: Task 2 functions. Produces: `machine.json` `cylinders` non-empty for B3; finding `"<n> PLC movement time-outs are switched off"`.

- [ ] **Step 1: Write the failing test** – run the extractor on the installed B3 model into a temp file and assert `len(cylinders) >= 31`, every entry has `Q_UP` or `Q_DN`, all `confirmed`, indexes unique, and the finding exists when any `plc_timeout_disabled`.
- [ ] **Step 2: Run** → FAIL (cylinders == 0).
- [ ] **Step 3: Implement** – replace `'cylinders': []` with `build_cylinders(name_pairs(S), plc_timeout_movements(m))`; default `timeout_s = 5.0` (`timeout_src = 'monitor default'`) where no PLC value; add the finding listing disabled time-outs (address of the alarm bit + movement name); add a `config.toml` comment `# poll_ms = 200  # finer movement timing (±0.1 s)` in the B3 block.
- [ ] **Step 4: Run** → PASS; run `python tools/export_lists.py --data ../app/machines/B3/dechargeur --out ../docs/lists/B3_dechargeur` and check `cylinders.csv` is filled.
- [ ] **Step 5: Save.**

### Task 4: Engine – movement source, confirmation gate, learned movements file

**Files:**
- Create: `app/core/movements.py`
- Modify: `app/core/engine.py` (`__init__`: merge learned movements; `build_alarms`: skip time-out alarms for `confirmed is False`; `_cyl_health`: no warning for unconfirmed)
- Test: `tests/test_engine_movements.py`

**Interfaces:**
- Produces: `load_learned(var_dir: Path, machine_id: str) -> list[dict]`, `save_learned(var_dir, machine_id, items: list[dict]) -> None`, `merge(cylinders: list[dict], learned: list[dict]) -> list[dict]` (new indexes continue after the highest existing one; a learned pair whose valve is already watched is dropped).

- [ ] **Step 1: Write the failing tests**

```python
def test_merge_skips_already_watched_valve(): ...
def test_unconfirmed_movement_never_alarms(engine_with_movement(confirmed=False)):
    # drive Q on, sensor never comes, 30 s pass
    assert not any(k.startswith('CYL') for k in eng.active)
def test_long_hold_gives_one_travel(engine_with_movement()):
    # Q on, sensor on after 1.2 s, Q stays on 60 s
    assert travel_rows() == [1.2 ± poll] and not eng.active
def test_sensor_already_reached_gives_no_zero_travel(...): ...
def test_plc_offline_no_timeout(...): ...   # snapshot values None
```

(Build the engine with the existing simulator-free path: `Engine(cfg, model, plc=None, hist=Historian(tmp), notifier=Null())` and feed `Snap` objects to `_cylinder`; use the minimal fixture the other tests use, or create one in `tests/conftest.py`.)

- [ ] **Step 2: Run** `python -m pytest tests/test_engine_movements.py -v` → FAIL.
- [ ] **Step 3: Implement** `core/movements.py`; in `Engine.__init__` call `merge(self.M['cylinders'], load_learned(var_dir, mid))` (pass `var_dir` and `machine_id` through `cfg`: `cfg['var_dir']`, `cfg['id']` set in `brickmon.py`); gate alarms/warnings on `c.get('confirmed', True)`.
- [ ] **Step 4: Run** → PASS; run all tests `python -m pytest tests -q`.
- [ ] **Step 5: Save.**

### Task 5: Learning new movements from data (all machines) + confirm

**Files:**
- Modify: `app/core/insights.py` (new section `movements_found`), `app/web/server.py` (`POST /api/movements/confirm`, engineer PIN), `app/web/static/app.js` (Confirm / Ignore buttons in the Insights list)
- Test: `tests/test_learn_pairs.py`

**Interfaces:**
- Produces: `learn_pairs(events: list[tuple[float, str, int]], outputs: set[str], inputs: set[str], watched: set[str], min_n=20, max_delay=15.0, min_share=0.8) -> list[dict]` returning `{valve, sensor, n, median_s, p90_s, share}`; confirm endpoint body `{valve, sensor, direction, name}` → appends a movement with `source='learned', confirmed=True` via `save_learned`, effective after restart (say so in the UI).

Rule: for each rising edge of an unwatched output, the first input that rises within `max_delay` s; a pair is proposed when it is the same input in ≥ `min_share` of ≥ `min_n` edges.

- [ ] **Step 1: Write the failing tests** – synthetic events: Q1.0 rises 30× followed by I2.0 after 0.8–1.2 s → proposed with `n == 30`, `0.8 <= median_s <= 1.2`; Q1.1 rises 30× with random inputs → not proposed; Q1.2 rises 10× → not proposed (< 20); watched valve → not proposed.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `learn_pairs` in `insights.py` and the section (`'id': 'movements_found'`, items with `sev 'info'`, title `"New movement: <valve name> → <sensor name> (median 1.0 s, 30×)"`); endpoint + buttons; ignored pairs stored in the same JSON with `ignored: true` and not proposed again.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Save.**

### Task 6: Simulator, end-to-end check, docs, delivery

**Files:**
- Modify: `app/sim/simulator.py` (one B3 gripper head drifts slower: set `cyl_drift` for the movement whose name contains `PINZA 4` in `setting_tia`), `README.md`, spec doc (Claude Docs, B3 section), `docs/lists/B3_dechargeur/*`
- Test: manual verification below

- [ ] **Step 1:** Run all tests `python -m pytest tests -q` → all pass.
- [ ] **Step 2:** Run the simulator fast (`speed = 8`, copy of config) for B3 ≥ 10 min; check `/m/B3_DECH/api/maintenance` lists ≥ 31 movements with travel times and that the drifting head gets a "getting slow" warning; no traceback in the log; the other machines still connect.
- [ ] **Step 3:** Screenshot the Maintenance page (B3) and the Insights page; look at them.
- [ ] **Step 4:** Update README (B3 movements, learned movements, poll option) and the spec doc; export lists.
- [ ] **Step 5:** Package `movement_watch_update.zip` (changed files) and the full `brickmon.zip`; deliver with what was verified only in the simulator.
