"""B2 Mouleuse: one line stop recorded once, night shutdown = line off, short extruder runs, clay-prep resets,
energy card hidden while the meter sends no pulses, analog trends in the diagnostic export."""
import io
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap  # noqa: E402
from test_web_speed import client  # noqa: E402

T0 = 1_766_600_000.0


def moul(tmp_path, **bd):
    e = engine(tmp_path, 'B2/mouleuse')
    e.cfg['breakdowns'] = dict(bd)
    e.explain_stop = lambda *a, **k: None
    return e


def grp(e, n):
    return [g for g in e.groups() if g['n'] == n][0]


def row(e, sid):
    e.hist.flush()
    return e.hist.db.execute('SELECT kind, cause_key, cause_text FROM stops WHERE id=?', (sid,)).fetchone()


FOLLOW = {'lead': 1, 'groups': [2, 4], 'window_s': 60}


def test_degasser_stopping_with_the_line_follows_it(tmp_path):
    e = moul(tmp_path, follow=FOLLOW)
    e._stop_begin(grp(e, 1), T0, 'STOPPED')
    e._stop_begin(grp(e, 2), T0 + 5, 'STOPPED')
    k, _, txt = row(e, e.open_stops[2])
    assert k == 'follows' and 'Extrusion line' in txt
    assert row(e, e.open_stops[1])[0] != 'follows'


def test_vacuum_pump_stopping_first_is_marked_when_the_line_stops(tmp_path):
    e = moul(tmp_path, follow=FOLLOW)
    e._stop_begin(grp(e, 4), T0, 'STOPPED')
    e._stop_begin(grp(e, 1), T0 + 20, 'STOPPED')
    assert row(e, e.open_stops[4])[0] == 'follows'


def test_degasser_stopping_alone_is_its_own_stop(tmp_path):
    e = moul(tmp_path, follow=FOLLOW)
    e._stop_begin(grp(e, 2), T0, 'STOPPED')
    assert row(e, e.open_stops[2])[0] != 'follows'
    e._stop_begin(grp(e, 1), T0 + 200, 'STOPPED')       # too late to be the same stop
    assert row(e, e.open_stops[2])[0] != 'follows'


def test_report_leaves_follow_stops_out_of_the_counts(tmp_path):
    from core import report
    e = moul(tmp_path, follow=FOLLOW)
    for g, k in ((1, 'operator/no alarm'), (2, 'follows'), (4, 'follows')):
        e.hist.execute('INSERT INTO stops(grp,start,end,kind,cause_key,cause_text) VALUES(?,?,?,?,?,?)',
                       (g, T0, T0 + 300, k, '', 'x' if k != 'follows' else 'Stopped with the line'))
    e.hist.flush()
    r = report.compute(e, T0 - 10, T0 + 1000, breakdowns=False)
    assert sum(p['n'] for p in r['pareto']) == 1
    assert [g['stops'] for g in r['groups'] if g['n'] == 2] == [0]


def test_night_shutdown_with_clay_prep_alarm_is_line_off(tmp_path):
    e = moul(tmp_path, line_off_after_min=120, line_off_causes=r'^(DP\d+M|PN\d+|PLC9)$')
    e.active['PLC9'] = {'id': 0, 'start': T0 - 2, 'def': e.alarm_defs['PLC9']}
    e._stop_begin(grp(e, 3), T0, 'STOPPED')
    sid = e.open_stops[3]
    assert row(e, sid)[:2] == ('fault', 'PLC9')
    e.idle_since = T0
    e._line_off_check(T0 + 121 * 60)
    assert row(e, sid)[0] == 'line off'


def test_short_extruder_runs_counted(tmp_path):
    e = moul(tmp_path)
    e.cfg['short_runs'] = {'extruder_short_runs': {'addr': 'Q9.2', 'max_s': 120}}
    seq = [(T0, 0), (T0 + 1, 1), (T0 + 60, 0), (T0 + 100, 1), (T0 + 400, 0)]
    prev = None
    for t, v in seq:
        s = Snap(t).bit('Q9.2', v).build(t)
        if prev is not None:
            e._short_runs(s, prev)
        prev = s
    assert e.counters['cyc:extruder_short_runs'] == 1
    assert 'extruder_short_runs' in e.counter_names()


def test_clay_prep_alarm_resets_counted(tmp_path):
    e = moul(tmp_path)
    assert e.cycle_counters().get('clay_prep_alarm_reset') == 'Q124.2'


def test_energy_hidden(tmp_path):
    e = engine(tmp_path, 'B2/mouleuse')
    e2 = type(e)(dict(e.cfg, energy={'hidden': True}), e.model, None, e.hist, e.notifier)
    assert e2.M.get('energy') is None and e2.energy_hidden
    j = client(e2).get('/api/overview').get_json()
    assert j['energy_hidden'] is True


def test_diag_export_has_the_analog_trends(tmp_path):
    e = moul(tmp_path)
    now = time.time()
    e.hist.trend(now - 50, 'aspi.current', 41.5)
    e.hist.trend(now - 40, 'extruder.g01_load', 77.0)
    e.hist.flush()
    z = zipfile.ZipFile(io.BytesIO(client(e).get('/api/diag/export?days=1').data))
    tr = z.read('trend.csv').decode()
    assert 'aspi.current,41.5' in tr and 'extruder.g01_load,77.0' in tr
