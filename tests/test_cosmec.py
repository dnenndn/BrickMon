"""COSMEC (kiln-car unloading and packing line, TIA printout in French): machine profile and production decoding."""
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
M = json.loads((ROOT / 'app' / 'machines' / 'COSMEC' / 'machine.json').read_text(encoding='utf-8'))


def test_profile_has_the_eleven_zones_and_alarms():
    assert [g['n'] for g in M['groups']] == list(range(1, 12))
    assert M['groups'][0]['auto_run'] == 'M11.0' and M['groups'][10]['auto_run'] == 'M10.0'
    assert len(M['alarms']) > 400 and all(a['addr'].startswith('M12') for a in M['alarms'])
    assert len(M['drives']) > 70 and len({d['tag'] for d in M['drives']}) == len(M['drives'])


def test_production_counters_decode_fb190():
    c = {x['key']: x for x in M['production']['counters']}
    assert c['cars']['kind'] == 'coded' and c['cars']['addr'] == 'DB197.DBW30' and c['cars']['per_wagon'] == 3
    assert c['packs']['kind'] == 'counter' and c['packs']['addr'] == 'DB190.DBW30'


def test_config_block():
    cfg = tomllib.loads((ROOT / 'app' / 'config.toml').read_text(encoding='utf-8'))
    m = next(x for x in cfg['machines'] if x['id'] == 'COSMEC')
    assert m['data'] == 'machines/COSMEC' and m['plc']['slot'] == 1 and m['read']['m_max'] >= 1292


# ---------------------------------------------------------------- cars as 7 1/3, stack cycles, independent checks
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine as _engine, Snap  # noqa: E402

T0 = 1_796_000_000.0
CFG = tomllib.loads((ROOT / 'app' / 'config.toml').read_text(encoding='utf-8'))
CC = (next(x for x in CFG['machines'] if x['id'] == 'COSMEC').get('production') or {}).get('check_counters', [])


def eng(tmp_path):
    e = _engine(tmp_path, 'COSMEC')
    e.cfg['production'] = {'check_counters': CC}
    return e


def feed(e, s, t, code=None, z1=0, p1=0, p2=0, packs=None):
    if code is not None:
        s.word('DB197.DBW30', code)
    if packs is not None:
        s.word('DB190.DBW30', packs)
    s.bit('M100.0', z1).bit('M510.3', p1).bit('M560.3', p2)
    snap = s.build(t)
    prev, e.snap = e.snap, snap
    e._production(snap, prev)
    return t + 30


def test_stacks_counted_and_cars_shown_with_thirds(tmp_path):
    from core import report as R
    e = eng(tmp_path)
    s = Snap(T0)
    t = feed(e, s, T0, code=70, packs=40)
    for code in (71, 72, 80, 81):                     # 4 stacks = 1 car + 1/3
        t = feed(e, s, t, code=code, z1=1)
        t = feed(e, s, t, code=code, z1=0)
    t = feed(e, s, t, packs=42, p1=1)
    t = feed(e, s, t, packs=42, p1=0)
    e.hist.flush()
    res = R.compute(e, T0 - 1, t + 1)
    assert res['production']['car_stacks'] == 4 and res['production']['cars'] == 1
    assert res['thirds']['cars']['text'] == '1 1/3'
    chk = {c['key']: c for c in res['checks']}
    assert chk['z1_cycles']['plc'] == 4 and chk['z1_cycles']['brickmon'] == 4 and chk['z1_cycles']['ok']
    assert chk['pack_cycles']['plc'] == 1 and chk['pack_cycles']['brickmon'] == 1 and chk['pack_cycles']['ok']


def test_stack_cycle_times_from_the_api(tmp_path):
    from web.server import create_app
    e = eng(tmp_path)
    s = Snap(T0)
    t = feed(e, s, T0, code=70)
    for code in (71, 72, 80):
        t = feed(e, s, t + 240, code=code)
    e.hist.flush()
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'COSMEC', 'name': 'COSMEC', 'notifier': e.notifier}
    j = create_app(ctx).test_client().get(f'/api/production/cycles?key=car_stacks&from={T0 - 1}&to={t + 1}').get_json()
    assert [round(x['cycle_s']) for x in j['items'][1:]] == [270, 270]
    assert [x['pos'] for x in j['items']] == [1, 2, 3]


def test_pieces_in_out_and_lost(tmp_path):
    from core import report as R
    e = eng(tmp_path)
    e.cfg['pieces'] = {'per_stack': 1080, 'per_pack': 152}
    s = Snap(T0)
    t = feed(e, s, T0, code=70, packs=0)
    for code in (71, 72, 80):                         # 3 stacks = 1 car = 3240 pieces in
        t = feed(e, s, t, code=code)
    t = feed(e, s, t, packs=20)                       # 20 packs = 3040 pieces out
    e.hist.flush()
    pc = R.compute(e, T0 - 1, t + 1)['pieces']
    assert (pc['in'], pc['out'], pc['lost']) == (3240, 3040, 200)
    assert pc['lost_pct'] == 6.2
