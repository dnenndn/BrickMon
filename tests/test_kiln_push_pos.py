"""Kilns: push position on the car (1-2-3, operator can correct it, a car is counted at its 3rd push) and the
kiln doors (open / close counts, automatic or manual)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import Snap, engine, T0  # noqa: E402


def push(e, s, t, P):
    s.bit(P['pushing']).bit(P['push_done'], 0)
    e.kiln.update(s.build(t))
    e._production(s.build(t), None)
    s.bit(P['pushing'], 0).bit(P['push_done'])
    e.kiln.update(s.build(t + 20))
    s.bit(P['push_done'], 0)
    e.kiln.update(s.build(t + 25))
    return t + 600


def wagons(e):
    e.hist.flush()
    return e.hist.db.execute("SELECT COALESCE(SUM(n),0) FROM production WHERE item='wagons'").fetchone()[0]


def test_push_position_counts_a_car_every_third_push_and_can_be_corrected(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    P = e.M['kiln']['pusher']
    s = Snap(T0).bit(P['push_done'], 0).bit(e.M['kiln']['doors'][0]['closed'])
    e.kiln.update(s.build(T0))
    t = T0 + 1
    for _ in range(2):
        t = push(e, s, t, P)
    assert e.kiln.push_position()['last_push'] == 2 and wagons(e) == 0
    t = push(e, s, t, P)
    assert e.kiln.push_position()['last_push'] == 3
    t = door(e, s, t, e.M['kiln']['doors'][0])             # PH1 opens after the 3rd push: the car goes in
    assert wagons(e) == 1
    e.kiln.set_push_position(2, 'op')                      # the operator sees the car has had 2 pushes, not 3
    assert e.kiln.push_position()['last_push'] == 2
    t = push(e, s, t, P)                                   # this push completes the car
    t = door(e, s, t, e.M['kiln']['doors'][0])
    assert wagons(e) == 2 and e.kiln.push_position()['last_push'] == 3


def test_engine_no_longer_counts_cars_by_dividing_pushes(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    c = next(c for c in e.prod_counters() if c['key'] == 'wagons')
    assert c['kind'] == 'tracker'


def test_doors_open_close_auto_and_manual(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    P = e.M['kiln']['pusher']
    d1 = e.M['kiln']['doors'][0]
    s = Snap(T0).bit(d1['closed']).bit(P['auto'])
    e.kiln.update(s.build(T0))
    s.bit(P['order'])                                      # automatic push sequence: door opens, push, door closes
    s.bit(d1['closed'], 0); e.kiln.update(s.build(T0 + 10))
    s.bit(d1['closed']); e.kiln.update(s.build(T0 + 60))
    s.bit(P['order'], 0).bit(P['auto'], 0)                 # pusher in manual: door opened by hand
    e.kiln.update(s.build(T0 + 900))
    s.bit(d1['closed'], 0); e.kiln.update(s.build(T0 + 1000))
    s.bit(d1['closed']); e.kiln.update(s.build(T0 + 1100))
    sm = {d['key']: d for d in e.kiln.summary(T0 - 1, T0 + 2000)['doors']}
    k = d1['key']
    assert (sm[k]['open_auto'], sm[k]['close_auto'], sm[k]['open_manual'], sm[k]['close_manual']) == (1, 1, 1, 1)
    cur = {d['key']: d for d in e.kiln.current(s.build(T0 + 1100))['doors']}
    assert cur[k]['closed'] == 1


def test_push_position_api_needs_the_operator_pin_and_is_audited(tmp_path):
    from web.server import create_app
    e = engine(tmp_path, 'FOUR1')
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None,
           'cfg': dict(e.cfg, security={'pins': {'operator': '1111'}}), 'id': 'FOUR1', 'name': 'Four1', 'notifier': e.notifier}
    c = create_app(ctx).test_client()
    assert c.post('/api/kiln/push-position', json={'last_push': 2}).status_code == 403
    r = c.post('/api/kiln/push-position', json={'last_push': 2}, headers={'X-PIN': '1111'})
    assert r.status_code == 200 and r.get_json()['position']['last_push'] == 2
    assert c.post('/api/kiln/push-position', json={'last_push': 5}, headers={'X-PIN': '1111'}).status_code == 400
    e.hist.flush()
    assert e.hist.db.execute("SELECT COUNT(*) FROM audit WHERE action='push position'").fetchone()[0] == 1


def test_shift_report_lists_door_openings_and_closings(tmp_path):
    from core import report as R
    e = engine(tmp_path, 'FOUR1')
    P = e.M['kiln']['pusher']
    d1 = e.M['kiln']['doors'][0]
    s = Snap(T0).bit(d1['closed'])
    e.kiln.update(s.build(T0))
    s.bit(d1['closed'], 0); e.kiln.update(s.build(T0 + 10))
    s.bit(d1['closed']); e.kiln.update(s.build(T0 + 40))
    res = R.compute(e, T0 - 60, T0 + 3600)
    html = R.render_html(res, 'T', 's')
    assert 'Kiln doors' in html and 'Door PH1' in html
    assert 'Doors: Door PH1 opened 1 (0 auto, 1 manual), closed 1' in R.render_text(res, 'T')


# ---------------------------------------------------------------- cars in (door PH1) and out (door PH4)
def door(e, s, t, d, P=None):
    """door opens (closed switch 1 -> 0) then closes again"""
    s.bit(d['closed'], 0); e.kiln.update(s.build(t))
    s.bit(d['closed']); e.kiln.update(s.build(t + 40))
    return t + 60


def count(e, item):
    e.hist.flush()
    return e.hist.db.execute("SELECT COALESCE(SUM(n),0) FROM production WHERE item=?", (item,)).fetchone()[0]


def _kiln(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    P = e.M['kiln']['pusher']
    D = {d['key']: d for d in e.M['kiln']['doors']}
    s = Snap(T0).bit(P['push_done'], 0)
    for d in D.values():
        s.bit(d['closed'])
    e.kiln.update(s.build(T0))
    return e, P, D, s


def test_car_in_is_counted_when_ph1_opens_after_the_third_push(tmp_path):
    e, P, D, s = _kiln(tmp_path)
    t = T0 + 1
    t = door(e, s, t, D['PH1'])                       # door opened by hand before: not a car
    for _ in range(3):
        t = push(e, s, t, P)
    assert count(e, 'wagons') == 0                    # 3 pushes done, the car is not in yet
    t = door(e, s, t, D['PH1'])
    assert count(e, 'wagons') == 1
    t = door(e, s, t, D['PH1'])                       # opened again without pushes: no new car
    assert count(e, 'wagons') == 1


def test_car_out_is_counted_when_ph4_opens_after_the_second_push_of_each_car(tmp_path):
    # site: PH4 opens after the 2nd push of each car – one car out per 3 pushes, not one every 2 pushes
    e, P, D, s = _kiln(tmp_path)
    t = T0 + 1
    t = push(e, s, t, P)
    t = door(e, s, t, D['PH4'])                       # 1st push of the car: not a car out
    assert count(e, 'wagons_out') == 0
    t = push(e, s, t, P)
    t = door(e, s, t, D['PH4'])                       # 2nd push: a car comes out
    assert count(e, 'wagons_out') == 1
    t = push(e, s, t, P)
    t = push(e, s, t, P)
    t = door(e, s, t, D['PH4'])                       # 3rd and 1st push of the next car: no car yet
    assert count(e, 'wagons_out') == 1
    t = push(e, s, t, P)
    t = door(e, s, t, D['PH4'])
    assert count(e, 'wagons_out') == 2


def test_missed_door_opening_is_not_lost(tmp_path):
    # BrickMon down while PH1 opened: the car is counted at the next 3rd push instead
    e, P, D, s = _kiln(tmp_path)
    t = T0 + 1
    for _ in range(6):
        t = push(e, s, t, P)
    assert count(e, 'wagons') == 1
    t = door(e, s, t, D['PH1'])
    assert count(e, 'wagons') == 2


def test_report_summary_has_cars_out(tmp_path):
    e, P, D, s = _kiln(tmp_path)
    t = T0 + 1
    for _ in range(2):
        t = push(e, s, t, P)
    t = door(e, s, t, D['PH4'])
    assert e.kiln.summary(T0, t + 10)['wagons_out'] == 1
