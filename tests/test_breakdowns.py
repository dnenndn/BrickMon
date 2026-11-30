"""Breakdown explanation: text built only from recorded facts."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core import breakdowns as B  # noqa: E402
from core.historian import Historian  # noqa: E402

NOW = 1_764_400_000.0
MOVE = {'name': 'Z4 PINZA 3', 'dir': 'UP', 'valve': 'Q81.2', 'sensor': 'I80.2', 'elapsed': 6.0, 'baseline': 1.5,
        'limit': 8.0, 'timed_out': False}


def stop(**k):
    s = {'id': 1, 'grp': 4, 'start': NOW - 720, 'end': None, 'kind': 'fault', 'cause_key': 'CYL11UP',
         'cause_text': 'Cylinder 11 UP'}
    s.update(k)
    return s


def facts(**k):
    f = {'machine': 'B3 › Déchargeur', 'group': 'Zone 4 – gripper', 'movement': None, 'first_out': [],
         'history': {'n': 1, 'min': 0}, 'also': []}
    f.update(k)
    return f


def test_movement_text():
    e = B.explain(stop(), facts(movement=MOVE, history={'n': 4, 'min': 38}), NOW)
    assert e['cause_type'] == 'movement'
    for s in ('Z4 PINZA 3', 'I80.2', '6.0 s', 'normal 1.5 s', 'limit 8 s', '4× in 7 days', '38 min', '12 min so far'):
        assert s in e['text'], s
    assert 'air pressure' in e['check'][0]
    assert any('Q81.2' in c for c in e['check'])
    assert e['fault'] is True


def test_alarm_text_with_first_out():
    e = B.explain(stop(cause_key='ALL.042', cause_text='Thermal fan zone 2'), facts(first_out=['I12.3 Thermal M201']), NOW)
    assert e['cause_type'] == 'plc_alarm'
    assert 'Thermal fan zone 2' in e['text'] and 'I12.3 Thermal M201' in e['text']


def test_no_alarm_no_history_no_movement():
    e = B.explain(stop(kind='operator/no alarm', cause_key='', cause_text=''), facts(), NOW)
    assert e['text']
    assert 'First time in 7 days' in e['text']
    assert e['fault'] is False


def test_cause_type_mapping():
    assert B.cause_type('DRV3', 'fault', None) == 'drive'
    assert B.cause_type('DP5', 'fault', None) == 'bus'
    assert B.cause_type('PWR1', 'fault', None) == 'supply'
    assert B.cause_type('CYL4UP', 'fault', None) == 'movement'
    assert B.cause_type('', 'manual', None) == 'manual'


def test_advice_override():
    e = B.explain(stop(), facts(movement=MOVE), NOW, advice={'movement': ['Check X']})
    assert e['check'][0] == 'Check X'
    assert any('Q81.2' in c for c in e['check'][1:])
    assert not any('air pressure' in c for c in e['check'])


def test_history_counts(tmp_path):
    h = Historian(tmp_path / 'h.db')
    for st, en, k in ((NOW - 3000, NOW - 2400, 'CYL1UP'), (NOW - 2000, NOW - 1880, 'CYL1UP'),
                      (NOW - 600, None, 'CYL1UP'), (NOW - 500, NOW - 100, 'DRV1')):
        h.execute('INSERT INTO stops(grp,start,end,kind,cause_key,cause_text) VALUES(?,?,?,?,?,?)', (1, st, en, 'fault', k, ''))
    h.flush()
    r = B.history(h.db, 'CYL1UP', '', NOW, 7)
    assert r['n'] == 3
    assert r['min'] == round((600 + 120 + 600) / 60, 1)


def test_group_for_report_sorted():
    a = dict(B.explain(stop(end=NOW - 420), facts(movement=MOVE), NOW), dur=300)
    b = dict(B.explain(stop(cause_key='DRV1', cause_text='Drive fault'), facts(), NOW), dur=1800)
    c = dict(b, dur=60)
    g = B.group_for_report([a, b, c])
    assert g[0]['key'] == 'DRV1' and g[0]['min'] == 31.0 and g[0]['n'] == 2
    assert g[0]['longest']['dur'] == 1800
    assert g[1]['min'] == 5.0


def test_movement_without_elapsed_time():
    mv = dict(MOVE, elapsed=None, baseline=None, timed_out=True)
    e = B.explain(stop(), facts(movement=mv), NOW)
    assert 'did not reach its end sensor I80.2' in e['text'] and 'BrickMon time-out' in e['text']
    assert 'None' not in e['text']


def test_plc_alarm_check_names_alarm_bit_and_condition():
    e = B.explain(stop(cause_key='PLC145', cause_text='A145 Encoder station absent'),
                  facts(alarm={'addr': 'M418.0', 'hint': 'set when I30.2 encoder OK = 0'}), NOW)
    assert any('M418.0' in c and 'I30.2 encoder OK = 0' in c for c in e['check'])
    assert not any('first signal' in c for c in e['check'])      # no first signal recorded → no line about it


def test_short_stop_duration_in_seconds():
    e = B.explain(stop(start=NOW - 100, end=NOW - 78), facts(), NOW)
    assert 'lasted 22 s' in e['text']
