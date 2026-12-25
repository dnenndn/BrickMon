"""Re-check the stops and production already stored with today's rules (tools/fix_history.py).

Stops:
  - left open by a restart                         -> closed when BrickMon last saw the machine (Engine start-up)
  - cause = alarm / movement of another zone       -> 'operator/no alarm' ("no alarm of this zone")
  - cause = alarm already on when the zone started -> 'operator/no alarm'
  - [breakdowns] push_dropout alarm at a push      -> 'push' (if it lasted no longer than max_s)
  - [breakdowns] follow: follower stopping with the lead group -> 'follows'
  - [breakdowns] line_off_after_min: long stop, no group running, no alarm / only line_off_causes -> 'line off'
Production:
  - coded counter (B3 FB190) jumps larger than one cycle, not marked catch-up -> removed
"""
import re


def _states_run(db, grp, t0, t1):
    """RUN periods of a group overlapping [t0, t1]."""
    return db.execute("SELECT start, end FROM states WHERE grp=? AND state='RUN' AND end>? AND start<?",
                      (grp, t0, t1)).fetchall()


def reclassify(eng, apply=False):
    db = eng.hist.db
    out = {'cause_other_zone': 0, 'cause_already_on': 0, 'push': 0, 'follows': 0, 'line_off': 0,
           'production_rows_removed': 0, 'production_removed': {}, 'micro': 0}
    groups = {g['n']: g for g in eng.groups()}
    areas = {g.get('area') for g in groups.values()}
    cyl_area = {c['index']: c.get('area') for c in eng.M.get('cylinders', [])}
    bd = eng._bd_cfg()
    pc = bd.get('push_dropout') or {}
    push_alarms = set(pc.get('alarms') or [])
    tag_ids = {a: i for i, a in db.execute('SELECT id, addr FROM tags')}
    push_tags = [tag_ids[b] for b in pc.get('bits') or [] if b in tag_ids]
    fc = bd.get('follow') or {}
    thr = float(bd.get('line_off_after_min', 0) or 0) * 60
    rx = re.compile(bd.get('line_off_causes') or r'^(DP\d+M|PN\d+)$')
    changed = []

    def set_stop(sid, kind, key, text, what):
        out[what] += 1
        changed.append(sid)
        if apply:
            db.execute('UPDATE stops SET kind=?, cause_key=?, cause_text=? WHERE id=?', (kind, key, text, sid))

    ms = float(bd.get('min_stop_s', 0) or 0)
    if ms > 0:                                   # short stops -> micro-stops
        short = db.execute('SELECT id, grp, start, end FROM stops WHERE end IS NOT NULL AND end - start < ?', (ms,)).fetchall()
        out['micro'] = len(short)
        if apply and short:
            db.execute('CREATE TABLE IF NOT EXISTS micro_stops(ts REAL, grp INTEGER, dur REAL)')
            db.executemany('INSERT INTO micro_stops VALUES(?,?,?)', [(r[2], r[1], round(r[3] - r[2], 1)) for r in short])
            db.executemany('DELETE FROM breakdowns WHERE stop_id=?', [(r[0],) for r in short])
            db.executemany('DELETE FROM stops WHERE id=?', [(r[0],) for r in short])
    rows = db.execute('SELECT id, grp, start, end, kind, cause_key, cause_text FROM stops WHERE end IS NOT NULL '
                      + ('AND end - start >= ? ' if ms > 0 and not apply else '') + 'ORDER BY start',
                      (ms,) if ms > 0 and not apply else ()).fetchall()
    stops = [dict(zip(('id', 'grp', 'start', 'end', 'kind', 'key', 'text'), r)) for r in rows]
    for s in stops:
        g = groups.get(s['grp'])
        if g is None or s['kind'] != 'fault' or not s['key']:
            continue
        k = s['key']
        wrong = False
        d = eng.alarm_defs.get(k)
        if d is not None and not eng._alarm_for_group(d, g):
            wrong = True
        m = re.match(r'^CYL(\d+)(UP|DN)$', k)
        if m:
            a = cyl_area.get(int(m.group(1)))
            if a and a in areas and a != g.get('area'):
                wrong = True
        if wrong:
            set_stop(s['id'], 'operator/no alarm', '', f'No alarm of this zone (was: {s["text"]})', 'cause_other_zone')
            s.update(kind='operator/no alarm', key='')
            continue
        if d is not None:
            al = db.execute('SELECT start FROM alarms WHERE key=? AND start<=? AND (end IS NULL OR end>=?) '
                            'ORDER BY start DESC LIMIT 1', (k, s['start'] + 6, s['start'] - 2)).fetchone()
            run = db.execute("SELECT start FROM states WHERE grp=? AND state='RUN' AND end BETWEEN ? AND ? "
                             "ORDER BY end DESC LIMIT 1", (s['grp'], s['start'] - 5, s['start'] + 5)).fetchone()
            if al and run and al[0] < run[0] - 2:
                set_stop(s['id'], 'operator/no alarm', '', f'No new alarm – {s["text"]} was already on when the zone '
                                                          f'started', 'cause_already_on')
                s.update(kind='operator/no alarm', key='')
                continue
        if k in push_alarms and push_tags:
            q = ','.join('?' * len(push_tags))
            hit = db.execute(f'SELECT 1 FROM events WHERE tag IN ({q}) AND v=1 AND ts BETWEEN ? AND ? LIMIT 1',
                             (*push_tags, s['start'] - float(pc.get('window_s', 60)), s['start'] + 2)).fetchone()
            al = db.execute('SELECT start, end FROM alarms WHERE key=? AND start<=? ORDER BY start DESC LIMIT 1',
                            (k, s['start'] + 6)).fetchone()
            short = al and al[1] and al[1] - al[0] <= float(pc.get('max_s', 120))
            if hit and short:
                text = f'During the push: {d.text if d else k} – short drop-out, not counted as a fault'
                set_stop(s['id'], 'push', '', text, 'push')
                s.update(kind='push', key='')
    if fc.get('lead'):
        lead, win, fol = fc['lead'], float(fc.get('window_s', 60)), set(fc.get('groups') or [])
        lead_starts = [s['start'] for s in stops if s['grp'] == lead]
        title = (groups.get(lead) or {}).get('title') or f'group {lead}'
        import bisect
        lead_starts.sort()
        for s in stops:
            if s['grp'] not in fol or s['kind'] in ('fault', 'follows'):
                continue
            i = bisect.bisect_left(lead_starts, s['start'] - win)
            if i < len(lead_starts) and abs(lead_starts[i] - s['start']) <= win:
                set_stop(s['id'], 'follows', '', f'Stopped with {title}', 'follows')
                s['kind'] = 'follows'
    if thr > 0:
        for s in stops:
            if s['kind'] in ('line off', 'follows') or s['end'] - s['start'] < thr:
                continue
            if s['key'] and not rx.match(s['key']):
                continue
            if any(_states_run(db, n, s['start'] + 60, s['end'] - 60) for n in groups):
                continue
            set_stop(s['id'], 'line off', s['key'] or '', f'Line shut down: no group running for more than '
                                                       f'{round(thr / 60)} min ({s["text"]})', 'line_off')
    # production: coded counter jumps
    for c in eng.prod_counters():
        if c.get('kind') != 'coded':
            continue
        mx = int(c.get('max_step', 1 if c.get('part') == 'wagons' else 4))
        bad = db.execute("SELECT rowid, n FROM production WHERE item=? AND n>? AND (format IS NULL OR format!='catch-up')",
                         (c['key'], mx)).fetchall()
        if bad:
            out['production_rows_removed'] += len(bad)
            out['production_removed'][c['key']] = sum(r[1] for r in bad)
            if apply:
                db.executemany('DELETE FROM production WHERE rowid=?', [(r[0],) for r in bad])
                db.execute('UPDATE counters SET value=value-? WHERE key=?', (sum(r[1] for r in bad), f'prod.{c["key"]}'))
    if apply:
        if changed:
            db.executemany('DELETE FROM breakdowns WHERE stop_id=?', [(i,) for i in changed])   # rebuilt when shown
        db.commit()
    return out


def kiln_cars_out(eng, apply=False):
    """Recount the stored kiln cars out: one per car, after the 2nd push of the car (positions from the cars in,
    counted after each 3rd push), at the exit-door opening that follows that push (or the push itself)."""
    import bisect
    db = eng.hist.db
    try:
        pushes = [r[0] for r in db.execute('SELECT ts FROM kiln_push ORDER BY ts')]
    except Exception:
        return None
    if not pushes or getattr(eng, 'kiln', None) is None:
        return None
    k = eng.kiln
    per, outp = k.per_car, k.out_push
    ins = [r[0] for r in db.execute("SELECT ts FROM production WHERE line='kiln' AND item='wagons' ORDER BY ts")]
    third = sorted({bisect.bisect_right(pushes, t) - 1 for t in ins if bisect.bisect_right(pushes, t) > 0})
    if not third:
        return None
    ref = third[0]                                   # index of a 3rd push: position of push i = (i - ref) % per
    doors = [r[0] for r in db.execute("SELECT ts FROM kiln_door WHERE door=? AND action='open' ORDER BY ts",
                                      (k.out_door or '',))] if k.out_door else []
    new = []
    for i, t in enumerate(pushes):
        if (i - ref) % per != outp:
            continue
        nxt = pushes[i + 1] if i + 1 < len(pushes) else t + 3600
        j = bisect.bisect_right(doors, t)
        new.append(doors[j] if j < len(doors) and doors[j] < nxt else t)
    lo, hi = pushes[0], pushes[-1] + 3600
    before = db.execute("SELECT COALESCE(SUM(n),0) FROM production WHERE line='kiln' AND item='wagons_out' "
                        "AND ts BETWEEN ? AND ?", (lo, hi)).fetchone()[0]
    if apply:
        db.execute("DELETE FROM production WHERE line='kiln' AND item='wagons_out' AND ts BETWEEN ? AND ?", (lo, hi))
        db.executemany('INSERT INTO production VALUES(?,?,?,?,?,?)', [(t, 'kiln', 'wagons_out', 1, '', None) for t in new])
        eng.counters['prod.wagons_out'] = eng.counters.get('prod.wagons_out', 0) - before + len(new)
        db.execute('UPDATE counters SET value=? WHERE key=?', (eng.counters['prod.wagons_out'], 'prod.wagons_out'))
        db.commit()
    return {'before': int(before), 'after': len(new)}


def kiln_probe_errors_reset(eng, apply=False):
    """Error counts of the kiln temperature probes that share their key with a pressure transmitter were mixed
    (an error of one and not the other counted at every read): reset them; from now on they are kept apart."""
    K = eng.M.get('kiln') or {}
    keys = sorted({p['key'] for p in K.get('probes', [])} & {p['key'] for p in K.get('pressures', [])})
    if not keys:
        return {}
    out = {k: int(eng.counters.get(f'kiln:probe:{k}:errors', 0)) for k in keys}
    if apply:
        db = eng.hist.db
        for k in keys:
            eng.counters[f'kiln:probe:{k}:errors'] = 0
            db.execute('UPDATE counters SET value=0 WHERE key=?', (f'kiln:probe:{k}:errors',))
            db.execute("DELETE FROM kiln_stats WHERE key=? AND metric='errors'", (f'probe:{k}',))
        db.commit()
    return out
