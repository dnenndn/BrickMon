"""Kiln tracker (Four1): pushes against the PLC target interval, burner stages and pulses, probes outside their
limits and reading errors, gas per kiln car. Everything is read from the kiln PLC's own data blocks (machine.json
'kiln' section, built by tools/extract_four.py); nothing is written to the PLC.

Counters (engine.counters, kept across restarts):
  kiln:<burner>:stage<n>_s   seconds in each stage (ICV groups, FB2: 0 below ignition … 5 stopped, too hot)
  kiln:<burner>:gas_on_s     seconds with the gas valve open / burner ON
  kiln:<burner>:pulses       pulse-valve openings
  kiln:probe:<probe>:out_s   seconds outside the PLC limits (LIM.INF / LIM.SUP)
  kiln:probe:<probe>:errors  reading-error episodes
The same quantities are written every 5 minutes to the table kiln_stats so a shift report can sum them per period.
"""
import time
from collections import defaultdict, deque

SCHEMA = """CREATE TABLE IF NOT EXISTS kiln_push(ts REAL, interval_s REAL, target_s REAL, late INTEGER);
CREATE TABLE IF NOT EXISTS kiln_door(ts REAL, door TEXT, action TEXT, mode TEXT);
CREATE INDEX IF NOT EXISTS kd_ts ON kiln_door(ts);
CREATE INDEX IF NOT EXISTS kp_ts ON kiln_push(ts);
CREATE TABLE IF NOT EXISTS kiln_stats(ts REAL, key TEXT, metric TEXT, value REAL);
CREATE INDEX IF NOT EXISTS ks_ts ON kiln_stats(ts);"""

STAGES = {0: 'below ignition', 1: 'continuous', 2: 'pulsing slow', 3: 'pulsing', 4: 'pulsing fast', 5: 'stopped (hot)'}


class KilnTracker:
    def __init__(self, eng):
        self.eng = eng
        self.K = eng.M['kiln']
        with eng.hist.lock:
            eng.hist.db.executescript(SCHEMA)
            eng.hist.db.commit()
            r = eng.hist.db.execute('SELECT MAX(ts) FROM kiln_push').fetchone()
            rows = eng.hist.db.execute('SELECT ts, interval_s, target_s, late FROM kiln_push ORDER BY ts DESC LIMIT 30').fetchall()
        self.last_push = r[0] if r and r[0] else None
        self.pushes = deque(({'ts': a, 'interval_s': b, 'target_s': c, 'late': bool(d)} for a, b, c, d in reversed(rows)),
                            maxlen=30)
        self.prev = {}
        self.last_ts = None
        self.acc = defaultdict(float)          # (key, metric) -> value since the last flush
        # the pressure transmitters have the same keys as some temperature probes (TIRO_1, TIRO_2, BOV_EXT): their
        # counters and errors are kept apart under P.<key>
        self.probes = [dict(p, ck=p['key']) for p in self.K.get('probes', [])]
        self.pres = [dict(p, ck='P.' + p['key']) for p in self.K.get('pressures', [])]
        self.pulse_wait = {}                   # burner -> seconds in a pulsing stage since its last pulse
        self.last_flush = time.time()
        self.per_car = int((self.K.get('pusher') or {}).get('pushes_per_wagon') or 3)
        if 'kiln:car_pushes' not in eng.counters:            # first start: continue from the old ÷3 remainder
            eng.counters['kiln:car_pushes'] = int(eng.counters.get('prod_rem.wagons', 0)) % self.per_car
        self.last_auto_push = None
        names = (eng.cfg.get('kiln_doors') or {})
        self.doors = [dict(d, label=names.get(d['key'], d['label'])) for d in self.K.get('doors', [])]
        # cars in / out (site): after the 3rd push of a car the entrance door PH1 opens and the car goes in; after the
        # 2nd push of each car (one car out per 3 pushes) the exit door PH4 opens and a car comes out. A car is counted when its door opens; a door opened
        # without those pushes (by hand, maintenance) is not a car. config.toml [machines.kiln_flow] changes the doors.
        fl = eng.cfg.get('kiln_flow') or {}
        keys = {d['key'] for d in self.doors}
        self.in_door = fl.get('in_door', 'PH1') if fl.get('in_door', 'PH1') in keys else None
        self.out_door = fl.get('out_door', 'PH4') if fl.get('out_door', 'PH4') in keys else None
        self.out_push = int(fl.get('out_push', 2) or 2) % self.per_car     # push of the car after which PH4 opens

    # ------------------------------------------------------------------ helpers
    def _pulse_watch(self, snap, b, dt, now):
        """Burner in a pulsing stage (2–4) whose pulse valve has not switched for [kiln] pulse_alert_min (30) min of
        pulsing: pulse valve, its output or the burner held – one warning until it pulses again."""
        if not b.get('stage') or not b.get('pulse_valve'):
            return
        st, pv = snap.get(b['stage']), snap.get(b['pulse_valve'])
        k = b['key']
        if pv is not None and self.prev.get(f'pw:{k}') is not None and pv != self.prev.get(f'pw:{k}'):
            self.pulse_wait[k] = 0
        self.prev[f'pw:{k}'] = pv
        if st in (2, 3, 4) and dt:
            self.pulse_wait[k] = self.pulse_wait.get(k, 0) + dt
        lim = float((self.eng.cfg.get('kiln') or {}).get('pulse_alert_min', 30)) * 60
        if lim > 0 and self.pulse_wait.get(k, 0) >= lim and f'KPULSE:{k}' not in self.eng.active:
            self.eng.event_alarm(f'KPULSE:{k}', f'{b["label"]}: pulsing stage but the pulse valve has not switched for '
                                 f'{round(self.pulse_wait[k] / 60)} min – check the pulse valve and its output',
                                 'warning', area='Burners', hint=f'pulse valve {b["pulse_valve"]}, stage {b["stage"]}',
                                 hold_s=6 * 3600)

    # ------------------------------------------------------------------ helpers (2)
    def _edge(self, key, v):
        p = self.prev.get(key)
        self.prev[key] = v
        return p == 0 and v == 1

    def _add(self, key, metric, v):
        self.eng.counters[f'kiln:{key}:{metric}'] += v
        self.acc[(key, metric)] += v

    def _car(self, now, item):
        self.eng.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (now, 'kiln', item, 1, '', None))
        self.eng.counters[f'prod.{item}'] += 1

    @staticmethod
    def _real(snap, ad):
        v = snap.get_real(ad) if ad else None
        return round(v, 1) if v is not None and v == v and abs(v) < 1e6 else None

    # ------------------------------------------------------------------ every poll
    def update(self, snap):
        now = snap.ts
        dt = now - self.last_ts if self.last_ts else 0
        if not 0 <= dt < 10:
            dt = 0
        self.last_ts = now
        P = self.K.get('pusher') or {}
        self._push_rate_watch(snap, P)
        v = snap.get(P['push_done']) if P.get('push_done') else None
        if v is not None and self._edge('push', v):
            target = snap.get(P['interval_s']) if P.get('interval_s') else None
            interval = round(now - self.last_push) if self.last_push else None
            late = bool(interval and target and interval > target * 1.2 + 60)
            self.eng.hist.execute('INSERT INTO kiln_push VALUES(?,?,?,?)', (now, interval, target, int(late)))
            self.pushes.append({'ts': now, 'interval_s': interval, 'target_s': target, 'late': late})
            self.last_push = now
            n = (int(self.eng.counters['kiln:car_pushes']) + 1) % self.per_car
            self.eng.counters['kiln:car_pushes'] = n
            C = self.eng.counters
            if n == 0:                                        # 3rd push of this car: the entrance door opens next
                if not self.in_door or C.get('kiln:in_due'):
                    self._car(now, 'wagons')                  # no door signal, or the last opening was missed
                C['kiln:in_due'] = 1 if self.in_door else 0
            if n == self.out_push:                            # 2nd push of the car: a car is ready to come out
                if not self.out_door or C.get('kiln:out_due'):
                    self._car(now, 'wagons_out')
                C['kiln:out_due'] = 1 if self.out_door else 0
        # doors: open = closed switch 1 -> 0, close = 0 -> 1; automatic when the pusher is in automatic and a push
        # sequence is running (order / push in progress / up to 3 min after the end of a push)
        a = (lambda k: snap.get(P[k]) if P.get(k) else None)
        seq = bool(a('order') or a('order_handling') or a('pushing') or (self.last_push and now - self.last_push < 180))
        mode = 'auto' if a('auto') and seq else 'manual'
        for d in self.doors:
            v = snap.get(d['closed'])
            p = self.prev.get(f'door:{d["key"]}')
            self.prev[f'door:{d["key"]}'] = v
            if p is None or v is None or p == v:
                continue
            act = 'close' if v else 'open'
            if act == 'open' and d['key'] == self.in_door and self.eng.counters.get('kiln:in_due'):
                self.eng.counters['kiln:in_due'] = 0
                self._car(now, 'wagons')                      # PH1 opened after the 3rd push: the car goes in
            if act == 'open' and d['key'] == self.out_door and self.eng.counters.get('kiln:out_due'):
                self.eng.counters['kiln:out_due'] = 0
                self._car(now, 'wagons_out')                  # PH4 opened after the 2nd push: a car comes out
            self._add(f'door:{d["key"]}', f'{act}_{mode}', 1)
            self.eng.hist.execute('INSERT INTO kiln_door VALUES(?,?,?,?)', (now, d['key'], act, mode))
        for b in self.K.get('burners', []):
            k = b['key']
            if b.get('stage'):
                st = snap.get(b['stage'])
                if st is not None and dt and 0 <= st <= 9:
                    self._add(k, f'stage{st}_s', dt)
            gv = snap.get(b.get('gas_valve') or b.get('on')) if (b.get('gas_valve') or b.get('on')) else None
            if gv and dt:
                self._add(k, 'gas_on_s', dt)
            if b.get('pulse_valve'):
                pv = snap.get(b['pulse_valve'])
                if pv is not None and self._edge(f'pulse:{k}', pv):
                    self._add(k, 'pulses', 1)
        for b in self.K.get('burners', []):
            self._pulse_watch(snap, b, dt, now)
        for s in self.probes + self.pres:
            k = f'probe:{s["ck"]}'
            err = snap.get(s['err']) if s.get('err') else None
            if err is not None and self._edge(f'err:{k}', err):
                self._add(k, 'errors', 1)
            if err or not dt:
                continue
            pv, lo, hi = self._real(snap, s['pv']), snap.get(s['lo']), snap.get(s['hi'])
            if pv is not None and lo is not None and hi is not None and hi > lo and (pv > hi or pv < lo):
                self._add(k, 'out_s', dt)
        if now - self.last_flush > 300:
            self.flush(now)

    def _push_rate_watch(self, snap, P):
        """Alert when the push rate (cars per day ×10, FB300 VAGx10 in DB51) is changed in the PLC. The last value is
        kept with the counters, so a change made while BrickMon was off is reported at its start."""
        ad = P.get('wagons_day_x10')
        v = snap.get(ad) if ad else None
        if v is None or not 0 < v < 2000:
            return
        last = self.eng.counters.get('kiln:push_rate_x10')
        if last is None:
            self.eng.counters['kiln:push_rate_x10'] = v
            return
        if int(last) == v:
            return
        self.eng.counters['kiln:push_rate_x10'] = v
        per = int(P.get('pushes_per_wagon') or 3)

        def every(x10):
            sec = round(864000 / (x10 * per))
            return f'{sec // 60}:{sec % 60:02d}'
        name = self.eng.cfg.get('name', '')
        text = (f'{name}: push rate changed in the PLC – {int(last) / 10:g} → {v / 10:g} cars/day '
                f'(one push every {every(int(last))} → {every(v)} min:s)')
        self.eng.event_alarm(f'KPUSHSET{int(snap.ts)}', text, 'warning', 'Pusher',
                             hint=f'FB300 VAGx10 {ad}: {int(last)} → {v}', hold_s=600)

    def push_position(self):
        """Push number of the LAST push on the car being pushed in (1-2-3; 3 = that push completed a car) and the PLC's
        own count (FB300 MOD_VAG_PHOR = pushes still to do for this car) for comparison."""
        n = int(self.eng.counters.get('kiln:car_pushes', 0)) % self.per_car
        out = {'last_push': n if n else self.per_car, 'next_push': n + 1, 'per_car': self.per_car, 'plc_last_push': None}
        P = self.K.get('pusher') or {}
        snap = self.eng.snap
        left = snap.get(P['modules_left']) if snap is not None and P.get('modules_left') else None
        if left is not None and 1 <= left <= self.per_car:
            m = (self.per_car - left) % self.per_car
            out['plc_last_push'] = m if m else self.per_car
        return out

    def set_push_position(self, last_push, user=''):
        k = int(last_push)
        if not 1 <= k <= self.per_car:
            raise ValueError(f'push number must be 1 to {self.per_car}')
        old = self.push_position()['last_push']
        self.eng.counters['kiln:car_pushes'] = k % self.per_car
        self.eng.hist.save_counters(dict(self.eng.counters))
        self.eng.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)',
                              (time.time(), user, 'push position', str(old), str(k), 'kiln tracker'))
        self.eng.hist.flush()

    def flush(self, now=None):
        now = now or time.time()
        rows = [(now, k, m, round(v, 1)) for (k, m), v in self.acc.items() if v]
        if rows:
            with self.eng.hist.lock:
                self.eng.hist.db.executemany('INSERT INTO kiln_stats VALUES(?,?,?,?)', rows)
                self.eng.hist.db.commit()
        self.acc.clear()
        self.last_flush = now

    # ------------------------------------------------------------------ live view
    def recent_pushes(self):
        return [p for p in self.pushes if p.get('interval_s') is not None]

    def _sensor(self, snap, s):
        pv, sp = self._real(snap, s['pv']), self._real(snap, s.get('sp'))
        lo, hi = snap.get(s['lo']), snap.get(s['hi'])
        err = snap.get(s['err']) if s.get('err') else None
        raw = snap.get(s['raw']) if s.get('raw') else None
        state = 'error' if err else ('high' if pv is not None and hi and hi > (lo or 0) and pv > hi else
                                     'low' if pv is not None and hi and lo is not None and pv < lo else 'ok')
        if pv is None:
            state = 'no data'
        c = self.eng.counters
        return {'key': s['key'], 'label': s['label'], 'zone': s.get('zone'), 'in_profile': s.get('in_profile'),
                'pv': pv, 'sp': sp, 'lo': lo, 'hi': hi, 'raw': raw, 'state': state,
                'dev': round(pv - sp, 1) if pv is not None and sp else None,
                'errors_total': int(c.get(f'kiln:probe:{s.get("ck", s["key"])}:errors', 0)),
                'out_min_total': round(c.get(f'kiln:probe:{s.get("ck", s["key"])}:out_s', 0) / 60)}

    def current(self, snap=None):
        snap = snap or self.eng.snap
        if snap is None:
            return {'ok': False}
        c = self.eng.counters
        dl = self.eng.drive_live
        probes = [self._sensor(snap, s) for s in self.probes]
        pmap = {p['key']: p for p in probes}
        burners = []
        for b in self.K.get('burners', []):
            k = b['key']
            g = lambda ad: (snap.get(ad) if ad else None)   # noqa: E731
            st = g(b.get('stage'))
            on = g(b.get('gas_valve') or b.get('on'))
            tot = sum(c.get(f'kiln:{k}:stage{i}_s', 0) for i in range(6))
            fan = dl.get(b.get('fan') or '', {})
            burners.append({'key': k, 'label': b['label'], 'kind': b['kind'], 'stage': st, 'stage_text': STAGES.get(st),
                            'enabled': g(b.get('enabled')), 'ready': g(b.get('ready')), 'gas': on,
                            'pulse': g(b.get('pulse_valve')), 'max_flame': g(b.get('max_flame')),
                            'alarms': [n for n, ad in (b.get('alarms') or {}).items() if g(ad)],
                            'temp': pmap.get(b.get('probe'), {}).get('pv'), 'sp': pmap.get(b.get('probe'), {}).get('sp'),
                            'fan_hz': fan.get('speed_hz'), 'fan_on': fan.get('running'),
                            'pulses_total': int(c.get(f'kiln:{k}:pulses', 0)),
                            'gas_on_h': round(c.get(f'kiln:{k}:gas_on_s', 0) / 3600, 1),
                            'stage_pct': {i: round(100 * c.get(f'kiln:{k}:stage{i}_s', 0) / tot) for i in range(6)} if tot else {}})
        dampers = []
        for d in self.K.get('dampers', []):
            pos = d.get('pos')
            pv = (self._real(snap, pos) if pos and 'DBD' in pos else snap.get(pos)) if pos else None
            dampers.append({'key': d['key'], 'label': d['label'], 'pos': pv, 'sp': snap.get(d['sp']) if d.get('sp') else None,
                            'on': snap.get(d['on']) if d.get('on') else None,
                            'auto': snap.get(d['auto']) if d.get('auto') else None,
                            'alarms': [n for n, ad in d.get('alarms', {}).items() if snap.get(ad)]})
        fans = []
        for d in self.eng.M.get('drives', []):
            if d.get('kind') != 'db_vt':
                continue
            lv = dl.get(d['tag'], {})
            fans.append({'tag': d['tag'], 'title': d['title'], 'controller': d.get('controller'), **{
                k: lv.get(k) for k in ('running', 'speed_hz', 'sp_hz', 'current', 'fault', 'overload', 'auto', 'local')},
                'run_h': round(c.get(f'drv:{d["tag"]}:run_s', 0) / 3600, 1), 'starts': int(c.get(f'drv:{d["tag"]}:starts', 0))})
        P = self.K.get('pusher') or {}
        g = lambda k: (snap.get(P[k]) if P.get(k) else None)   # noqa: E731
        wd = g('wagons_day_x10')
        pushes = self.recent_pushes()[-10:]
        pusher = {'auto': g('auto'), 'order': g('order'), 'pushing': g('pushing'), 'no_push_alarm': g('no_push_alarm'),
                  'clock_stopped': g('clock_stopped'), 'burners_allowed': g('burners_allowed'),
                  'wagons_day': round(wd / 10, 1) if wd else None, 'interval_s': g('interval_s'), 'time_left_s': g('time_left_s'),
                  'since_push_s': g('since_push_s'), 'since_order_s': g('since_order_s'),
                  'no_push_alarm_min': g('no_push_alarm_min'), 'modules_left': g('modules_left'),
                  'pushes_per_wagon': P.get('pushes_per_wagon'), 'recent': pushes,
                  'last_push': self.last_push, 'position': self.push_position()}
        doors = []
        for d in self.doors:
            k = f'kiln:door:{d["key"]}:'
            doors.append({'key': d['key'], 'label': d['label'], 'closed': snap.get(d['closed']),
                          **{m: int(c.get(k + m, 0)) for m in ('open_auto', 'open_manual', 'close_auto', 'close_manual')}})
        gas = snap.get(self.K['gas']['m3']) if self.K.get('gas') else None
        return {'ok': True, 'ts': snap.ts, 'probes': probes, 'pressures': [self._sensor(snap, s) for s in self.pres],
                'burners': burners, 'dampers': dampers, 'fans': fans, 'pusher': pusher, 'gas_m3': gas, 'stages': STAGES,
                'doors': doors}

    # ------------------------------------------------------------------ period summary (shift report)
    def summary(self, t0, t1):
        self.flush(min(time.time(), t1 - 0.001))      # what is not flushed yet belongs to this period
        db = self.eng.hist.db
        with self.eng.hist.lock:
            prod = dict(db.execute("SELECT item, SUM(n) FROM production WHERE ts>=? AND ts<? AND item IN "
                                   "('wagons','wagons_out','pushes','gas_m3') GROUP BY item", (t0, t1)).fetchall())
            ps = db.execute('SELECT interval_s, target_s, late FROM kiln_push WHERE ts>=? AND ts<? AND interval_s IS NOT NULL',
                            (t0, t1)).fetchall()
            st = db.execute('SELECT key, metric, SUM(value) FROM kiln_stats WHERE ts>=? AND ts<? GROUP BY key, metric',
                            (t0, t1)).fetchall()
        wagons, gas = int(prod.get('wagons') or 0), float(prod.get('gas_m3') or 0)
        stats = defaultdict(dict)
        for k, m_, v in st:
            stats[k][m_] = v
        burners = []
        for b in self.K.get('burners', []):
            s = stats.get(b['key'], {})
            tot = sum(s.get(f'stage{i}_s', 0) for i in range(6))
            burners.append({'key': b['key'], 'label': b['label'], 'gas_on_h': round(s.get('gas_on_s', 0) / 3600, 1),
                            'pulses': int(s.get('pulses', 0)),
                            'stage_pct': {i: round(100 * s.get(f'stage{i}_s', 0) / tot) for i in range(6)} if tot else {}})
        probes = []
        for p in self.probes + self.pres:
            s = stats.get(f'probe:{p["ck"]}', {})
            if s.get('out_s') or s.get('errors'):
                probes.append({'key': p['ck'], 'label': p['label'] if p in self.probes else f'Pressure {p["label"]}', 'out_min': round(s.get('out_s', 0) / 60),
                               'errors': int(s.get('errors', 0))})
        iv = [r[0] for r in ps]
        tg = [r[1] for r in ps if r[1]]
        return {'wagons': wagons, 'wagons_out': int(prod.get('wagons_out') or 0), 'pushes': int(prod.get('pushes') or 0),
                'gas_m3': round(gas),
                'gas_m3_per_wagon': round(gas / wagons, 1) if wagons else None,
                'push_avg_s': round(sum(iv) / len(iv)) if iv else None, 'push_target_s': round(sum(tg) / len(tg)) if tg else None,
                'push_max_s': max(iv) if iv else None, 'late_pushes': sum(1 for r in ps if r[2]),
                'burners': burners, 'probes': sorted(probes, key=lambda p: -(p['out_min'] + p['errors'])),
                'doors': [{'key': d['key'], 'label': d['label'], **{m: int(stats.get(f'door:{d["key"]}', {}).get(m, 0))
                           for m in ('open_auto', 'open_manual', 'close_auto', 'close_manual')}} for d in self.doors]}
