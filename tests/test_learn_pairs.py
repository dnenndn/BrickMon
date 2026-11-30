"""Learning valve → sensor pairs from logged bit changes."""
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core.insights import learn_pairs  # noqa: E402

OUTS = {'Q1.0', 'Q1.1', 'Q1.2', 'Q1.3'}
INS = {'I2.0', 'I2.1', 'I2.2', 'I2.3'}


def cycle_events(valve, sensor, n, delay, t0=0.0, step=20.0):
    ev = []
    for k in range(n):
        t = t0 + k * step
        ev += [(t, valve, 1), (t + delay(k), sensor, 1), (t + 10, valve, 0), (t + 10.5, sensor, 0)]
    return ev


def test_consistent_pair_is_proposed():
    ev = cycle_events('Q1.0', 'I2.0', 30, lambda k: 0.8 + 0.4 * (k % 5) / 4)
    [p] = learn_pairs(sorted(ev), OUTS, INS, watched=set())
    assert (p['valve'], p['sensor'], p['n']) == ('Q1.0', 'I2.0', 30)
    assert 0.8 <= p['median_s'] <= 1.2 and p['share'] >= 0.8


def test_random_follower_is_not_proposed():
    rnd = random.Random(1)
    ev = []
    for k in range(30):
        t = k * 20.0
        ev += [(t, 'Q1.1', 1), (t + rnd.uniform(0.2, 3), rnd.choice(sorted(INS)), 1), (t + 10, 'Q1.1', 0)]
    assert learn_pairs(sorted(ev), OUTS, INS, watched=set()) == []


def test_too_few_cycles_is_not_proposed():
    ev = cycle_events('Q1.2', 'I2.2', 10, lambda k: 1.0)
    assert learn_pairs(sorted(ev), OUTS, INS, watched=set()) == []


def test_already_watched_valve_is_not_proposed():
    ev = cycle_events('Q1.3', 'I2.3', 30, lambda k: 1.0)
    assert learn_pairs(sorted(ev), OUTS, INS, watched={'Q1.3'}) == []


def test_sensor_later_than_max_delay_is_ignored():
    ev = cycle_events('Q1.0', 'I2.0', 30, lambda k: 16.0, step=40.0)
    assert learn_pairs(sorted(ev), OUTS, INS, watched=set()) == []
