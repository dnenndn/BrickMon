"""Wagon sensor study (B2 / B3 Déchargeur): record the candidate car sensors at every push, find the one that changes
once per car, and – once chosen in config.toml – put the pile position back to pile 1 on every new car (B2) or warn
when the PLC position disagrees (B3)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_wagon_count_check import mk  # noqa: E402
from test_dryer import Snap, T0  # noqa: E402

B2L, B2T, B2D = 'DB500.DBW108', 'DB990.DBW302', 'M6.2'


class Feeder:
    """Feeds the pillar tracker poll by poll; `sensors` keeps the input bits as they are now."""
    def __init__(self, e, layers, target, done, t=T0):
        self.e, self.L, self.T, self.D, self.t = e, layers, target, done, t
        self.s = Snap(t).word(target, 10)
        self.sensors = {}

    def poll(self, layer=None, done=0):
        self.t += 5
        if layer is not None:
            self.s.word(self.L, layer)
        self.s.bit(self.D, done)
        for a, v in self.sensors.items():
            self.s.bit(a, v)
        self.e.pillars.update(self.s.build(self.t))

    def pile(self):
        for L in range(1, 11):
            self.poll(L)
        self.poll(10, 1)          # pushed
        self.poll(0, 0)


def b2(tmp_path, ws=None):
    return mk(tmp_path, 'B2_DECH', 'B2/dechargeur', {'wagon_sensor': ws} if ws else None)


def test_b2_watch_list_comes_from_the_machine_profile(tmp_path):
    e = b2(tmp_path)
    addrs = [w['addr'] for w in e.pillars.ws.watch]
    assert addrs[:2] == ['I1.6', 'I1.7']


def test_sensor_changing_once_per_car_is_found(tmp_path):
    e = b2(tmp_path)
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.7': 1, 'I1.6': 0}
    f.poll(0)
    for n in range(1, 13):
        f.pile()
        if n % 3 == 0:                       # the car is full and moves on: the sensor drops and comes back
            f.sensors['I1.7'] = 0
            f.poll(0)
            f.sensors['I1.7'] = 1
            f.poll(0)
    e.hist.flush()
    r = e.pillars.ws.study(T0, f.t + 1)
    assert r['pushes'] == 12 and r['piles'] == 12
    s17 = next(x for x in r['signals'] if x['addr'] == 'I1.7')
    rise = s17['edges']['rise']
    assert rise['n'] == 4 and rise['every_piles'] == 3 and rise['match_pct'] == 100
    assert s17['verdict'] == 'candidate' and s17['best_edge'] == 'rise'
    s16 = next(x for x in r['signals'] if x['addr'] == 'I1.6')
    assert s16['verdict'] == 'no change'


def test_sensor_that_follows_every_push_is_not_a_car_marker(tmp_path):
    e = b2(tmp_path)
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.7': 0}
    f.poll(0)
    for _ in range(9):
        f.pile()
        f.sensors['I1.7'] = 1
        f.poll(0)
        f.sensors['I1.7'] = 0
        f.poll(0)
    e.hist.flush()
    s17 = next(x for x in e.pillars.ws.study(T0, f.t + 1)['signals'] if x['addr'] == 'I1.7')
    assert s17['edges']['rise']['every_piles'] == 1
    assert s17['verdict'] == 'not once per car'


def test_b2_auto_sets_pile_1_on_a_new_car(tmp_path):
    e = b2(tmp_path, {'auto': {'addr': 'I1.7', 'edge': 'rise', 'slot': 1}})
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.7': 1}
    f.poll(0)
    f.pile()                                 # BrickMon's count: 1 pile on the wagon …
    assert e.pillars.wagon_done()[0] == 1
    f.sensors['I1.7'] = 0                    # … but a new car arrives
    f.poll(0)
    f.sensors['I1.7'] = 1
    f.poll(0)
    assert e.pillars.wagon_done()[0] == 0    # next pile is pile 1
    e.hist.flush()
    a = e.hist.db.execute("SELECT value || ' ' || note FROM audit WHERE action='wagon position'").fetchall()
    assert any('sensor I1.7' in (x[0] or '') for x in a)


def test_b2_auto_off_by_default(tmp_path):
    e = b2(tmp_path)
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.7': 1}
    f.poll(0)
    f.pile()
    f.sensors['I1.7'] = 0
    f.poll(0)
    f.sensors['I1.7'] = 1
    f.poll(0)
    assert e.pillars.wagon_done()[0] == 1


def test_b3_warns_when_plc_position_disagrees_with_the_sensor(tmp_path):
    e = mk(tmp_path, 'B3_DECH', 'B3/dechargeur', {'wagon_sensor': {'auto': {'addr': 'I5.0', 'edge': 'rise', 'slot': 1}}})
    s = Snap(T0).word('DB190.DBW30', 41).word('DB41.DBW140', 10)      # PLC: 1 pile already on the car
    e.pillars.update(s.build(T0))
    s.bit('I5.0', 1)
    e.pillars.update(s.build(T0 + 5))                                 # new car: should be 0 on the car
    assert 'WAGON_SENSOR_MISMATCH' in e.active
    assert e.pillars.wagon_done(s.build(T0 + 5))[0] == 1              # not corrected unless correct = true


def test_b3_correct_true_fixes_the_offset(tmp_path):
    e = mk(tmp_path, 'B3_DECH', 'B3/dechargeur',
           {'wagon_sensor': {'auto': {'addr': 'I5.0', 'edge': 'rise', 'slot': 1, 'correct': True}}})
    s = Snap(T0).word('DB190.DBW30', 41).word('DB41.DBW140', 10)
    e.pillars.update(s.build(T0))
    s.bit('I5.0', 1)
    e.pillars.update(s.build(T0 + 5))
    assert e.pillars.wagon_done(s.build(T0 + 5))[0] == 0


def test_b3_watch_list(tmp_path):
    e = mk(tmp_path, 'B3_DECH', 'B3/dechargeur')
    addrs = [w['addr'] for w in e.pillars.ws.watch]
    for a in ('I5.0', 'I6.4', 'I4.4', 'I4.7', 'I4.0', 'I4.2', 'Q3.1', 'Q3.2'):
        assert a in addrs


def test_b3_pairs_give_2_and_4_piles_between_cars_average_3(tmp_path):
    e = mk(tmp_path, 'B3_DECH', 'B3/dechargeur')
    f = Feeder(e, 'DB40.DBW260', 'DB41.DBW140', 'M410.3')
    f.sensors = {'I5.0': 1}
    f.poll(0)
    for k in range(1, 13):
        f.pile()
        if (2 * k) // 3 != (2 * (k - 1)) // 3:      # a car got full during this pair
            f.sensors['I5.0'] = 0
            f.poll(0)
            f.sensors['I5.0'] = 1
            f.poll(0)
    e.hist.flush()
    s = next(x for x in e.pillars.ws.study(T0, f.t + 1)['signals'] if x['addr'] == 'I5.0')
    assert abs(s['edges']['rise']['every_piles'] - 3) <= 0.2
    assert s['verdict'] == 'candidate'


def _stroke(f, full=True, fwd_polls=1):
    """Pusher leaves the back end (I1.4 off), reaches the front end (I1.5) if full, comes back."""
    f.sensors['I1.4'] = 0
    f.poll(0)
    for _ in range(fwd_polls - 1):
        f.poll(0)
    if full:
        f.sensors['I1.5'] = 1
        f.poll(0, 1)                 # the push (M6.2) with the front end
        f.sensors['I1.5'] = 0
        f.poll(0)
    f.sensors['I1.4'] = 1
    f.poll(0)


def test_partial_pusher_stroke_once_per_car_is_found(tmp_path):
    e = b2(tmp_path)
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.4': 1, 'I1.5': 0}
    f.poll(0)
    for n in range(1, 13):
        for L in range(1, 11):
            f.poll(L)
        _stroke(f)
        if n % 3 == 0:
            _stroke(f, full=False)   # extra short stroke when the car changes
    e.hist.flush()
    r = e.pillars.ws.study(T0, f.t + 1)
    st = r['strokes']
    assert st['full'] == 12 and st['partial'] == 4
    v = next(x for x in r['signals'] if x['addr'] == 'partial stroke')
    assert v['verdict'] == 'candidate'
    assert len(st['recent']) == 16 and st['recent'][-1]['full'] is False


def test_long_pusher_stroke_once_per_car_is_found(tmp_path):
    e = b2(tmp_path)
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.4': 1, 'I1.5': 0}
    f.poll(0)
    for n in range(1, 13):
        for L in range(1, 11):
            f.poll(L)
        _stroke(f, fwd_polls=3 if n % 3 == 1 else 1)   # first pile on a new car: longer stroke
    e.hist.flush()
    r = e.pillars.ws.study(T0, f.t + 1)
    v = next(x for x in r['signals'] if x['addr'] == 'long stroke')
    assert v['verdict'] == 'candidate'


def test_study_shows_current_state(tmp_path):
    e = b2(tmp_path)
    f = Feeder(e, B2L, B2T, B2D)
    f.sensors = {'I1.6': 1, 'I1.7': 0}
    f.poll(0)
    r = e.pillars.ws.study(T0, f.t + 1)
    s = {x['addr']: x for x in r['signals']}
    assert s['I1.6']['now'] == 1 and s['I1.7']['now'] == 0


def test_b2_watches_the_kiln_movement_link(tmp_path):
    """M204.4 'WAGON IN LINE 6' comes from the kiln movement PLC by MPI global data (MW204); MB200-203 unknown bits."""
    e = b2(tmp_path)
    w = {x['addr']: x for x in e.pillars.ws.watch}
    for a in ('M204.4', 'M204.3', 'M207.1', 'M207.2', 'M96.2', 'M96.3', 'I22.1', 'I22.2'):
        assert a in w and not w[a].get('optional')
    assert w['M200.0'].get('optional') and w['M203.7'].get('optional')
    assert 'M204.0' not in w                  # life bit, toggles every PLC scan
    f = Feeder(e, B2L, B2T, B2D)
    f.poll(0)
    s = {x['addr']: x for x in e.pillars.ws.study(T0, f.t + 1)['signals']}
    assert s['M200.0']['optional'] is True
