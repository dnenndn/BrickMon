"""Four1 kiln: read plan, fans, pushes, burner stages/pulses, probes outside limits, gas per kiln car."""
import json
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core import addr as A  # noqa: E402
from core.engine import Engine  # noqa: E402
from core.historian import Historian  # noqa: E402
from core.logic import LogicModel  # noqa: E402

FOUR1 = ROOT / 'app' / 'machines' / 'FOUR1'
T0 = 1_764_400_000.0


class NullNotifier:
    def alert(self, *a, **k):
        pass

    def report(self, *a, **k):
        pass


def engine(tmp_path):
    var = tmp_path / 'var'
    var.mkdir()
    return Engine({'plc': {}, 'id': 'FOUR1', 'var_dir': str(var), 'name': 'Four 1'}, LogicModel(FOUR1), None,
                  Historian(var / 'k.db'), NullNotifier())


class Snap:
    """Builds a snapshot with whole DBs (zeros) and helpers to set bits, words and reals."""

    def __init__(self, ts):
        self.dbs = {}
        self.ts = ts

    def _b(self, db, n=800):
        return self.dbs.setdefault(db, bytearray(n))

    def bit(self, ad, v=1):
        a = A.parse(ad)
        b = self._b(a.db)
        b[a.byte] = (b[a.byte] | (1 << a.bit)) if v else (b[a.byte] & ~(1 << a.bit))
        return self

    def word(self, ad, v):
        a = A.parse(ad)
        self._b(a.db)[a.byte:a.byte + 2] = struct.pack('>h', v)
        return self

    def dint(self, ad, v):
        a = A.parse(ad)
        self._b(a.db)[a.byte:a.byte + 4] = struct.pack('>i', v)
        return self

    def real(self, ad, v):
        a = A.parse(ad)
        self._b(a.db)[a.byte:a.byte + 4] = struct.pack('>f', v)
        return self

    def build(self, ts=None):
        s = A.Snapshot(ts or self.ts)
        for db, b in self.dbs.items():
            s.put('DB', db, 0, bytes(b))
        s.put('M', None, 0, bytes(64))
        return s


def K(e):
    return e.M['kiln']


def test_machine_profile_counts():
    m = json.loads((FOUR1 / 'machine.json').read_text(encoding='utf-8'))
    c = m['counts']
    assert c['alarms'] >= 180 and c['probes'] >= 30 and c['burners'] == 12 and c['fans'] >= 30 and c['dampers'] == 6
    no_push = next(al for al in m['alarms'] if al['no'] == 29)
    assert no_push['addr'] == 'DB10.DBX2.4' and 'No push' in no_push['text']


def test_read_plan_covers_kiln(tmp_path):
    e = engine(tmp_path)
    r = e.auto_db_ranges()
    assert r['101'][1] >= 700 and '51' in r and '12' in r and '811' in r and '540' in r


def test_fan_values(tmp_path):
    e = engine(tmp_path)
    d = next(x for x in e.M['drives'] if x['tag'] == 'VT_TIRO_1')
    s = Snap(T0).bit(d['run_bit']).word(d['hz_word'], 452).word(d['hz_sp_word'], 460).build()
    e.analog_tags(s)
    lv = e.drive_live['VT_TIRO_1']
    assert lv['speed_hz'] == 45.2 and lv['sp_hz'] == 46.0 and lv['running'] == 1 and lv['fault'] == 0


def test_push_intervals_and_late(tmp_path):
    e = engine(tmp_path)
    P = K(e)['pusher']
    base = Snap(T0).dint(P['interval_s'], 720)
    t = T0
    for push_at in (T0 + 10, T0 + 710, T0 + 2100):
        while t < push_at + 6:
            done = push_at <= t < push_at + 4
            s = base.bit(P['push_done'], done).build(t)
            e.kiln.update(s)
            t += 1
    pushes = e.kiln.recent_pushes()
    assert [p['interval_s'] for p in pushes] == [700, 1390]
    assert [p['late'] for p in pushes] == [False, True]
    assert pushes[-1]['target_s'] == 720


def test_burner_stage_time_and_pulses(tmp_path):
    e = engine(tmp_path)
    b = next(x for x in K(e)['burners'] if x['key'] == 'ICV1')
    sn = Snap(T0).word(b['stage'], 2).bit(b['gas_valve'])
    for i in range(101):
        sn.bit(b['pulse_valve'], (i // 10) % 2 == 1)        # 5 pulses in 100 s
        e.kiln.update(sn.build(T0 + i))
    c = e.counters
    assert abs(c['kiln:ICV1:stage2_s'] - 100) < 1.5
    assert c['kiln:ICV1:pulses'] == 5
    assert abs(c['kiln:ICV1:gas_on_s'] - 100) < 1.5


def test_probe_out_of_limits_time(tmp_path):
    e = engine(tmp_path)
    p = next(x for x in K(e)['probes'] if x['key'] == 'ICV5')
    sn = Snap(T0).word(p['lo'], 900).word(p['hi'], 1000).real(p['sp'], 950.0).real(p['pv'], 1030.0)
    for i in range(61):
        e.kiln.update(sn.build(T0 + i))
    assert abs(e.counters['kiln:probe:ICV5:out_s'] - 60) < 1.5
    cur = e.kiln.current(sn.build(T0 + 61))
    pr = next(x for x in cur['probes'] if x['key'] == 'ICV5')
    assert pr['pv'] == 1030.0 and pr['sp'] == 950.0 and pr['state'] == 'high'


def test_probe_reading_error_counted_once_per_episode(tmp_path):
    e = engine(tmp_path)
    p = next(x for x in K(e)['probes'] if x['key'] == 'RCP_CND')
    sn = Snap(T0)
    for i, err in enumerate([0, 1, 1, 0, 1, 0]):
        e.kiln.update(sn.bit(p['err'], err).build(T0 + i))
    assert e.counters['kiln:probe:RCP_CND:errors'] == 2


def test_shift_summary_gas_per_car(tmp_path):
    e = engine(tmp_path)
    for i in range(6):
        e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + i * 600, 'kiln', 'wagons', 1, '', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + 100, 'gas', 'gas_m3', 900, '', None))
    e.hist.flush()
    s = e.kiln.summary(T0 - 1, T0 + 4000)
    assert s['wagons'] == 6 and s['gas_m3'] == 900 and s['gas_m3_per_wagon'] == 150.0


def test_api_and_report(tmp_path):
    from core import report as R
    from web.server import create_app
    e = engine(tmp_path)
    p = next(x for x in K(e)['probes'] if x['key'] == 'ICV1')
    e.snap = Snap(T0).real(p['pv'], 1012.5).real(p['sp'], 1000.0).build()
    e.kiln.update(e.snap)
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'FOUR1', 'name': 'Four 1', 'notifier': e.notifier}
    c = create_app(ctx).test_client()
    j = c.get('/api/kiln').get_json()
    assert j['ok'] and next(x for x in j['probes'] if x['key'] == 'ICV1')['pv'] == 1012.5
    assert c.get('/api/kiln/summary?from=0&to=9999999999').status_code == 200
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0, 'kiln', 'wagons', 3, '', None))
    e.hist.flush()
    res = R.compute(e, T0 - 60, T0 + 3600)
    assert res['kiln']['wagons'] == 3
    html = R.render_html(res, 'T', 's')
    assert 'Kiln' in html and 'Gas per kiln car' in html


def test_summary_includes_figures_not_yet_flushed(tmp_path):
    import time as _t
    e = engine(tmp_path)
    b = next(x for x in K(e)['burners'] if x['key'] == 'ICV2')
    now = _t.time()
    sn = Snap(now).word(b['stage'], 3)
    for i in range(30):
        sn.bit(b['pulse_valve'], i % 2)
        e.kiln.update(sn.build(now - 30 + i))
    s = e.kiln.summary(now - 3600, _t.time())          # t1 = the moment of the request, as the API does
    icv2 = next(x for x in s['burners'] if x['key'] == 'ICV2')
    assert icv2['pulses'] == 15 and icv2['stage_pct'].get(3) == 100


def test_four2_profile_same_program_own_texts():
    m2 = json.loads((ROOT / 'app' / 'machines' / 'FOUR2' / 'machine.json').read_text(encoding='utf-8'))
    m1 = json.loads((FOUR1 / 'machine.json').read_text(encoding='utf-8'))
    assert m2['machine']['id'] == 'FOUR2' and m2['counts'] == m1['counts']
    assert {a['addr'] for a in m2['alarms']} == {a['addr'] for a in m1['alarms']}
    gas = next(a for a in m2['alarms'] if a['no'] == 6)
    assert 'gas' in gas['text'].lower() and gas['scada_count'] == 93 and gas['text2'].startswith('F2_')
    assert any('old S7-300' in f['title'] for f in m2['findings'])
