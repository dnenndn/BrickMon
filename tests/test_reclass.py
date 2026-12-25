"""History correction (tools/fix_history.py → core/reclass.py): stops and production already stored get today's rules."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine  # noqa: E402
from core.reclass import reclassify  # noqa: E402

T0 = 1_766_600_000.0


def stop(e, grp, t0, t1, kind, key, text='x'):
    return e.hist.execute('INSERT INTO stops(grp,start,end,kind,cause_key,cause_text) VALUES(?,?,?,?,?,?)',
                          (grp, t0, t1, kind, key, text)).lastrowid


def alarm(e, key, t0, t1):
    e.hist.execute('INSERT INTO alarms(key,source,no,text,severity,area,start,end,details) VALUES(?,?,?,?,?,?,?,?,?)',
                   (key, 'rule', None, key, 'critical', '', t0, t1, '{}'))


def state(e, grp, t0, t1, st='RUN'):
    e.hist.execute('INSERT INTO states VALUES(?,?,?,?)', (t0, t1, grp, st))


def kinds(e):
    e.hist.flush()
    return {r[0]: (r[1], r[2]) for r in e.hist.db.execute('SELECT id, kind, cause_key FROM stops')}


def test_b3_other_zone_and_already_on(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    a = stop(e, 2, T0, T0 + 300, 'fault', 'DRVINV@3610S')           # zone 5 drive blamed in zone 2
    b = stop(e, 5, T0, T0 + 300, 'fault', 'DRVINV@3610S')           # right zone
    alarm(e, 'PLC407', T0 - 9000, None)
    state(e, 1, T0 - 600, T0)
    c = stop(e, 1, T0, T0 + 100, 'fault', 'PLC407')                 # already on when zone 1 started
    alarm(e, 'DRVINV@3610S', T0 - 1, T0 + 300)
    d = stop(e, 3, T0, T0 + 50, 'fault', 'CYL4DN')                  # zone 2 movement blamed in zone 3
    e.hist.flush()
    r = reclassify(e, apply=True)
    k = kinds(e)
    assert k[a][0] == 'operator/no alarm' and k[b] == ('fault', 'DRVINV@3610S')
    assert k[c][0] == 'operator/no alarm' and k[d][0] == 'operator/no alarm'
    assert r['cause_other_zone'] == 2 and r['cause_already_on'] == 1


def test_b3_counter_jump_removed(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    for n in (2, 2, 8):
        e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0, 'wagon', 'pillars', n, '', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0, 'wagon', 'pillars', 9, 'catch-up', None))
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0, 'wagon', 'wagons', 2, '', None))
    e.hist.flush()
    r = reclassify(e, apply=True)
    left = sorted(x[0] for x in e.hist.db.execute("SELECT n FROM production WHERE item='pillars'"))
    assert left == [2, 2, 9] and r['production_removed'] == {'pillars': 8, 'wagons': 2}


def test_b2_push_dropout_and_line_off(tmp_path):
    e = engine(tmp_path, 'B2/dechargeur')
    e.cfg['breakdowns'] = {'push_dropout': {'alarms': ['DP26M'], 'bits': ['M6.2'], 'window_s': 60, 'max_s': 120},
                           'line_off_after_min': 120}
    e.hist.event(T0 - 10, 'M6.2', 1)
    alarm(e, 'DP26M', T0 - 3, T0 + 38)
    p = stop(e, 3, T0, T0 + 40, 'fault', 'DP26M')
    other = stop(e, 1, T0, T0 + 40, 'fault', 'DP26M')                # not the short bench
    alarm(e, 'DP26M', T0 + 5000, T0 + 70000)
    lo = stop(e, 3, T0 + 5000, T0 + 65000, 'fault', 'DP26M')
    e.hist.flush()
    reclassify(e, apply=True)
    k = kinds(e)
    assert k[p][0] == 'push' and k[other][0] == 'operator/no alarm' and k[lo][0] == 'line off'


def test_mouleuse_follow(tmp_path):
    e = engine(tmp_path, 'B2/mouleuse')
    e.cfg['breakdowns'] = {'follow': {'lead': 1, 'groups': [2, 3, 4], 'window_s': 60}}
    stop(e, 1, T0, T0 + 100, 'operator/no alarm', '')
    f = stop(e, 2, T0 + 3, T0 + 100, 'operator/no alarm', '')
    alone = stop(e, 3, T0 + 900, T0 + 1000, 'operator/no alarm', '')
    e.hist.flush()
    reclassify(e, apply=True)
    k = kinds(e)
    assert k[f][0] == 'follows' and k[alone][0] == 'operator/no alarm'


def test_dry_run_writes_nothing(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    a = stop(e, 2, T0, T0 + 300, 'fault', 'DRVINV@3610S')
    e.hist.flush()
    r = reclassify(e, apply=False)
    assert r['cause_other_zone'] == 1 and kinds(e)[a][0] == 'fault'
