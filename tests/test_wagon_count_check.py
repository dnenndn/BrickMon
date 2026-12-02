"""Wagon counts that survive a BrickMon restart (B3: catch up from the PLC day counter) and a second, independent
count of pusher strokes from the forward limit switch (all modes, manual pushes included)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from core.engine import Engine  # noqa: E402
from core.historian import Historian  # noqa: E402
from core.logic import LogicModel  # noqa: E402
from test_dryer import Snap, NullNotifier, T0  # noqa: E402

MACH = ROOT / 'app' / 'machines'


def mk(tmp_path, mid, rel, extra=None):
    var = tmp_path / 'var'
    var.mkdir(exist_ok=True)
    cfg = {'plc': {}, 'id': mid, 'var_dir': str(var), 'name': mid, **(extra or {})}
    return Engine(cfg, LogicModel(MACH / rel), None, Historian(var / f'{mid}.db'), NullNotifier())


def rows(e, item):
    e.hist.flush()
    return e.hist.db.execute('SELECT n, format FROM production WHERE item=? ORDER BY ts', (item,)).fetchall()


def coded(e):
    return next(c for c in e.prod_counters() if c['kind'] == 'coded' and c.get('part') == 'wagons')


def test_b3_wagons_made_while_brickmon_was_off_are_counted_at_restart(tmp_path):
    e = mk(tmp_path, 'B3_DECH', 'B3/dechargeur')
    ad = coded(e)['addr']
    s = Snap(T0).word(ad, 41)
    e._production(s.build(T0), None)
    s.word(ad, 51)
    e._production(s.build(T0 + 600), s.build(T0))          # one wagon live
    e.hist.save_counters(dict(e.counters))
    e2 = Engine(e.cfg, e.model, None, e.hist, NullNotifier())   # restart; PLC went on to 4 wagons later (81)
    s.word(ad, 81)
    e2._production(s.build(T0 + 7200), None)
    r = rows(e2, 'wagons')
    assert [n for n, _ in r] == [1, 3] and r[1][1] == 'catch-up'


def test_b3_day_reset_while_off_counts_only_the_new_day(tmp_path):
    e = mk(tmp_path, 'B3_DECH', 'B3/dechargeur')
    ad = coded(e)['addr']
    s = Snap(T0).word(ad, 151)
    e._production(s.build(T0), None)
    e.hist.save_counters(dict(e.counters))
    e2 = Engine(e.cfg, e.model, None, e.hist, NullNotifier())
    s.word(ad, 22)                                           # new day: 2 wagons since the PLC reset
    e2._production(s.build(T0 + 3600 * 5), None)
    assert [n for n, _ in rows(e2, 'wagons')] == [2]


def test_pusher_strokes_from_the_forward_limit_switch(tmp_path):
    e = mk(tmp_path, 'B2_DECH', 'B2/dechargeur', {'production': {'check_counters': [
        {'key': 'strokes', 'label': 'Pusher strokes (forward limit switch, all modes)', 'kind': 'edge', 'addr': 'I1.5'}]}})
    s = Snap(T0).bit('I1.5', 0)
    prev = s.build(T0)
    for i in range(1, 7):
        s.bit('I1.5', i % 2)
        cur = s.build(T0 + i)
        e._production(cur, prev)
        prev = cur
    assert sum(n for n, _ in rows(e, 'strokes')) == 3
    assert any(c['key'] == 'strokes' and c.get('check') for c in e.prod_counters())
