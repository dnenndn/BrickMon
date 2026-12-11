"""Pillar tracker – follows the gripper's layer counter so every pillar gets a record:
when it started, each layer, when it was finished / pushed, how many layers it got against the recipe,
and whether it was built inside one shift or carried over a shift change.

machine.json  "pillars": {
    "layers":  "DB500.DBW108",      layer counter of the pillar being built
    "target":  "DB990.DBW302",      recipe: layers per pillar
    "done":    "M6.2",              optional: rising edge = pillar pushed / finished (B2 push, B3 end of cycle)
    "per_unit": 1,                  pillars built at the same time (B3: 2)
    "default_target": 10,           used while the recipe word reads 0
    "expected_layers": 10,          site knowledge (B12 pillar = 10 layers): alert when the PLC recipe differs
    "unit": "pillar"                name of one unit in texts
}
Status of a record:
    complete    reached the recipe layers and was pushed / finished
    incomplete  pushed / finished with fewer layers than the recipe          -> alert
    abandoned   counter reset (new pillar started) before the recipe layers  -> alert
    open        still being built
A record that started in one shift and ended in another has crossed = 1 and the layers placed before
the shift change in layers_before.
"""
import json
import logging
import time

log = logging.getLogger('pillars')

SCHEMA = """
CREATE TABLE IF NOT EXISTS pillars(id INTEGER PRIMARY KEY, start REAL, end REAL, layers INTEGER, target INTEGER,
    status TEXT, per_unit INTEGER, start_shift REAL, end_shift REAL, crossed INTEGER, layers_before INTEGER,
    joined INTEGER, layer_ts TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS ix_pillars_end ON pillars(end);
"""


class PillarTracker:
    def __init__(self, eng):
        self.eng = eng
        self.P = dict(eng.M.get('pillars') or {})
        pc = eng.cfg.get('pillars', {})
        self.P.update({k: v for k, v in pc.items() if k in ('layers', 'target', 'done', 'per_unit', 'default_target',
                                                             'expected_layers', 'notify', 'severity', 'enabled',
                                                             'near_missing', 'wagon_sensors', 'wagon_stroke')})
        self.recipe_warned = None
        self.enabled = bool(self.P.get('layers')) and self.P.get('enabled', True)
        if not self.enabled:
            return
        with eng.hist.lock:
            eng.hist.db.executescript(SCHEMA)
            cols = [r[1] for r in eng.hist.db.execute('PRAGMA table_info(pillars)')]
            if 'wagon_slots' not in cols:
                eng.hist.db.execute('ALTER TABLE pillars ADD COLUMN wagon_slots TEXT')
            eng.hist.db.commit()
        if not eng.hist.kv_get('pillars_fix_late_eoc_v1'):
            self._drop_false_one_layer_records()
            eng.hist.kv_set('pillars_fix_late_eoc_v1', 1)
        if not eng.hist.kv_get('pillars_fix_late_eoc_v2'):
            # the end of cycle can come long after the counter drop (break at the start of a shift: 33 min seen)
            self._drop_false_one_layer_records(window=4 * 3600)
            eng.hist.kv_set('pillars_fix_late_eoc_v2', 1)
        if not eng.hist.kv_get('pillars_fix_early_eoc_v1'):
            self._merge_split_pillars()
            eng.hist.kv_set('pillars_fix_early_eoc_v1', 1)
        st = eng.hist.kv_get('pillar_state') or {}
        self.cur = st.get('cur')
        self.wpos = int(st.get('wagon_pos', 0) or 0)       # pillars already on the wagon in progress (counted, B2)
        self.wsync = st.get('wagon_sync')
        self.woff = int(st.get('wagon_off', 0) or 0)       # B3: correction added to the PLC's position (operator / daily reset)
        self.wlast = st.get('wagon_last')                   # B3: last PLC code seen, to notice the daily reset to 0
        # B3: a pair closed by the counter drop whose end-of-cycle bit has not come yet (kept across restarts)
        self.pending_eoc = st.get('pending_eoc')
        from core.wagon_sensor import WagonSensor
        self.ws = WagonSensor(self)   # car sensor study / automatic position (read-only)
        self.last_L = None            # first reading after a start is taken as reference
        self.last_done = None
        self.last_save = 0

    def _drop_false_one_layer_records(self, window=600):
        """Once: remove the '1 layer, pushed short' records made by a late end-of-cycle bit (counter dropped to 0 before
        M410.3): ≤ 1 layer, under 2 min long, starting within 10 min after a complete record."""
        db = self.eng.hist.db
        with self.eng.hist.lock:
            rows = db.execute('SELECT id, start, end, layers, status FROM pillars ORDER BY start').fetchall()
            bad, prev = [], None
            for r in rows:
                i, st, en, L, status = r
                if (status == 'incomplete' and (L or 0) <= 1 and en is not None and en - st < 120 and prev
                        and prev[4] == 'complete' and prev[2] is not None and 0 <= st - prev[2] < window):
                    bad.append(i)
                    continue
                prev = r
            for i in bad:
                db.execute('DELETE FROM pillars WHERE id=?', (i,))
            db.commit()
        return len(bad)

    def _merge_split_pillars(self):
        """Once: an end-of-cycle bit that came before the last layers split one pillar into two records (8/10 then a
        '9/10' that only has layer 9). Merge them: the second starts within 2 min of the first, has more layers and only
        the layers above the first one were logged in it."""
        db = self.eng.hist.db
        n = 0
        with self.eng.hist.lock:
            rows = db.execute('SELECT id, start, end, layers, target, status, layer_ts FROM pillars ORDER BY start').fetchall()
            gone = set()
            for a, b in zip(rows, rows[1:]):
                if a[0] in gone:
                    continue
                if not (a[5] == 'incomplete' and a[2] is not None and b[2] is not None and 0 <= b[1] - a[2] < 120
                        and b[3] and a[3] and b[3] > a[3]):
                    continue
                try:
                    nb = len(json.loads(b[6] or '[]'))
                except ValueError:
                    continue
                if nb > b[3] - a[3]:
                    continue
                try:
                    ts = json.loads(a[6] or '[]') + json.loads(b[6] or '[]')
                except ValueError:
                    ts = []
                st = 'complete' if b[4] and b[3] >= b[4] else ('abandoned' if b[5] == 'abandoned' else 'incomplete')
                db.execute('UPDATE pillars SET end=?, layers=?, status=?, layer_ts=?, note=TRIM(COALESCE(note, \'\') || ?) '
                           'WHERE id=?', (b[2], b[3], st, json.dumps(ts[-60:]), ' merged: end of cycle came before the last layers', a[0]))
                db.execute('DELETE FROM pillars WHERE id=?', (b[0],))
                gone.add(b[0])
                n += 1
            db.commit()
        return n

    # ------------------------------------------------------------------ helpers
    def unit(self):
        return self.P.get('unit') or ('pillar pair' if int(self.P.get('per_unit', 1)) == 2 else 'pillar')

    def _target(self, snap):
        t = snap.get(self.P['target']) if self.P.get('target') else None
        try:
            t = int(t)
        except (TypeError, ValueError):
            t = 0
        return t if 0 < t < 100 else int(self.P.get('default_target', 0) or 0)

    def _new(self, now, L, T, joined=False):
        return {'start': now, 'layers': L, 'max': L, 'target': T, 'layer_ts': [round(now, 1)] if L else [],
                'start_shift': self.eng.shift['start'], 'crossings': [], 'joined': joined, 'note': '',
                'slots': self.slots(self.wagon_done()[0])}

    # ------------------------------------------------------------------ position on the wagon
    def per_wagon(self):
        w = self.P.get('wagon_code') or self.P.get('wagon_count') or {}
        return int(w.get('per_wagon', 3) or 3)

    def wagon_done(self, snap=None):
        """Pillars already on the wagon in progress: from the PLC (B3 FB190 code) or counted by BrickMon (B2)."""
        wc = self.P.get('wagon_code')
        if wc and wc.get('addr'):
            snap = snap or self.eng.snap
            v = snap.get(wc['addr']) if snap else None
            try:
                return (int(v) % int(wc.get('base', 10)) + self.woff) % self.per_wagon(), 'PLC'
            except (TypeError, ValueError):
                return None, 'PLC'
        if self.P.get('wagon_count'):
            return self.wpos % self.per_wagon(), 'count'
        return None, None

    def slots(self, done):
        if done is None:
            return None
        pw = self.per_wagon()
        return [{'wagon': (done + i) // pw, 'slot': (done + i) % pw + 1} for i in range(int(self.P.get('per_unit', 1)))]

    def _track_wagon_code(self, snap):
        """B3: the PLC sets its day counter (DB190.Attuale_giorno) to 0 at the start of shift 1 (FB190 network 9) and
        forgets the pillars already on the wagon: carry them into the correction."""
        wc = self.P.get('wagon_code')
        if not (wc and wc.get('addr')) or snap is None:
            return
        try:
            v = int(snap.get(wc['addr']))
        except (TypeError, ValueError):
            return
        last = self.wlast
        self.wlast = v
        if last is not None and v < last:
            base = int(wc.get('base', 10))
            self.woff = (self.woff + int(last) % base - v % base) % self.per_wagon()
            self.eng.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), 'BrickMon', 'wagon position',
                                  wc['addr'], f'PLC counter reset {last} -> {v}: correction {self.woff}', 'pillar tracker'))
            self._save(force=True)
        elif last != v:
            self._save()

    def set_wagon_position(self, slot, user=''):
        """Operator: the pillar being filled now is pillar <slot> (1..per_wagon) of its wagon."""
        pw = self.per_wagon()
        wc = self.P.get('wagon_code') or {}
        if not (self.P.get('wagon_count') or wc.get('addr')) or not 1 <= int(slot) <= pw:
            raise ValueError('position can only be set on a machine with a wagon position (1..%d)' % pw)
        if wc.get('addr'):
            raw, _ = self.wagon_done()
            if raw is None:
                raise ValueError('no value from the PLC yet – try again when the PLC is connected')
            raw = (raw - self.woff) % pw
            self.woff = (int(slot) - 1 - raw) % pw
        self.wpos = int(slot) - 1
        self.wsync = {'ts': time.time(), 'user': user, 'slot': int(slot)}
        if self.cur is not None:
            self.cur['slots'] = self.slots(self.wpos)
        self.eng.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user, 'wagon position', '', str(slot), 'pillar tracker'))
        self._save(force=True)

    def _save(self, force=False):
        now = time.time()
        if force or now - self.last_save > 20:
            self.eng.hist.kv_set('pillar_state', {'cur': self.cur, 'wagon_pos': self.wpos, 'wagon_sync': self.wsync,
                                                  'wagon_off': self.woff, 'wagon_last': self.wlast,
                                                  'pending_eoc': self.pending_eoc})
            self.last_save = now

    def _close(self, status, end, note='', how=''):
        c = self.cur
        self.cur = None
        if not c:
            return
        # kept for a short while: an end-of-cycle bit can come before the last layers of the same pillar (site 09-12:
        # end of cycle at 8/10, then layer 9 on the same pair) – then the record is re-opened, see update()
        self.last_closed = {'rec': dict(c), 'status': status, 'end': end, 'how': how,
                            'wpos': self.wpos} if how == 'done' else None
        cr = c.get('crossings') or []
        lb = cr[0]['layers_before'] if cr else None
        self.eng.hist.execute(
            'INSERT INTO pillars(start,end,layers,target,status,per_unit,start_shift,end_shift,crossed,layers_before,joined,'
            'layer_ts,note,wagon_slots) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (c['start'], end, c['max'], c['target'], status, int(self.P.get('per_unit', 1)), c['start_shift'],
             self.eng.shift['start'], 1 if cr else 0, lb, 1 if c.get('joined') else 0, json.dumps(c['layer_ts'][-60:]),
             (c.get('note', '') + ' ' + note).strip(), json.dumps(c.get('slots'))))
        if status in ('complete', 'incomplete') and self.P.get('wagon_count'):
            self.wpos = (self.wpos + int(self.P.get('per_unit', 1))) % self.per_wagon()   # pushed: next position
        if status in ('incomplete', 'abandoned'):
            what = (f'{self.unit().capitalize()} pushed with {c["max"]}/{c["target"]} layers' if status == 'incomplete'
                    else f'{self.unit().capitalize()} left with {c["max"]}/{c["target"]} layers – a new one was started')
            self.eng.event_alarm('PILLAR_' + status.upper(), what, self.P.get('severity', 'warning'), 'Production',
                                 hint=f'started {time.strftime("%H:%M", time.localtime(c["start"]))}, '
                                      f'layer counter {self.P["layers"]}, recipe {self.P.get("target")}',
                                 notify=self.P.get('notify', True))
        self._save(force=True)

    # ------------------------------------------------------------------ every poll
    def update(self, snap):
        if not self.enabled:
            return
        self._track_wagon_code(snap)
        self.ws.update(snap)
        now = snap.ts
        L = snap.get(self.P['layers'])
        if L is None:
            return
        try:
            L = int(L)
        except (TypeError, ValueError):
            return
        T = self._target(snap)
        done = snap.get(self.P['done']) if self.P.get('done') else None
        # recipe check: the layer count in the PLC recipe against what the site says a pillar must have
        exp = int(self.P.get('expected_layers') or 0)
        if exp and T and T != exp and self.recipe_warned != T:
            self.recipe_warned = T
            self.eng.event_alarm('PILLAR_RECIPE', f'Recipe asks for {T} layers per pillar – expected {exp}',
                                 self.P.get('severity', 'warning'), 'Production', hold_s=1800,
                                 hint=f'recipe word {self.P.get("target")} = {T}; expected_layers = {exp} in config.toml '
                                      f'(change it when another format is produced)', notify=self.P.get('notify', True))
        elif exp and T == exp:
            self.recipe_warned = None
        if self.last_L is None:
            self.last_L, self.last_done = L, done
            if self.cur is None and L > 0:
                self.cur = self._new(now, L, T, joined=True)     # monitoring started in the middle of a pillar
            elif self.cur is not None and L < self.cur['max']:
                self._close('abandoned' if self.cur['max'] < (self.cur['target'] or 999) else 'complete', now,
                            'counter was reset while BrickMon was not running')
                if L > 0:
                    self.cur = self._new(now, L, T, joined=True)
            return
        if self.cur is not None and T:
            self.cur['target'] = T
        if L > self.last_L:
            lc = getattr(self, 'last_closed', None)
            if (self.cur is None and lc and self.last_L >= 2 and L == self.last_L + 1 and self.last_L >= lc['rec']['max']
                    and now - lc['end'] < 3600):
                # the counter goes on from where the closed pillar stopped (no drop to 0/1): the end-of-cycle bit came
                # too early, this is the same pillar – re-open it and remove the record written at that bit
                self.last_closed = None
                self.eng.hist.execute('DELETE FROM pillars WHERE start=? AND end=?', (lc['rec']['start'], lc['end']))
                self.wpos = lc['wpos']                       # B2: the push did not happen, back to its position
                self.cur = lc['rec']
                self.cur['note'] = (self.cur.get('note', '') + f' end of cycle at {lc["rec"]["max"]} layers before the last '
                                    'layers – same pillar').strip()
                self.cur['layers'] = L
                self.cur['max'] = max(self.cur['max'], L)
                self.cur['layer_ts'].append(round(now, 1))
                self._save(force=True)
                self.last_L, self.last_done = L, done
                return
            if self.cur is None:
                self.cur = self._new(now, L, T)
                if L - self.last_L > 1:
                    self.cur['note'] = f'counter jumped {self.last_L}→{L}'
            else:
                if L - self.last_L > 1:
                    self.cur['note'] = (self.cur.get('note', '') + f' counter jumped {self.last_L}→{L}').strip()
                self.cur['layers'] = L
                self.cur['max'] = max(self.cur['max'], L)
                self.cur['layer_ts'].append(round(now, 1))
            if not self.P.get('done') and self.cur['target'] and self.cur['max'] >= self.cur['target']:
                self._close('complete', now)      # no finish signal: full = finished
            self._save(force=True)
        # finished / pushed (rising edge) – after the layer update of this poll, before a counter reset
        if done is not None and done and not self.last_done:
            self.ws.pushed(snap)
        if done is not None and done and not self.last_done and self.cur is not None:
            c = self.cur
            late = self.pending_eoc
            if c['max'] <= 1 and late and now - late < 12 * 3600:
                # B3: the layer counter dropped before the end-of-cycle bit; this end of cycle belongs to the pair
                # that was just finished, not to the 1 layer the counter shows now (that is layer 1 of the next pair).
                # It can come long after the drop (break at the start of a shift: 33 min seen on site).
                self.pending_eoc = None
                c['note'] = (c.get('note', '') + ' late end-of-cycle of the previous pair ignored').strip()
                self._save(force=True)
            elif c['target'] and c['max'] < c['target']:
                self._close('incomplete', now, how='done')
            else:
                self._close('complete', now, how='done')
            self.pending_eoc = None
        elif done is not None and done and not self.last_done and self.cur is None:
            self.pending_eoc = None           # the end of cycle of the pair closed by the counter drop
            self._save(force=True)
        if L < self.last_L:
            if self.cur is not None:
                c = self.cur
                if c['target'] and c['max'] < c['target']:
                    self._close('abandoned', now)
                else:
                    self._close('complete', c['layer_ts'][-1] if c['layer_ts'] else now)
                    self.pending_eoc = now if self.P.get('done') else None   # its end-of-cycle bit may still come
                    self._save(force=True)
            if L > 0:
                self.cur = self._new(now, L, T)
                self._save(force=True)
        self.last_L, self.last_done = L, done
        self._save()

    def wagon_at_now(self):
        """Positions on the wagon (1..per_wagon) of the pillar(s) being filled now, or of the next one when none is."""
        done, src = self.wagon_done()
        if done is None:
            return None
        sl = (self.cur or {}).get('slots') if src != 'PLC' else None
        sl = sl or self.slots(done)
        return {'slots': [s['slot'] for s in sl], 'per_wagon': self.per_wagon(), 'source': src}

    # ------------------------------------------------------------------ shift change
    def shift_change(self, old, new):
        if not self.enabled:
            return
        c = self.cur
        state = {'layers': c['max'], 'target': c['target'], 'since': c['start']} if c else None
        wag = self.wagon_at_now()
        rec = self.eng.hist.kv_get(f'pillar_shift@{int(old["start"])}') or {}
        rec['end'] = state
        rec['end_wagon'] = wag
        self.eng.hist.kv_set(f'pillar_shift@{int(old["start"])}', rec)
        self.eng.hist.kv_set(f'pillar_shift@{int(new["start"])}', {'begin': state, 'begin_wagon': wag})
        if c:
            c['crossings'].append({'at': old['end'], 'layers_before': c['max']})
            self._save(force=True)

    # ------------------------------------------------------------------ live: the pillar being built now
    def current(self, snap=None):
        if not self.enabled:
            return None
        snap = snap or self.eng.snap
        L = snap.get(self.P['layers']) if snap else None
        T = self._target(snap) if snap else 0
        c = self.cur
        now = time.time()
        out = {'unit': self.unit(), 'per_unit': int(self.P.get('per_unit', 1)), 'layers': L, 'target': T or (c or {}).get('target'),
               'addr': self.P['layers'], 'target_addr': self.P.get('target'), 'building': bool(c)}
        done, src = self.wagon_done(snap)
        if done is not None:
            sl = (c or {}).get('slots') or self.slots(done)
            if src == 'PLC' and c is None:
                sl = self.slots(done)
            wc = self.P.get('wagon_code') or {}
            out['wagon'] = {'per_wagon': self.per_wagon(), 'done_on_wagon': sl[0]['slot'] - 1 if sl else done,
                            'slots': sl, 'settable': True, 'sync': self.wsync,
                            'source': (f'PLC {wc.get("addr")} (units digit = pillars already on the wagon'
                                       + (f', corrected by +{self.woff}' if self.woff else '') + ')') if src == 'PLC'
                            else 'BrickMon’s own count of the pushes (no wagon position in this PLC) – set it once if it is wrong'}
        if c:
            ts = c.get('layer_ts') or []
            gaps = [b - a for a, b in zip(ts, ts[1:]) if 0 < b - a < 3600]
            avg = sum(gaps[-6:]) / len(gaps[-6:]) if gaps else None
            left = max(0, (out['target'] or 0) - (L or c['max']))
            out.update({'start': c['start'], 'elapsed_s': round(now - c['start']), 'last_layer_ts': ts[-1] if ts else None,
                        'since_last_layer_s': round(now - ts[-1]) if ts else None, 'avg_layer_s': round(avg) if avg else None,
                        'eta_s': round(avg * left) if avg and left else None,
                        'crossed': bool(c.get('crossings')),
                        'layers_before_shift': c['crossings'][-1]['layers_before'] if c.get('crossings') else None,
                        'joined': bool(c.get('joined'))})
        return out

    # ------------------------------------------------------------------ queries (web / report)
    def query(self, t0, t1):
        if not self.enabled:
            return None
        db = self.eng.hist.reader()
        rows = db.execute(
            'SELECT id,start,end,layers,target,status,per_unit,start_shift,end_shift,crossed,layers_before,joined,layer_ts,note,wagon_slots '
            'FROM pillars WHERE end >= ? AND start <= ? ORDER BY start', (t0, t1)).fetchall()
        keys = ['id', 'start', 'end', 'layers', 'target', 'status', 'per_unit', 'start_shift', 'end_shift', 'crossed',
                'layers_before', 'joined', 'layer_ts', 'note', 'wagon_slots']
        out = []
        for r in rows:
            d = dict(zip(keys, tuple(r)))
            d['layer_ts'] = json.loads(d['layer_ts'] or '[]')
            d['wagon_slots'] = json.loads(d['wagon_slots']) if d.get('wagon_slots') else None
            out.append(d)
        c = self.cur
        if c and c['start'] <= t1:
            out.append({'id': None, 'start': c['start'], 'end': None, 'layers': c['max'], 'target': c['target'],
                        'status': 'open', 'per_unit': int(self.P.get('per_unit', 1)), 'start_shift': c['start_shift'],
                        'end_shift': None, 'crossed': 1 if c['crossings'] else 0,
                        'layers_before': c['crossings'][0]['layers_before'] if c['crossings'] else None,
                        'joined': 1 if c.get('joined') else 0, 'layer_ts': c['layer_ts'][-60:], 'note': c.get('note', ''),
                        'wagon_slots': c.get('slots')})
            if c['crossings']:
                out[-1]['end_shift'] = c['crossings'][0]['at']
        near = int(self.P.get('near_missing', 2) or 0)
        for d in out:
            d['category'] = self.category(d, t0, t1)
            # pushed only 1–2 layers short (8/10, 9/10): counted as a finished pillar, shown in its own colour
            if (d['category'] == 'incomplete' and near and d['target'] and d['layers']
                    and 0 < d['target'] - d['layers'] <= near):
                d['category'] = 'near'
            end = d['end'] or time.time()
            d['fill_s'] = round(end - d['start'], 1)
            d['pillars'] = d['per_unit'] if d['status'] == 'complete' or d['category'] == 'near' else 0
            # part of the fill time that falls inside the window (a carried pillar is only partly this shift's work)
            d['fill_in_window_s'] = round(max(0, min(end, t1) - max(d['start'], t0)), 1)
            d['cross_at'] = (d['end_shift'] if d['end_shift'] and d['end_shift'] > d['start'] else None) if d['crossed'] else None
        shifts = {}
        for k, v in db.execute("SELECT k, v FROM kv WHERE k LIKE 'pillar_shift@%'").fetchall():
            ts = int(k.split('@')[1])
            if t0 - 60 <= ts <= t1:
                shifts[ts] = json.loads(v)
        db.close()
        cats = {}
        for d in out:
            cats[d['category']] = cats.get(d['category'], 0) + 1
        done = [d for d in out if d['status'] == 'complete' and d['category'] == 'full']
        return {'unit': self.unit(), 'per_unit': int(self.P.get('per_unit', 1)), 'per_wagon': self.per_wagon(),
                'items': out, 'shifts': shifts,
                'counts': cats, 'pillars_complete': sum(d['pillars'] for d in out if d['end'] and t0 <= d['end'] <= t1),
                'median_fill_s': sorted(d['fill_s'] for d in done)[len(done) // 2] if done else None,
                'signals': {k: self.P.get(k) for k in ('layers', 'target', 'done')}}

    def wagons(self, t0, t1, pd=None):
        """Kiln wagons from the finished pillars (see wagon_split), None when this machine has no pillar tracking."""
        if not self.enabled:
            return None
        pd = pd or self.query(t0, t1)
        return wagon_split(pd, t0) if pd else None

    @staticmethod
    def category(d, t0, t1):
        """full: built completely inside the window · carried_in: started before the window (shift) and finished in it
        · carried_out: still unfinished at the end of the window · incomplete / abandoned · open (now)"""
        if d['status'] in ('incomplete', 'abandoned'):
            return d['status']
        if d['status'] == 'open':
            return 'open' if t1 >= time.time() - 120 else 'carried_out'
        if d['end'] > t1:
            return 'carried_out'
        if d['start'] < t0 or d.get('crossed'):
            return 'carried_in'
        return 'full'


def _frac(n, per):
    return f'{n}/{per}'


def wagon_split(pd, start):
    """Kiln wagons from the pillars finished in a window: N pillars / pillars per wagon, split into the end of the
    wagon that was being filled when the window started (lead), complete wagons (full) and the start of the wagon
    still being filled at the end (tail). The position at the start comes from the shift change record, else from
    the first pillar finished in the window. Returns text '11 1/3' and detail '1/3 + 10 + 2/3'."""
    per = int(pd.get('per_wagon') or 3)
    n = int(pd.get('pillars_complete') or 0)
    rec = (pd.get('shifts') or {}).get(int(start)) or {}
    bw = rec.get('begin_wagon') or next((v.get('begin_wagon') for k, v in sorted((pd.get('shifts') or {}).items())
                                         if v.get('begin_wagon')), None)
    first = None
    if bw and bw.get('slots'):
        first = int(bw['slots'][0])
    else:
        it = next((p for p in sorted(pd.get('items') or [], key=lambda p: p.get('end') or 9e18)
                   if p.get('wagon_slots') and (p.get('end') or 0) >= start), None)
        if it:
            s0 = it['wagon_slots'][0]
            first = int(s0['slot'] if isinstance(s0, dict) else s0)
    before = (first - 1) % per if first else 0          # pillars already on the wagon at the start
    lead = min(n, (per - before) % per)
    rest = n - lead
    full, tail = divmod(rest, per)
    whole, part = divmod(n, per)
    text = f'{whole}' + (f' {_frac(part, per)}' if part else '')
    if whole == 0 and part:
        text = _frac(part, per)
    parts = ([_frac(lead, per)] if lead else []) + ([str(full)] if full else []) + ([_frac(tail, per)] if tail else [])
    return {'pillars': n, 'per_wagon': per, 'start_position': first, 'lead': lead, 'full': full, 'tail': tail,
            'thirds': n, 'text': text, 'detail': ' + '.join(parts) or '0'}
