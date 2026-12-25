"""Four 1/2: a car comes out when the exit door PH4 opens after the 2nd push of each car (3 pushes per car), the
stored cars-out are recounted that way, IW102 is analog despite an unused Bool tag, the export carries the kiln
records, and drives without a current measurement show no current."""
import io
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap  # noqa: E402
from test_web_speed import client  # noqa: E402

T0 = 1_766_600_000.0


def run_pushes(e, n, open_ph4_after=True):
    K = e.M['kiln']
    push = K['pusher']['push_done']
    ph4 = [d for d in K['doors'] if d['key'] == 'PH4'][0]['closed']
    ph1 = [d for d in K['doors'] if d['key'] == 'PH1'][0]['closed']
    t = T0
    e.kiln.update(Snap(t).bit(push, 0).bit(ph4, 1).bit(ph1, 1).build(t))
    for i in range(n):
        t += 60
        e.kiln.update(Snap(t).bit(push, 1).bit(ph4, 1).bit(ph1, 1).build(t))
        t += 5
        e.kiln.update(Snap(t).bit(push, 0).bit(ph4, 1).bit(ph1, 1).build(t))
        if open_ph4_after:                       # the site opens the doors after every push here (worst case)
            t += 5
            e.kiln.update(Snap(t).bit(push, 0).bit(ph4, 0).bit(ph1, 0).build(t))
            t += 5
            e.kiln.update(Snap(t).bit(push, 0).bit(ph4, 1).bit(ph1, 1).build(t))
    e.hist.flush()
    return {r[0]: r[1] for r in e.hist.db.execute("SELECT item, SUM(n) FROM production WHERE line='kiln' GROUP BY item")}


def test_one_car_out_per_three_pushes_at_the_second(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    e.counters['kiln:car_pushes'] = 0
    got = run_pushes(e, 9)
    assert got.get('wagons_out') == 3 and got.get('wagons') == 3


def test_car_out_comes_after_the_second_push(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    e.counters['kiln:car_pushes'] = 0
    assert run_pushes(e, 1).get('wagons_out') is None
    (tmp_path / 'b').mkdir()
    e2 = engine(tmp_path / 'b', 'FOUR1')
    e2.counters['kiln:car_pushes'] = 0
    assert run_pushes(e2, 2).get('wagons_out') == 1


def test_stored_cars_out_recounted(tmp_path):
    from core.reclass import kiln_cars_out
    e = engine(tmp_path, 'FOUR1')
    for i in range(9):                                  # pushes every 10 min, cars in at every 3rd push
        e.hist.execute('INSERT INTO kiln_push VALUES(?,?,?,?)', (T0 + i * 600, 600, 600, 0))
        e.hist.execute('INSERT INTO kiln_door VALUES(?,?,?,?)', (T0 + i * 600 + 30, 'PH4', 'open', 'auto'))
        if i % 3 == 2:
            e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + i * 600 + 40, 'kiln', 'wagons', 1, '', None))
        if i % 2 == 1:                                  # old rule: every 2nd push
            e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (T0 + i * 600 + 30, 'kiln', 'wagons_out', 1, '', None))
    e.counters['prod.wagons_out'] = 4
    e.hist.flush()
    r = kiln_cars_out(e, apply=True)
    outs = [x[0] for x in e.hist.db.execute("SELECT ts FROM production WHERE item='wagons_out' ORDER BY ts")]
    assert outs == [T0 + 1 * 600 + 30, T0 + 4 * 600 + 30, T0 + 7 * 600 + 30]   # 2nd push of each car
    assert r == {'before': 4, 'after': 3} and e.counters['prod.wagons_out'] == 3


def test_iw102_analog_despite_unused_bool_tag(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    assert {100, 101, 102, 103} <= e.analog_in


def test_export_has_kiln_records_and_alarms(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    now = time.time()
    e.hist.execute('INSERT INTO kiln_push VALUES(?,?,?,?)', (now - 100, 650, 600, 0))
    e.hist.execute('INSERT INTO kiln_door VALUES(?,?,?,?)', (now - 90, 'PH4', 'open', 'auto'))
    e.hist.execute('INSERT INTO alarms(key,source,no,text,severity,area,start,end,details) VALUES(?,?,?,?,?,?,?,?,?)',
                   ('X1', 'plc', 1, 'Draught fan 1 fault', 'critical', 'Fans', now - 80, now - 20, '{}'))
    e.hist.flush()
    z = zipfile.ZipFile(io.BytesIO(client(e).get('/api/diag/export?days=1').data))
    names = set(z.namelist())
    assert {'kiln_push.csv', 'kiln_door.csv', 'kiln_stats.csv', 'alarms.csv'} <= names
    assert 'Draught fan 1 fault' in z.read('alarms.csv').decode() and 'PH4' in z.read('kiln_door.csv').decode()


def test_drives_without_current_show_none(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    e.counters['drv:VT_TIRO:max_i'] = 0.0
    j = client(e).get('/api/maintenance').get_json()
    d = [x for x in j['drives'] if x['tag'] == 'VT_TIRO'][0]
    assert d['max_i'] is None and d['avg_i'] is None and j['has_current'] is False
