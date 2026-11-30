"""B3: pillar position on the wagon read from the PLC code DB190.DBW30, correctable, and kept across the PLC's daily reset."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_engine_movements import make_engine  # noqa: E402
from core import addr as A  # noqa: E402
from core.engine import Engine  # noqa: E402
from core.historian import Historian  # noqa: E402
from core.logic import LogicModel  # noqa: E402

T = 1_764_400_000.0


def snap(code, t=T):
    s = A.Snapshot(t)
    s.put('DB', 190, 30, int(code).to_bytes(2, 'big'))
    return s


def done(p, code):
    s = snap(code)
    p._track_wagon_code(s)
    return p.wagon_done(s)[0]


def test_plain_plc_value(tmp_path):
    p = make_engine(tmp_path, []).pillars
    assert done(p, 41) == 1


def test_operator_correction(tmp_path):
    p = make_engine(tmp_path, []).pillars
    p.eng.snap = snap(41)
    p._track_wagon_code(p.eng.snap)
    p.set_wagon_position(1, 'op')                  # really the 1st pillar is being filled → 0 on the wagon
    assert done(p, 41) == 0
    assert done(p, 50) == 2                        # PLC: +2 pillars and roll-over → still corrected


def test_daily_reset_carried_over(tmp_path):
    p = make_engine(tmp_path, []).pillars
    assert done(p, 41) == 1
    assert done(p, 0) == 1                         # start of the day: PLC sets the counter to 0, 1 pillar is still there
    assert done(p, 2) == 0                         # next push: 1 + 2 = 3 → new wagon


def test_correction_kept_after_restart(tmp_path):
    e = make_engine(tmp_path, [])
    p = e.pillars
    p.eng.snap = snap(41)
    p._track_wagon_code(p.eng.snap)
    p.set_wagon_position(3, 'op')
    e.hist.flush()
    e2 = Engine(e.cfg, LogicModel(tmp_path / 'm'), None, Historian(tmp_path / 'var' / 't.db'), e.notifier)
    assert done(e2.pillars, 41) == 2


def test_b3_reports_settable(tmp_path):
    e = make_engine(tmp_path, [])
    e.snap = snap(41)
    w = e.pillars.current(e.snap).get('wagon')
    assert w and w['settable'] is True
