"""Plant power events (several machines losing CPU / phase / supply together) and burner short cycling."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap  # noqa: E402
from core.engine import AlarmDef  # noqa: E402

T0 = 1_766_600_000.0


class Rec:
    def __init__(self):
        self.calls = []

    def alert(self, title, body, severity='critical', key=None):
        self.calls.append((title, body))

    def report(self, *a, **k):
        pass


def two(tmp_path):
    (tmp_path / 'a').mkdir()
    (tmp_path / 'b').mkdir()
    a = engine(tmp_path / 'a', 'B2/mouleuse')
    b = engine(tmp_path / 'b', 'B3/dechargeur')
    a.cfg.update(id='B2_MOUL', plc={'ip': '192.168.1.250'})
    b.cfg.update(id='B3_DECH', plc={'ip': '10.0.0.3'})
    a.notifier = Rec()
    b.notifier = Rec()
    for e in (a, b):
        e.explain_stop = lambda *x, **k: None
    return a, b


def test_two_machines_losing_cpu_is_one_power_event(tmp_path):
    a, b = two(tmp_path)
    ga = [g for g in a.groups() if g['n'] == 1][0]
    a._stop_begin(ga, T0 - 10, 'STOPPED')                  # stop recorded before the alarms
    a._alarm_start(a.alarm_defs['SYS_CPU'], T0)
    assert a.hist.kv_get('power_events') is None            # one machine alone: not a plant event
    b._alarm_start(b.alarm_defs['SYS_CPU'], T0 + 40)
    for e in (a, b):
        ev = e.hist.kv_get('power_events')
        assert len(ev) == 1 and set(ev[0]['machines']) == {'B2_MOUL', 'B3_DECH'}
    a.hist.flush()
    assert a.hist.db.execute('SELECT kind FROM stops').fetchone()[0] == 'power cut'
    gb = [g for g in b.groups() if g['n'] == 2][0]
    b._stop_begin(gb, T0 + 60, 'STOPPED')                  # stop starting just after: power cut too
    b.hist.flush()
    assert b.hist.db.execute('SELECT kind FROM stops').fetchone()[0] == 'power cut'
    msgs = [c for c in a.notifier.calls + b.notifier.calls if c[0] == 'Plant power event']
    assert len(msgs) == 1


def test_supply_alarm_counts_and_far_apart_does_not(tmp_path):
    a, b = two(tmp_path)
    d = AlarmDef('PLC1', 'plc', 'A001 24 V DC SITOP select supply missing', 'critical', '')
    a._alarm_start(d, T0)
    b._alarm_start(b.alarm_defs['SYS_CPU'], T0 + 900)       # 15 min later: not the same event
    assert a.hist.kv_get('power_events') is None and b.hist.kv_get('power_events') is None


def test_configured_alarm_key_counts(tmp_path):
    a, b = two(tmp_path)
    b.cfg['power'] = {'alarms': ['PLC407']}
    a._alarm_start(a.alarm_defs['SYS_CPU'], T0)
    b._alarm_start(b.alarm_defs['PLC407'], T0 + 5)
    assert len(b.hist.kv_get('power_events')) == 1


def test_report_lists_power_events(tmp_path):
    from core import report
    a, b = two(tmp_path)
    a._alarm_start(a.alarm_defs['SYS_CPU'], T0)
    b._alarm_start(b.alarm_defs['SYS_CPU'], T0 + 5)
    r = report.compute(a, T0 - 100, T0 + 100, breakdowns=False)
    assert len(r['power_events']) == 1
    assert 'Plant power events' in report.render_html(r, 'x')


def test_burner_short_cycling_flag(tmp_path):
    e = engine(tmp_path, 'DRY_B1')
    b = [x for x in e.health.burners if x.get('fire')][0]
    t = T0
    for i in range(22):
        e.health.update(Snap(t).bit(b['fire'], 0).build(t)); t += 60
        e.health.update(Snap(t).bit(b['fire'], 1).build(t)); t += 60
    assert f'HSHORT:{b["key"]}' in e.health.flags and f'HSHORT:{b["key"]}' in e.alarm_defs
