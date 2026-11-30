"""Engine movement supervision: confirmation gate, learned movements file, edge cases of the timing."""
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core import addr as A  # noqa: E402
from core.engine import Engine  # noqa: E402
from core.historian import Historian  # noqa: E402
from core.logic import LogicModel  # noqa: E402
from core.movements import load_learned, merge, save_learned  # noqa: E402

B3 = ROOT / 'app' / 'machines' / 'B3' / 'dechargeur'


class NullNotifier:
    def alert(self, *a, **k):
        pass

    def report(self, *a, **k):
        pass


def movement(index=900, confirmed=True, q='Q200.0', i='I200.0', timeout=5.0):
    return {'index': index, 'title': 'test move', 'name': 'test move', 'area': 'Zone 1', 'bench': 'Zone 1',
            'Q_UP': {'addr': q, 'alt': [], 'neg': False, 'name': 'q'}, 'I_UP': {'addr': i, 'alt': [], 'neg': False, 'name': 'i'},
            'Q_DN': None, 'I_DN': None, 'err_up': None, 'err_dn': None, 'sp_word': None, 'cnt_word': None,
            'timeout_s': timeout, 'timeout_src': 'test', 'source': 'name' if confirmed else 'learned',
            'confirmed': confirmed, 'plc_timeout_disabled': False}


def make_engine(tmp_path, moves, learned=None):
    d = tmp_path / 'm'
    shutil.copytree(B3, d)
    mj = json.loads((d / 'machine.json').read_text(encoding='utf-8'))
    mj['cylinders'] = moves
    (d / 'machine.json').write_text(json.dumps(mj), encoding='utf-8')
    var = tmp_path / 'var'
    var.mkdir()
    if learned:
        save_learned(var, 'T', learned)
    cfg = {'plc': {}, 'id': 'T', 'var_dir': str(var)}
    return Engine(cfg, LogicModel(d), None, Historian(var / 't.db'), NullNotifier())


def snap(ts, bits):
    s = A.Snapshot(ts)
    s.put('I', None, 200, bytes([bits.get('I200.0', 0)]))
    s.put('Q', None, 200, bytes([bits.get('Q200.0', 0)]))
    return s


def run(eng, seq):
    """seq: list of (t, {addr: v}); feeds the cylinder logic and the alarm evaluation."""
    prev = None
    for t, bits in seq:
        s = snap(t, bits) if bits is not None else A.Snapshot(t)
        if prev is not None:
            for c in eng.M['cylinders']:
                eng._cylinder(c, s, prev, t)
        eng._alarms(s)
        prev = s


def cyl_rows(eng):
    eng.hist.flush()
    return eng.hist.db.execute('SELECT travel FROM cyl').fetchall()


def test_merge_skips_already_watched_valve():
    out = merge([movement(0)], [dict(movement(5, confirmed=True), source='learned'),
                                dict(movement(6, q='Q201.0', i='I201.0'), source='learned')])
    assert [c['Q_UP']['addr'] for c in out] == ['Q200.0', 'Q201.0']
    assert out[1]['index'] == 1


def test_confirmed_learned_pair_replaces_unconfirmed_entry():
    out = merge([movement(0, confirmed=False)], [dict(movement(7, i='I201.0'), source='learned')])
    assert len(out) == 1 and out[0]['I_UP']['addr'] == 'I201.0' and out[0]['confirmed'] is True


def test_learned_file_round_trip(tmp_path):
    save_learned(tmp_path, 'B3_DECH', [movement(1)])
    assert load_learned(tmp_path, 'B3_DECH')[0]['Q_UP']['addr'] == 'Q200.0'
    assert load_learned(tmp_path, 'OTHER') == []


def test_engine_merges_learned_movements_at_start(tmp_path):
    eng = make_engine(tmp_path, [], learned=[dict(movement(0), source='learned')])
    assert [c['Q_UP']['addr'] for c in eng.M['cylinders']] == ['Q200.0']


def test_unconfirmed_movement_never_alarms(tmp_path):
    eng = make_engine(tmp_path, [movement(confirmed=False)])
    run(eng, [(0, {}), (1, {'Q200.0': 1}), (20, {'Q200.0': 1}), (40, {'Q200.0': 1})])
    assert not [k for k in eng.active if k.startswith('CYL')]


def test_confirmed_movement_alarms_when_sensor_never_comes(tmp_path):
    eng = make_engine(tmp_path, [movement(confirmed=True)])
    run(eng, [(0, {}), (1, {'Q200.0': 1}), (20, {'Q200.0': 1}), (40, {'Q200.0': 1})])
    assert [k for k in eng.active if k.startswith('CYL')]


def test_long_hold_gives_one_travel(tmp_path):
    eng = make_engine(tmp_path, [movement()])
    seq = [(0, {}), (1, {'Q200.0': 1}), (1.5, {'Q200.0': 1}), (2.2, {'Q200.0': 1, 'I200.0': 1})]
    seq += [(3 + k, {'Q200.0': 1, 'I200.0': 1}) for k in range(60)]
    run(eng, seq)
    rows = cyl_rows(eng)
    assert len(rows) == 1 and 0.5 < rows[0][0] < 2.0
    assert not [k for k in eng.active if k.startswith('CYL')]


def test_sensor_already_reached_gives_no_zero_travel(tmp_path):
    eng = make_engine(tmp_path, [movement()])
    run(eng, [(0, {'I200.0': 1}), (1, {'Q200.0': 1, 'I200.0': 1}), (2, {'Q200.0': 1, 'I200.0': 1})])
    assert all(r[0] > 0.05 for r in cyl_rows(eng))


def test_plc_offline_gives_no_timeout(tmp_path):
    eng = make_engine(tmp_path, [movement()])
    run(eng, [(0, {}), (1, {'Q200.0': 1}), (2, None), (30, None), (60, None)])
    assert not [k for k in eng.active if k.startswith('CYL')]
