"""B3 déchargeur: the layer counter (DB40.DBW260) sometimes drops to 0 before the end-of-cycle bit M410.3, then shows 1,
and M410.3 comes right after. That end-of-cycle belongs to the pillar pair just finished – it must not be recorded as a
new pair pushed with 1 layer of 10 (seen on site: '1/10' bars a minute or two after a full pair)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import Snap, engine, T0  # noqa: E402


def feed(e, s, t, layers, done=0):
    P = e.M['pillars']
    s.word(P['layers'], layers).word(P['target'], 10).bit(P['done'], done)
    snap = s.build(t)
    e.pillars.update(snap)
    return t + 30


def rows(e):
    e.pillars.eng.hist.flush()
    return e.hist.db.execute('SELECT layers, status FROM pillars ORDER BY id').fetchall()


def test_end_of_cycle_after_a_counter_drop_closes_nothing_new(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = feed(e, s, T0, 0)
    for L in range(1, 11):
        t = feed(e, s, t, L)
    t = feed(e, s, t, 0)            # counter drops to 0 before the end of cycle (22:51:25 on site)
    t = feed(e, s, t + 90, 1)       # then shows 1 (22:52:58)
    t = feed(e, s, t, 1, done=1)    # end of cycle M410.3 (22:52:59) – belongs to the 10-layer pair
    t = feed(e, s, t, 1, done=0)
    for L in range(2, 11):          # the next pair builds normally
        t = feed(e, s, t, L)
    t = feed(e, s, t, 10, done=1)
    r = rows(e)
    assert [x for x in r if x[0] == 1] == [], r
    assert [x[1] for x in r] == ['complete', 'complete']


def test_a_real_short_pair_pushed_is_still_flagged(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = feed(e, s, T0, 0)
    for L in range(1, 11):
        t = feed(e, s, t, L)
    t = feed(e, s, t, 10, done=1)   # normal end of cycle
    t = feed(e, s, t, 1, done=0)    # counter wraps to 1 = first layer of the next pair
    for L in range(2, 5):
        t = feed(e, s, t, L)
    t = feed(e, s, t, 4, done=1)    # pushed with 4 layers
    assert [x[1] for x in rows(e)] == ['complete', 'incomplete']


def test_old_false_one_layer_records_are_removed_once(tmp_path):
    from core.pillars import PillarTracker
    e = engine(tmp_path, 'B3/dechargeur')
    db = e.hist.db
    ins = 'INSERT INTO pillars(start, end, layers, target, status, per_unit) VALUES(?,?,?,?,?,2)'
    db.execute(ins, (T0, T0 + 1200, 10, 10, 'complete'))
    db.execute(ins, (T0 + 1290, T0 + 1291, 1, 10, 'incomplete'))     # the false one, 90 s after
    db.execute(ins, (T0 + 1500, T0 + 2700, 10, 10, 'complete'))
    db.execute(ins, (T0 + 2800, T0 + 3600, 4, 10, 'incomplete'))     # a real short pair: kept
    db.commit()
    e.hist.kv_set('pillars_fix_late_eoc_v1', 0)                       # as on a plant PC that ran the old version
    PillarTracker(e)
    PillarTracker(e)                                                   # second start: nothing more removed
    assert [r[0] for r in db.execute('SELECT layers FROM pillars ORDER BY start')] == [10, 10, 4]


def _full_pair_then_drop(e, s, t):
    for L in range(1, 11):
        t = feed(e, s, t, L)
    return feed(e, s, t, 0)        # counter drops to 0 before the end of cycle


def test_end_of_cycle_33_min_after_the_counter_drop(tmp_path):
    # on site 02-12: pair finished 06:44:52, end of cycle only at 07:18:24 (break at the start of the shift)
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = _full_pair_then_drop(e, s, feed(e, s, T0, 0))
    t = feed(e, s, t + 2000, 1)
    t = feed(e, s, t, 1, done=1)
    t = feed(e, s, t, 1, done=0)
    assert [x for x in rows(e) if x[0] == 1] == [], rows(e)


def test_late_end_of_cycle_remembered_across_a_restart(tmp_path):
    from core.pillars import PillarTracker
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = _full_pair_then_drop(e, s, feed(e, s, T0, 0))
    e.pillars = PillarTracker(e)        # BrickMon restarted (service restart, update) before the end of cycle
    t = feed(e, s, t + 300, 1)
    t = feed(e, s, t, 1, done=1)
    t = feed(e, s, t, 1, done=0)
    assert [x for x in rows(e) if x[0] == 1] == [], rows(e)


def test_old_false_records_after_a_long_pause_are_removed(tmp_path):
    from core.pillars import PillarTracker
    e = engine(tmp_path, 'B3/dechargeur')
    db = e.hist.db
    ins = 'INSERT INTO pillars(start, end, layers, target, status, per_unit) VALUES(?,?,?,?,?,2)'
    db.execute(ins, (T0, T0 + 1200, 10, 10, 'complete'))
    db.execute(ins, (T0 + 3212, T0 + 3212, 1, 10, 'incomplete'))     # 33 min after: the old window (10 min) missed it
    db.commit()
    e.hist.kv_set('pillars_fix_late_eoc_v2', 0)
    PillarTracker(e)
    assert [r[0] for r in db.execute('SELECT layers FROM pillars ORDER BY start')] == [10]


def test_pairs_pushed_with_8_or_9_layers_count_as_finished_with_their_own_colour(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = feed(e, s, T0, 0)
    for short in (9, 8, 7):
        for L in range(1, short + 1):
            t = feed(e, s, t, L)
        t = feed(e, s, t, short, done=1)
        t = feed(e, s, t, short, done=0)
        t = feed(e, s, t, 0)
    e.hist.flush()
    pd = e.pillars.query(T0 - 10, t + 10)
    cats = [p['category'] for p in pd['items'] if p['end']]
    assert cats == ['near', 'near', 'incomplete']
    assert pd['pillars_complete'] == 4               # 2 pairs × 2 pillars; the 7/10 pair is not counted
    assert pd['counts'].get('near') == 2 and pd['counts'].get('incomplete') == 1
    from core.report import PCAT
    assert 'near' in PCAT and PCAT['near'][0] not in (PCAT['full'][0], PCAT['incomplete'][0])


def test_end_of_cycle_before_the_last_layers_does_not_split_the_pair(tmp_path):
    # site 09-12 19:30: end of cycle came at 8/10, the gripper then laid layers 9 (and 10) on the same pair:
    # BrickMon showed 8/10 then a separate 9/10 bar
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = feed(e, s, T0, 0)
    for L in range(1, 9):
        t = feed(e, s, t, L)
    t = feed(e, s, t, 8, done=1)
    t = feed(e, s, t, 8, done=0)
    t = feed(e, s, t, 9)
    t = feed(e, s, t, 10)
    t = feed(e, s, t, 0)                 # counter drop = pair finished
    r = rows(e)
    assert r == [(10, 'complete')], r


def test_a_real_push_followed_by_a_new_pair_is_not_merged(tmp_path):
    e = engine(tmp_path, 'B3/dechargeur')
    s = Snap(T0)
    t = feed(e, s, T0, 0)
    for L in range(1, 11):
        t = feed(e, s, t, L)
    t = feed(e, s, t, 10, done=1)
    t = feed(e, s, t, 0, done=0)
    for L in range(1, 4):
        t = feed(e, s, t, L)
    assert rows(e) == [(10, 'complete')]


def test_old_split_pairs_are_merged_once(tmp_path):
    import json as _j
    from core.pillars import PillarTracker
    e = engine(tmp_path, 'B3/dechargeur')
    db = e.hist.db
    ins = 'INSERT INTO pillars(start, end, layers, target, status, per_unit, layer_ts) VALUES(?,?,?,?,?,2,?)'
    db.execute(ins, (T0, T0 + 1500, 8, 10, 'incomplete', _j.dumps([T0 + 100 * i for i in range(8)])))
    db.execute(ins, (T0 + 1560, T0 + 1700, 9, 10, 'incomplete', _j.dumps([T0 + 1560])))   # layer 9 only = same pair
    db.execute(ins, (T0 + 1800, T0 + 3000, 10, 10, 'complete', _j.dumps([T0 + 1800 + 100 * i for i in range(10)])))
    db.commit()
    e.hist.kv_set('pillars_fix_early_eoc_v1', 0)
    PillarTracker(e)
    r = db.execute('SELECT layers, status, start, end FROM pillars ORDER BY start').fetchall()
    assert [(x[0], x[1]) for x in r] == [(9, 'near_merged'), (10, 'complete')] or \
        [(x[0], x[1]) for x in r] == [(9, 'incomplete'), (10, 'complete')]
    assert r[0][2] == T0 and r[0][3] == T0 + 1700
