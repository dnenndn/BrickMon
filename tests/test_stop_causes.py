"""Stop causes that are right per zone (B3): stops left open by a restart are closed, an alarm already on when the
zone started is not the cause of its stop, a drive fault and a movement time-out stop only their own zone, and a
jump of the PLC's coded counter is not production."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap  # noqa: E402

T0 = 1_766_600_000.0


def b3(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    e.explain_stop = lambda *a, **k: None
    return e


def grp(e, n):
    return [g for g in e.groups() if g['n'] == n][0]


def row(e, sid):
    e.hist.flush()
    return e.hist.db.execute('SELECT kind, cause_key, end FROM stops WHERE id=?', (sid,)).fetchone()


def activate(e, key, t):
    e.active[key] = {'id': 0, 'start': t, 'def': e.alarm_defs[key]}


def test_stops_left_open_by_a_restart_are_closed_at_last_seen(tmp_path):
    e = b3(tmp_path)
    e.hist.execute('INSERT INTO stops(grp,start,kind,cause_key,cause_text) VALUES(1,?,?,?,?)', (T0, 'fault', 'X', 'x'))
    e.hist.event(T0 + 500, 'I6.0', 1)
    e.hist.flush()
    e.hist.db.execute('DELETE FROM counters')
    e.hist.db.commit()
    assert e.close_orphan_stops() == 1
    assert e.hist.db.execute('SELECT end FROM stops').fetchone()[0] == T0 + 500


def test_new_stop_closes_an_untracked_open_row_of_the_same_group(tmp_path):
    e = b3(tmp_path)
    e.hist.execute('INSERT INTO stops(grp,start,kind,cause_key,cause_text) VALUES(2,?,?,?,?)', (T0, 'fault', 'X', 'x'))
    e.hist.flush()
    e._stop_begin(grp(e, 2), T0 + 900, 'STOPPED')
    e.hist.flush()
    ends = [r[0] for r in e.hist.db.execute('SELECT end FROM stops WHERE grp=2 ORDER BY id')]
    assert ends == [T0 + 900, None]


def test_alarm_already_on_when_the_zone_started_is_not_the_cause(tmp_path):
    e = b3(tmp_path)
    activate(e, 'PLC407', T0 - 3600)
    e.run_start[1] = T0 - 600
    e._stop_begin(grp(e, 1), T0, 'STOPPED')
    assert row(e, e.open_stops[1])[1] != 'PLC407'


def test_alarm_starting_while_running_is_the_cause(tmp_path):
    e = b3(tmp_path)
    e.run_start[1] = T0 - 600
    activate(e, 'PLC407', T0 - 2)
    e._stop_begin(grp(e, 1), T0, 'STOPPED')
    assert row(e, e.open_stops[1])[:2] == ('fault', 'PLC407')


def test_drive_fault_stops_only_its_zone(tmp_path):
    e = b3(tmp_path)
    assert e.alarm_defs['DRVINV@3610S'].op_groups == (5,)
    activate(e, 'DRVINV@3610S', T0 - 2)
    e._stop_begin(grp(e, 2), T0, 'STOPPED')
    e._stop_begin(grp(e, 5), T0, 'STOPPED')
    assert row(e, e.open_stops[2])[1] != 'DRVINV@3610S'
    assert row(e, e.open_stops[5])[1] == 'DRVINV@3610S'


def test_movement_time_out_stops_only_its_zone(tmp_path):
    e = b3(tmp_path)
    c = [c for c in e.M['cylinders'] if c['index'] == 4][0]          # Z2 PAL.MIS, zone 2
    e.cyl_timeouts[(4, 'DN')] = 1
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    e._stop_begin(grp(e, 2), T0, 'STOPPED')
    assert row(e, e.open_stops[3])[1] != 'CYL4DN'
    assert row(e, e.open_stops[2])[1] == 'CYL4DN' and c['area'].startswith('Zone 2')


def test_coded_counter_jump_is_not_production(tmp_path):
    e = b3(tmp_path)
    vals = [41, 43, 63]          # 4 wagons + 1 pillar → +2 pillars (one cycle) → jump of 2 wagons / 6 pillars
    prev = None
    for i, v in enumerate(vals):
        s = Snap(T0 + i).word('DB190.DBW30', v).build(T0 + i)
        e._production(s, prev)
        prev = s
    e.hist.flush()
    rows = e.hist.db.execute("SELECT item, n FROM production WHERE item IN ('pillars','wagons')").fetchall()
    assert rows == [('pillars', 2)]
