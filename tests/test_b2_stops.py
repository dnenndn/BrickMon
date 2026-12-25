"""B2 Déchargeur: drive 1U112 (PROFIBUS slave 26) drop-outs must not hide the real stops.

- a slave-missing alarm belongs to the group of its PLC alarm (1U112 = short bench), not to every group;
- a drop-out during a push is not a fault, unless it lasts longer than max_s;
- a long shutdown with only a slave-missing alarm is 'line off', not a breakdown;
- each drop-out records the drive's last status before it and how long after the push it came.
"""
import io
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine  # noqa: E402
from test_web_speed import client  # noqa: E402

T0 = 1_766_600_000.0
PUSH = {'alarms': ['DP26M'], 'bits': ['M6.2', 'Q2.1'], 'window_s': 60, 'max_s': 120}


def b2(tmp_path, **bd):
    e = engine(tmp_path, 'B2/dechargeur')
    e.cfg['breakdowns'] = dict(bd)
    e.explain_stop = lambda *a, **k: None
    return e


def grp(e, n):
    return [g for g in e.groups() if g['n'] == n][0]


def activate(e, key, t):
    e.active[key] = {'id': 0, 'start': t, 'def': e.alarm_defs[key]}


def stop(e, sid):
    e.hist.flush()
    return e.hist.db.execute('SELECT kind, cause_key, cause_text FROM stops WHERE id=?', (sid,)).fetchone()


def test_slave_missing_alarm_belongs_to_its_bench(tmp_path):
    e = b2(tmp_path)
    assert e.alarm_defs['DP26M'].groups == (4,)          # PLC alarm 130 'ABSENSE INVERTER 1U112' is in alarm group 4


def test_slave_26_is_not_the_cause_of_an_entrance_rollers_stop(tmp_path):
    e = b2(tmp_path)
    activate(e, 'DP26M', T0 - 3)
    e._stop_begin(grp(e, 1), T0, 'STOPPED')
    assert stop(e, e.open_stops[1])[1] != 'DP26M'


def test_slave_26_without_push_is_a_fault_of_the_short_bench(tmp_path):
    e = b2(tmp_path, push_dropout=PUSH)
    activate(e, 'DP26M', T0 - 3)
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    k, ck, _ = stop(e, e.open_stops[3])
    assert (k, ck) == ('fault', 'DP26M')


def test_dropout_during_push_is_not_a_fault(tmp_path):
    e = b2(tmp_path, push_dropout=PUSH)
    e.push_last = T0 - 5
    activate(e, 'DP26M', T0 - 3)
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    k, ck, txt = stop(e, e.open_stops[3])
    assert k == 'push' and ck == '' and 'push' in txt.lower()


def test_dropout_longer_than_max_becomes_a_fault(tmp_path):
    e = b2(tmp_path, push_dropout=PUSH)
    e.push_last = T0 - 5
    activate(e, 'DP26M', T0 - 3)
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    sid = e.open_stops[3]
    e._push_dropout_check(T0 + 100)
    assert stop(e, sid)[0] == 'push'
    e._push_dropout_check(T0 + 130)
    assert stop(e, sid)[:2] == ('fault', 'DP26M')


def test_push_tracking_from_bits(tmp_path):
    from test_dryer import Snap
    e = b2(tmp_path, push_dropout=PUSH)
    e._push_track(Snap(T0).bit('Q2.1', 1).build(T0))
    e._push_track(Snap(T0 + 30).bit('Q2.1', 0).build(T0 + 30))
    assert e.push_last == T0 and e._at_push(T0 + 50) and not e._at_push(T0 + 61)


def test_long_shutdown_with_slave_missing_is_line_off(tmp_path):
    e = b2(tmp_path, line_off_after_min=120)
    activate(e, 'DP26M', T0 - 1)
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    sid = e.open_stops[3]
    e.idle_since = T0
    e._line_off_check(T0 + 119 * 60)
    assert stop(e, sid)[0] == 'fault'
    e._line_off_check(T0 + 121 * 60)
    k, ck, txt = stop(e, sid)
    assert k == 'line off' and 'shut down' in txt.lower()


def test_long_stop_with_a_real_alarm_stays_a_fault(tmp_path):
    e = b2(tmp_path, line_off_after_min=120)
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    sid = e.open_stops[3]
    e.hist.execute("UPDATE stops SET kind='fault', cause_key='ALM130', cause_text='thermal' WHERE id=?", (sid,))
    e.idle_since = T0
    e._line_off_check(T0 + 300 * 60)
    assert stop(e, sid)[0] == 'fault'


def test_line_off_needs_the_machine_idle_the_whole_time(tmp_path):
    e = b2(tmp_path, line_off_after_min=120)
    activate(e, 'DP26M', T0 - 1)
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    sid = e.open_stops[3]
    e.idle_since = T0 + 3600                      # another group was still running for the first hour
    e._line_off_check(T0 + 150 * 60)
    assert stop(e, sid)[0] == 'fault'


def test_robot_cycle_counters_dropped_and_servo_pushers_counted(tmp_path):
    e = b2(tmp_path)
    cc = e.cycle_counters()
    assert 'robot_short_wagon_full' not in cc and 'kiln_pulse' not in cc
    assert cc.get('servo_pusher_short_bench_up') == 'Q41.4' and cc.get('servo_pusher_long_bench_up') == 'Q51.4'


def test_dropout_record_keeps_drive_status_and_push_age(tmp_path):
    e = b2(tmp_path, push_dropout=PUSH)
    e.drive_last_ok['1U112'] = (T0 - 0.6, {'sw': 0x0F37, 'running': 1, 'fault': 0, 'speed_hz': 31.5, 'current': 12})
    e.push_last = T0 - 4
    e._alarm_start(e.alarm_defs['DP26M'], T0)
    e.hist.flush()
    det = json.loads(e.hist.db.execute("SELECT details FROM alarms WHERE key='DP26M'").fetchone()[0])
    assert det['push_age_s'] == 4.0 and det['drive']['tag'] == '1U112'
    assert det['drive']['sw'] == 0x0F37 and det['drive']['age_s'] == 0.6 and det['others'] == []


def test_diag_export_has_dropouts_and_no_robot_signals(tmp_path):
    e = b2(tmp_path, push_dropout=PUSH)
    e.cfg['diag'] = {'export_skip': ['MD200', 'MD204', 'M551.1']}
    e.drive_last_ok['1U112'] = (T0 - 1, {'sw': 0x0F37, 'running': 1})
    e.push_last = None
    import time
    e._alarm_start(e.alarm_defs['DP26M'], time.time() - 100)
    e.hist.flush()
    z = zipfile.ZipFile(io.BytesIO(client(e).get('/api/diag/export?days=1').data))
    rows = z.read('dp_drops.csv').decode().splitlines()
    assert rows[0].startswith('start,end,key') and 'DP26M' in rows[1] and '1U112' in rows[1]
    sig = [ln for ln in z.read('about.txt').decode().splitlines() if ln.startswith('signals:')][0]
    names = {s.strip() for s in sig[8:].split(',')}
    assert 'M551.1' not in names and 'MD200' not in names and 'MD204' not in names
    assert 'I102.7' in names and 'Q105.4' in names and 'I1.6' in names
