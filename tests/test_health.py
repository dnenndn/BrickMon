"""Equipment health watch: Danfoss drive warnings, fan at its limit / faster than usual, actuators not following,
probe open circuit / frozen / jumpy, all analog values frozen."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import Snap, engine, T0  # noqa: E402


def fires(e, key, snap):
    return bool(e.alarm_defs[key].fn(snap))


def run(e, s, t0, seconds, step=5, each=None):
    t = t0
    while t < t0 + seconds:
        if each:
            each(s, t)
        e.health.update(s.build(t))
        t += step
    return t


def test_kiln_danfoss_current_limit_while_running(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    d = next(x for x in e.M['drives'] if x['tag'] == 'VT_TIRO_1')
    assert d['status_word'] == 'DB44.DBW0'
    s = Snap(T0).bit(d['run_bit']).word('DB44.DBW0', 1 << 14)
    e.health.update(s.build(T0))
    assert fires(e, 'HDW:VT_TIRO_1:14', s.build(T0))
    assert not fires(e, 'HDW:VT_TIRO_1:15', s.build(T0))
    s.bit(d['run_bit'], 0)                         # a stopped drive is not judged
    e.health.update(s.build(T0 + 1))
    assert not fires(e, 'HDW:VT_TIRO_1:14', s.build(T0))


def test_controller_keeps_asking_for_more(tmp_path):
    e = engine(tmp_path, 'DRY_B3')
    d = next(x for x in e.M['drives'] if x['tag'] == 'S3_VT_RCL')
    s = Snap(T0).bit(d['run_bit']).bit(d['pid_inc_bit'])
    t = run(e, s, T0, 14 * 60)
    assert not fires(e, 'HPID:S3_VT_RCL', s.build(t))
    t = run(e, s, t, 2 * 60)
    assert fires(e, 'HPID:S3_VT_RCL', s.build(t))
    s.bit(d['pid_inc_bit'], 0)
    e.health.update(s.build(t + 5))
    assert not fires(e, 'HPID:S3_VT_RCL', s.build(t + 5))


def test_fan_faster_than_its_learned_normal(tmp_path):
    e = engine(tmp_path, 'DRY_B3')
    d = next(x for x in e.M['drives'] if x['tag'] == 'S3_VT_RCL')
    for h in range(48):                            # two days at 30 Hz
        e.hist.execute('INSERT INTO health_stats VALUES(?,?,?,?)', (T0 - 3600 * (h + 1), d['tag'], 'hz_mean', 30.0))
    e.hist.flush()
    s = Snap(T0).bit(d['run_bit']).word(d['hz_word'], 400)          # 40.0 Hz
    t = run(e, s, T0, 31 * 60, step=10)
    assert e.health.current()['fans'][d['tag']]['normal_hz'] == 30.0
    assert fires(e, 'HHZ:S3_VT_RCL', s.build(t))
    s.word(d['hz_word'], 310)
    t = run(e, s, t, 31 * 60, step=10)
    assert not fires(e, 'HHZ:S3_VT_RCL', s.build(t))


def test_gas_servo_not_following_and_travel(tmp_path):
    e = engine(tmp_path, 'DRY_B1')
    v = e.M['dryer']['veins'][0]
    s = Snap(T0).bit(v['allowed']).word(v['sp'], 60).real(v['pos'], 10.0)
    t = run(e, s, T0, 11 * 60)
    assert fires(e, 'HACT:VA1', s.build(t))
    s.real(v['pos'], 58.0)
    e.health.update(s.build(t))
    assert not fires(e, 'HACT:VA1', s.build(t))
    sm = e.health.summary(T0 - 1, t + 1)
    act = {a['key']: a for a in sm['actuators']}
    assert act['VA1']['travel_pct'] == 48


def test_probe_open_circuit_frozen_and_jumpy(tmp_path):
    e = engine(tmp_path, 'DRY_B3')
    D = e.M['dryer']
    p = D['temps'][0]
    s = Snap(T0).bit(D["running"]).bit(p["err"]).word(p["raw"], 32767).word(p["pv"], 60)
    t = run(e, s, T0, 15)
    assert fires(e, f'HOC:{p["key"]}', s.build(t))
    s.bit(p['err'], 0).word(p['raw'], 5000)        # good wiring but the raw value never moves for an hour
    t = run(e, s, t, 61 * 60, step=10)
    assert not fires(e, f'HOC:{p["key"]}', s.build(t))
    assert fires(e, f'HFZ:{p["key"]}', s.build(t))
    h = D['hums'][0]                               # humidity 1 jumps 8 times in a few minutes

    def jump(sn, tt):
        sn.word(h['pv'], 80 if int(tt) // 10 % 2 else 40).word(h['raw'], int(tt) % 997)
    t = run(e, s, t, 160, step=10, each=jump)
    assert fires(e, f'HJP:{h["key"]}', s.build(t))


def test_all_analog_values_frozen(tmp_path):
    e = engine(tmp_path, 'FOUR2')
    P = e.M['kiln']['probes']
    s = Snap(T0)
    for i, p in enumerate(P):
        s.real(p['pv'], 500.0 + i)
    t = run(e, s, T0, 6 * 60)
    assert fires(e, 'HFROZEN', s.build(t))
    s.real(P[0]['pv'], 777.0)
    e.health.update(s.build(t + 5))
    assert not fires(e, 'HFROZEN', s.build(t + 5))


def test_api_and_report(tmp_path):
    from core import report as R
    from web.server import create_app
    e = engine(tmp_path, 'DRY_B1')
    v = e.M['dryer']['veins'][0]
    s = Snap(T0).bit(v['allowed']).word(v['sp'], 60).real(v['pos'], 10.0)
    e.health.update(s.build(T0))
    s.real(v['pos'], 30.0)
    e.health.update(s.build(T0 + 5))
    e.snap = s.build(T0 + 5)
    res = R.compute(e, T0 - 60, T0 + 3600)
    assert {a['key']: a for a in res['health']['actuators']}['VA1']['travel_pct'] == 20
    assert 'Equipment health' in R.render_html(res, 'T', 's')
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'DRY_B1', 'name': 'B1 › Dryer', 'notifier': e.notifier}
    c = create_app(ctx).test_client()
    j = c.get('/api/health').get_json()
    assert j['ok'] and j['probes_watched'] >= 10


def test_kiln_pressures_and_temperatures_with_the_same_name_are_kept_apart(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    t = next(p for p in e.M['kiln']['probes'] if p['key'] == 'TIRO_1')
    pr = next(p for p in e.M['kiln']['pressures'] if p['key'] == 'TIRO_1')
    s = Snap(T0).real(t['pv'], 180.0).real(pr['pv'], -2.0)
    run(e, s, T0, 600, step=10)
    assert 'HJP:TIRO_1' not in e.health.flags and 'HJP:P.TIRO_1' not in e.health.flags


def test_probe_in_reading_error_is_not_also_called_frozen_or_jumpy(tmp_path):
    e = engine(tmp_path, 'DRY_B3')
    D = e.M['dryer']
    p = D['temps'][1]
    s = Snap(T0).bit(D['running']).bit(p['err']).word(p['raw'], 4000)

    def flap(sn, tt):
        sn.word(p['pv'], 0 if int(tt) // 10 % 2 else 90)
    t = run(e, s, T0, 61 * 60, step=10, each=flap)
    assert not fires(e, f'HFZ:{p["key"]}', s.build(t)) and not fires(e, f'HJP:{p["key"]}', s.build(t))


# ---------------------------------------------------------------- burners, PM counters, efficiency, pusher
def test_burner_ignitions_and_repeated_lockouts(tmp_path):
    e = engine(tmp_path, 'DRY_B3')
    v = e.M['dryer']['veins'][0]
    lock = v['alarms']['locked out']
    s = Snap(T0).bit(v['fire'], 0).bit(lock, 0)
    e.health.update(s.build(T0 - 1))                     # first poll: burner off (an ignition is an off -> on edge)
    t = T0
    for i in range(3):                                   # 3 ignitions, each followed by a lock-out
        s.bit(v['fire']); e.health.update(s.build(t)); t += 60
        s.bit(v['fire'], 0).bit(lock); e.health.update(s.build(t)); t += 60
        s.bit(lock, 0); e.health.update(s.build(t)); t += 60
    assert e.counters['hl:VA1:ignitions'] == 3
    assert fires(e, 'HBLO:VA1', s.build(t))
    b = {x['key']: x for x in e.health.summary(T0 - 1, t + 1)['burners']}
    assert b['VA1']['ignitions'] == 3 and b['VA1']['lockouts'] == 3


def test_servo_moves_feed_a_maintenance_counter(tmp_path):
    e = engine(tmp_path, 'DRY_B1')
    v = e.M['dryer']['veins'][0]
    s = Snap(T0)
    for i in range(4):
        s.bit(v['gas_open'], i % 2)
        e.health.update(s.build(T0 + i))
    assert e.counters['hl:VA1:moves'] == 2


def test_pusher_getting_slower(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    P = e.M['kiln']['pusher']
    s = Snap(T0)
    t = T0

    def push(dur):
        nonlocal t
        s.bit(P['pushing']); e.health.update(s.build(t)); t += dur
        s.bit(P['pushing'], 0); e.health.update(s.build(t)); t += 600
    for _ in range(10):
        push(25)
    assert not fires(e, 'HPUSH', s.build(t))
    for _ in range(3):
        push(45)
    assert fires(e, 'HPUSH', s.build(t))
    assert e.health.current()['pusher']['normal_s'] == 25


def test_gas_efficiency_against_the_last_30_days(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    day = 86400
    for d in range(1, 21):                               # 20 days: 48 cars and 9600 m3 per day -> 200 m3 per car
        e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 - d * day, 'kiln', 'wagons', 48, '', None))
        e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 - d * day, 'gas', 'gas_m3', 9600, '', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + 100, 'kiln', 'wagons', 16, '', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + 100, 'gas', 'gas_m3', 4000, '', None))
    e.hist.flush()
    ef = e.health.efficiency(T0, T0 + 8 * 3600)
    assert ef['unit'] == 'm³ per kiln car' and ef['value'] == 250 and ef['normal'] == 200 and ef['pct'] == 25 and ef['high']


def test_report_shows_efficiency_burners_and_pm_rules(tmp_path):
    import tomllib
    from core import report as R
    e = engine(tmp_path, 'FOUR1')
    for d in range(1, 21):
        e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 - d * 86400, 'kiln', 'wagons', 48, '', None))
        e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 - d * 86400, 'gas', 'gas_m3', 9600, '', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + 100, 'kiln', 'wagons', 16, '', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + 100, 'gas', 'gas_m3', 4000, '', None))
    e.hist.flush()
    res = R.compute(e, T0, T0 + 8 * 3600)
    html = R.render_html(res, 'T', 's')
    assert 'Gas efficiency' in html and '+25 %' in html
    assert 'gas 25 % above' in R.render_text(res, 'T')
    cfg = tomllib.loads((ROOT / 'app' / 'config.toml').read_text(encoding='utf-8'))
    from core.report import pm_items
    items = pm_items({'hl:VA1:ignitions': 49000, 'drv:S3_VT_EXT_1:run_s': 7200000}, cfg['maintenance']['pm'], lambda k, d=None: 0)
    assert {i['counter'] for i in items} == {'hl:VA1:ignitions', 'drv:S3_VT_EXT_1:run_s'}
