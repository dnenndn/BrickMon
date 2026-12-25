"""COSMEC: stops shorter than min_stop_s are micro-stops (counted per zone, not listed as stops), an emergency-stop
circuit of zone N stops only zone N, and stored short stops are moved to micro-stops by fix_history."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine  # noqa: E402

T0 = 1_766_600_000.0


def cos(tmp_path, **bd):
    e = engine(tmp_path, 'COSMEC')
    e.cfg['breakdowns'] = dict(bd)
    e.explain_stop = lambda *a, **k: None
    return e


def grp(e, n):
    return [g for g in e.groups() if g['n'] == n][0]


def test_short_stop_becomes_a_micro_stop(tmp_path):
    e = cos(tmp_path, min_stop_s=30)
    e._stop_begin(grp(e, 4), T0, 'STOPPED')
    e._stop_end(4, T0 + 3)
    e._stop_begin(grp(e, 4), T0 + 100, 'STOPPED')
    e._stop_end(4, T0 + 200)
    e.hist.flush()
    assert [r[0] for r in e.hist.db.execute('SELECT end - start FROM stops')] == [100]
    assert e.hist.db.execute('SELECT grp, dur FROM micro_stops').fetchall() == [(4, 3.0)]


def test_report_counts_micro_stops_per_zone(tmp_path):
    from core import report
    e = cos(tmp_path, min_stop_s=30)
    for i in range(5):
        e._stop_begin(grp(e, 3), T0 + i * 60, 'STOPPED')
        e._stop_end(3, T0 + i * 60 + 4)
    r = report.compute(e, T0 - 10, T0 + 1000, breakdowns=False)
    g3 = [g for g in r['groups'] if g['n'] == 3][0]
    assert g3['micro_stops'] == 5 and g3['micro_s'] == 20 and g3['stops'] == 0
    assert 'Micro-stops' in report.render_html(r, 'x')


def test_zone_emergency_stop_only_stops_its_zone(tmp_path):
    e = cos(tmp_path)
    d = e.alarm_defs['PWRI5.4']
    assert d.op_groups == (10,)
    e.active['PWRI5.4'] = {'id': 0, 'start': T0 - 1, 'def': d}
    e._stop_begin(grp(e, 4), T0, 'STOPPED')
    e.hist.flush()
    assert e.hist.db.execute('SELECT cause_key FROM stops').fetchone()[0] != 'PWRI5.4'


def test_fix_history_moves_short_stops(tmp_path):
    from core.reclass import reclassify
    e = cos(tmp_path, min_stop_s=30)
    for d in (3, 10, 200):
        e.hist.execute('INSERT INTO stops(grp,start,end,kind,cause_key,cause_text) VALUES(4,?,?,?,?,?)',
                       (T0, T0 + d, 'fault', 'PWRI5.4', 'x'))
    e.hist.flush()
    r = reclassify(e, apply=True)
    assert r['micro'] == 2
    assert e.hist.db.execute('SELECT COUNT(*) FROM stops').fetchone()[0] == 1
    assert e.hist.db.execute('SELECT COUNT(*) FROM micro_stops').fetchone()[0] == 2
