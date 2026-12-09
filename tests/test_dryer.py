"""Dryers B1/B2/B3 (one S7-1500): machine profiles, live view, probes outside limits, burner firing time, gas."""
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

MACH = ROOT / 'app' / 'machines'
T0 = 1_764_400_000.0


class NullNotifier:
    def alert(self, *a, **k):
        pass

    def report(self, *a, **k):
        pass


def engine(tmp_path, mid='DRY_B1'):
    var = tmp_path / 'var'
    var.mkdir(exist_ok=True)
    return Engine({'plc': {}, 'id': mid, 'var_dir': str(var), 'name': mid}, LogicModel(MACH / mid), None,
                  Historian(var / f'{mid}.db'), NullNotifier())


class Snap:
    def __init__(self, ts):
        self.ts, self.areas = ts, {}

    def _b(self, a):
        key = ('DB', a.db) if a.area == 'DB' else (a.area, None)
        return self.areas.setdefault(key, bytearray(1200))

    def bit(self, ad, v=1):
        a = A.parse(ad)
        b = self._b(a)
        b[a.byte] = (b[a.byte] | (1 << a.bit)) if v else (b[a.byte] & ~(1 << a.bit))
        return self

    def word(self, ad, v):
        a = A.parse(ad)
        self._b(a)[a.byte:a.byte + 2] = struct.pack('>h', v)
        return self

    def dint(self, ad, v):
        a = A.parse(ad)
        self._b(a)[a.byte:a.byte + 4] = struct.pack('>i', v)
        return self

    def real(self, ad, v):
        a = A.parse(ad)
        self._b(a)[a.byte:a.byte + 4] = struct.pack('>f', v)
        return self

    def build(self, ts=None):
        s = A.Snapshot(ts or self.ts)
        for (area, db), b in self.areas.items():
            s.put(area, db, 0, bytes(b))
        for area in ('I', 'Q', 'M'):
            if (area, None) not in self.areas:
                s.put(area, None, 0, bytes(200))
        return s


def prof(mid):
    return json.loads((MACH / mid / 'machine.json').read_text(encoding='utf-8'))


def test_three_dryers_in_their_line_groups():
    for n in (1, 2, 3):
        m = prof(f'DRY_B{n}')
        assert m['machine']['group'] == f'B{n}' and m['machine']['type'] == 'dryer'
        D = m['dryer']
        assert len(D['temps']) == 6 and len(D['hums']) == 4 and len(D['pressures']) == 2 and len(D['veins']) == 3
        assert m['counts']['alarms'] >= 50
        assert m['groups'][0]['auto_run'] == f'DB12{n}1.DBX3.6'          # "Sn_VA1".BITS_EST.PRM_MARCHA


def test_b2_alarms_come_from_the_status_bits_and_b3_keeps_the_scada_history():
    b2 = {al['no']: al for al in prof('DRY_B2')['alarms']}
    assert b2[6]['addr'] == 'DB1221.DBX3.5' and 'locked out' in b2[6]['text']      # S2_VA1 aBLO
    assert b2[37]['addr'] == 'DB101.DBX146.0'                                       # TEMP.S2.1.LEC.aERR
    b3 = {al['no']: al for al in prof('DRY_B3')['alarms']}
    assert b3[7]['scada_count'] == 270 and b3[7]['scada_tag'] == 'S3_ALR_BIT[7]'
    assert b3[37]['addr'] == 'DB101.DBX266.0'
    assert any(f['title'].startswith('Dryer B2 alarms never reach') for f in prof('DRY_B2')['findings'])


def test_unscaled_recirculation_probe_is_flagged_on_b1_not_b3():
    t1 = {s['key']: s for s in prof('DRY_B1')['dryer']['temps']}
    t3 = {s['key']: s for s in prof('DRY_B3')['dryer']['temps']}
    assert t1['T_RCL']['scaled'] is False and t3['T_RCL']['scaled'] is True
    assert t1['T2']['wrong_writes'] == ['DB101.DBX26']


def test_engine_has_a_dryer_tracker_and_reads_its_blocks(tmp_path):
    e = engine(tmp_path)
    assert e.dryer is not None and e.kiln is None
    r = e.auto_db_ranges()
    assert '101' in r and '1211' in r and '12' in r


def test_live_view_and_period_summary(tmp_path):
    e = engine(tmp_path)
    D = e.M['dryer']
    t1 = D['temps'][0]
    va1 = D['veins'][0]
    s = Snap(T0).word(t1['pv'], 55).word(t1['sp'], 60).word(t1['lo'], 40).word(t1['hi'], 70)
    s.bit(D['hums'][0]['err'], 0)          # DB102 present in the read, error bit off
    s.real(va1['pos'], 35.5).word(va1['sp'], 40).bit(va1['fire']).bit(D['running']).dint(D['gas']['m3'], 1000)
    e.dryer.update(s.build(T0))
    cur = e.dryer.current(s.build(T0))
    assert cur['ok'] and cur['running'] == 1
    tt = {p['key']: p for p in cur['temps']}
    assert tt['T1']['pv'] == 55 and tt['T1']['state'] == 'ok'
    v = cur['veins'][0]
    assert v['pos'] == 35.5 and v['firing'] == 1
    # too hot for 120 s, one reading-error episode on humidity 1, vein 1 keeps firing
    s.word(t1['pv'], 80)
    for i in range(1, 121):
        e.dryer.update(s.build(T0 + i))
    h1 = D['hums'][0]
    s.bit(h1['err'])
    e.dryer.update(s.build(T0 + 121))
    assert {p['key']: p for p in e.dryer.current(s.build(T0 + 121))['temps']}['T1']['state'] == 'high'
    sm = e.dryer.summary(T0 - 1, T0 + 200)
    pr = {p['key']: p for p in sm['probes']}
    assert pr['T1']['out_min'] == 2 and pr['H1']['errors'] == 1
    assert {b['key']: b for b in sm['veins']}['VA1']['fire_min'] == 2


def test_api_and_report(tmp_path):
    from core import report as R
    from web.server import create_app
    e = engine(tmp_path, 'DRY_B3')
    D = e.M['dryer']
    t1 = D['temps'][0]
    e.snap = Snap(T0).word(t1['pv'], 62).word(t1['hi'], 90).bit(D['running']).build()
    e.dryer.update(e.snap)
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'DRY_B3', 'name': 'B3 › Dryer', 'notifier': e.notifier}
    c = create_app(ctx).test_client()
    j = c.get('/api/dryer').get_json()
    assert j['ok'] and j['temps'][0]['pv'] == 62 and j['running'] == 1
    assert c.get('/api/dryer/summary?from=0&to=9999999999').status_code == 200
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0, 'gas', 'gas_m3', 40, '', None))
    e.hist.flush()
    res = R.compute(e, T0 - 60, T0 + 3600)
    assert res['dryer']['gas_m3'] == 40
    html = R.render_html(res, 'T', 's')
    assert 'Dryer' in html and 'Burner firing' in html
    assert 'Dryer: gas 40 m³' in R.render_text(res, 'T') if hasattr(R, 'render_text') else True


def test_burner_temperature_and_setpoint_are_trended_for_the_three_air_veins(tmp_path):
    for mid in ('DRY_B1', 'DRY_B2', 'DRY_B3'):
        tp = prof(mid)['trend_points']
        for va in ('VA1', 'VA2', 'VA3'):
            assert {f'{va}.ctrl', f'{va}.ctrl_sp', f'{va}.duct', f'{va}.duct_sp'} <= set(tp), (mid, va)
    e = engine(tmp_path, 'DRY_B2')
    v = prof('DRY_B2')['dryer']['veins'][1]
    s = Snap(T0).word(v['ctrl_pv'], 87).word(v['ctrl_sp'], 90).word(v['duct_pv'], 160).word(v['duct_sp'], 170)
    out = e.analog_tags(s.build())
    assert (out['VA2.ctrl'], out['VA2.ctrl_sp'], out['VA2.duct'], out['VA2.duct_sp']) == (87, 90, 160, 170)
