"""Wagon sensor study and automatic pile position (B2 / B3 Déchargeur) – read-only.

1. Study: every change of the watched car sensors and every push are recorded (table wsens). study() then tells,
   for each sensor and edge, how many piles go by between two edges. A sensor whose edge comes every `per_wagon`
   piles (3) marks the car change.
2. Automatic position, once a sensor is chosen in config.toml:
       [machines.wagon_sensor]
       auto = { addr = "I1.7", edge = "rise", slot = 1 }      # after this edge the next pile is pile <slot>
   B2 (BrickMon counts the pushes): the position is set to <slot> on every edge.
   B3 (position from the PLC counter DB190): BrickMon warns when the PLC position disagrees; with correct = true it
   also corrects its offset, the PLC itself is never written.
machine.json  "pillars": { "wagon_sensors": [ {"addr": "I1.7", "name": "…"}, … ] }   (watch list, overridable with
[machines.wagon_sensor] watch = ["I1.7", …])
"""
import json
import logging
import time

log = logging.getLogger('wagon_sensor')

SCHEMA = """
CREATE TABLE IF NOT EXISTS wsens(ts REAL, kind TEXT, addr TEXT, val INTEGER, piles INTEGER, pos INTEGER, plc INTEGER);
CREATE INDEX IF NOT EXISTS ix_wsens_ts ON wsens(ts);
"""


class WagonSensor:
    def __init__(self, tracker):
        self.tr = tracker
        self.eng = tracker.eng
        cfg = dict(self.eng.cfg.get('wagon_sensor') or {})
        prof = tracker.P.get('wagon_sensors') or []
        names = {w['addr']: w.get('name', '') for w in prof}
        watch = cfg.get('watch')
        if watch:
            self.watch = [w if isinstance(w, dict) else {'addr': w, 'name': names.get(w, '')} for w in watch]
        else:
            self.watch = [dict(w) for w in prof]
        for w in self.watch:
            if not w.get('name'):
                w['name'] = self.eng.model.sym(w['addr']) if hasattr(self.eng, 'model') and self.eng.model else ''
        self.auto = cfg.get('auto') or None
        if self.auto and not any(w['addr'] == self.auto.get('addr') for w in self.watch):
            self.watch.append({'addr': self.auto['addr'], 'name': ''})
        self.min_gap_s = float(cfg.get('min_gap_s', 20))
        self.enabled = cfg.get('enabled', True) and bool(self.watch)
        self.last = {}
        self.last_auto = 0
        st = self.eng.hist.kv_get('wsens_state') or {}
        self.piles = int(st.get('piles', 0) or 0)
        if self.enabled:
            with self.eng.hist.lock:
                self.eng.hist.db.executescript(SCHEMA)
                self.eng.hist.db.commit()

    # ------------------------------------------------------------------ helpers
    def _pos(self, snap):
        try:
            d, _ = self.tr.wagon_done(snap)
        except Exception:
            d = None
        return d

    def _plc(self, snap):
        wc = self.tr.P.get('wagon_code') or {}
        if not wc.get('addr') or snap is None:
            return None
        try:
            return int(snap.get(wc['addr']))
        except (TypeError, ValueError):
            return None

    def _row(self, ts, kind, addr, val, snap):
        self.eng.hist.execute('INSERT INTO wsens VALUES(?,?,?,?,?,?,?)',
                              (ts, kind, addr, val, self.piles, self._pos(snap), self._plc(snap)))

    # ------------------------------------------------------------------ every poll
    def pushed(self, snap):
        """Called by the pillar tracker at every push / end of cycle (before the position moves on)."""
        if not self.enabled:
            return
        st = {w['addr']: self.last.get(w['addr']) for w in self.watch}
        self._row(snap.ts, 'push', json.dumps(st), None, snap)
        self.piles += int(self.tr.P.get('per_unit', 1))
        self.eng.hist.kv_set('wsens_state', {'piles': self.piles})

    def update(self, snap):
        if not self.enabled or snap is None:
            return
        for w in self.watch:
            a = w['addr']
            v = snap.get(a)
            if v is None:
                continue
            v = 1 if v else 0
            old = self.last.get(a)
            self.last[a] = v
            if old is None or old == v:
                continue
            self._row(snap.ts, 'chg', a, v, snap)
            if self.auto and a == self.auto.get('addr'):
                edge = 'rise' if v else 'fall'
                if edge == self.auto.get('edge', 'rise') and snap.ts - self.last_auto >= self.min_gap_s:
                    self.last_auto = snap.ts
                    self._new_car(snap, a, edge)

    def _new_car(self, snap, addr, edge):
        tr = self.tr
        slot = int(self.auto.get('slot', 1))
        pw = tr.per_wagon()
        want = (slot - 1) % pw
        have = self._pos(snap)
        if have is None or have == want:
            return
        what = f'sensor {addr} ({edge}): new car, pile {slot} next – {"PLC" if tr.P.get("wagon_code") else "count"} said pile {have + 1}'
        if tr.P.get('wagon_code'):
            if self.auto.get('correct'):
                tr.woff = (tr.woff + want - have) % pw
                self._audit(what + ' – corrected')
            else:
                self._audit(what)
            self.eng.event_alarm('WAGON_SENSOR_MISMATCH',
                                 f'Wagon position: the PLC says pile {have + 1} but the car sensor {addr} says a new car '
                                 f'(pile {slot})' + (' – corrected' if self.auto.get('correct') else ''),
                                 'warning', 'Production', hold_s=1800,
                                 hint=f'PLC position {(tr.P.get("wagon_code") or {}).get("addr")}; check the car and set the '
                                      'position on the Production page if the PLC is wrong', notify=False)
        else:
            tr.wpos = want
            if tr.cur is not None:
                tr.cur['slots'] = tr.slots(tr.wpos)
            self._audit(what)
        tr.wsync = {'ts': snap.ts, 'user': f'sensor {addr}', 'slot': slot}
        tr._save(force=True)

    def _audit(self, text):
        self.eng.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)',
                              (time.time(), 'BrickMon', 'wagon position', (self.auto or {}).get('addr', ''), text,
                               'wagon sensor'))

    # ------------------------------------------------------------------ study
    def study(self, t0, t1):
        pw = self.tr.per_wagon()
        out = {'per_wagon': pw, 'per_unit': int(self.tr.P.get('per_unit', 1)), 'auto': self.auto,
               'enabled': self.enabled, 'signals': [], 'pushes': 0, 'piles': 0}
        if not self.enabled:
            return out
        db = self.eng.hist.reader()
        try:
            rows = db.execute('SELECT ts, kind, addr, val, piles, pos, plc FROM wsens WHERE ts BETWEEN ? AND ? ORDER BY ts',
                              (t0, t1)).fetchall()
        finally:
            db.close()
        push = [r for r in rows if r[1] == 'push']
        out['pushes'] = len(push)
        out['piles'] = len(push) * out['per_unit']
        out['from'] = rows[0][0] if rows else None
        for w in self.watch:
            a = w['addr']
            ch = [r for r in rows if r[1] == 'chg' and r[2] == a]
            sig = {'addr': a, 'name': w.get('name', ''), 'changes': len(ch), 'edges': {}}
            for edge, val in (('rise', 1), ('fall', 0)):
                ed = [r for r in ch if r[3] == val]
                # piles between two edges, edges without a push in between merged (sensor bounce)
                piles = [r[4] for r in ed]
                gaps = [b - a2 for a2, b in zip(piles, piles[1:]) if b - a2 > 0]
                pos = {}
                for r in ed:
                    if r[5] is not None:
                        pos[r[5] + 1] = pos.get(r[5] + 1, 0) + 1
                # B3 pushes pairs: a car of 3 piles shows as 2 / 4 piles between edges – average 3
                pu = out['per_unit']
                mode = round(sum(gaps) / len(gaps), 1) if gaps else None
                match = round(100 * sum(1 for g in gaps if abs(g - pw) < pu) / len(gaps)) if gaps else None
                sig['edges'][edge] = {'n': len(ed), 'every_piles': mode, 'match_pct': match,
                                      'gaps': gaps[-30:], 'at_position': pos}
            best = max(sig['edges'], key=lambda k: (sig['edges'][k]['match_pct'] or -1, sig['edges'][k]['n']))
            b = sig['edges'][best]
            sig['best_edge'] = best
            if not ch:
                sig['verdict'] = 'no change'
            elif len(b['gaps']) < 3:
                sig['verdict'] = 'not enough data'
            elif abs(b['every_piles'] - pw) <= 0.3 and (b['match_pct'] or 0) >= 80:
                sig['verdict'] = 'candidate'
            else:
                sig['verdict'] = 'not once per car'
            out['signals'].append(sig)
        return out
