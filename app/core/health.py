"""Equipment health watch for the kilns and dryers – early signs of wear before a trip. Read only, no PLC change.

  HDW:<fan>:<bit>  Danfoss drive status word (kilns, DB44 cvH): 7 warning, 14 current/torque limit, 15 thermal warning
  HPID:<fan>       the fan's controller keeps asking for more speed (PID_INC on for [health] pid_more_min)
  HHZ:<fan>        30-min average speed above the fan's learned normal (median of hourly means, last 7 days)
  HACT:<key>       gas servo / damper not following its setpoint (|pos - sp| > actuator_dev for actuator_min)
  HOC:<probe>      probe input open circuit (raw 32767 / -32768)
  HFZ:<probe>      probe value frozen for stuck_min while the machine runs
  HJP:<probe>      probe jumps more than jumps_per_h times per hour (loose wire, bad thermocouple / transmitter)
  HFROZEN          every analog value frozen for frozen_min (link to the S7-300 or analog cards lost)

Hourly fan speed means and per-period actuator travel / moves and probe jumps go to the table health_stats.
"""
import statistics
import time
from collections import defaultdict, deque

SCHEMA = """CREATE TABLE IF NOT EXISTS health_stats(ts REAL, key TEXT, metric TEXT, value REAL);
CREATE INDEX IF NOT EXISTS hs_ts ON health_stats(ts);
CREATE INDEX IF NOT EXISTS hs_key ON health_stats(key, metric, ts);"""

DEFAULTS = {'pid_more_min': 15, 'speed_over_pct': 15, 'speed_over_hz': 2.0, 'speed_window_min': 30, 'baseline_days': 7,
            'baseline_min_hours': 24, 'actuator_dev': 10, 'actuator_min': 10, 'stuck_min': 60, 'jumps_per_h': 6,
            'jump_temp': 25, 'jump_hum': 15, 'jump_pres': 20, 'frozen_min': 5, 'open_s': 10}
AREA = 'Equipment health'


class HealthMonitor:
    def __init__(self, eng):
        self.eng = eng
        self.c = dict(DEFAULTS, **(eng.cfg.get('health') or {}))
        M = eng.M
        with eng.hist.lock:
            eng.hist.db.executescript(SCHEMA)
            eng.hist.db.commit()
        self.fans = [d for d in M.get('drives', []) if d.get('kind') == 'db_vt' and d.get('run_bit')]
        K, D = M.get('kiln') or {}, M.get('dryer') or {}
        self.running_addr = D.get('running') or next((g['auto_run'] for g in M.get('groups', []) if g.get('auto_run')), None)
        self.actuators = []
        for dm in K.get('dampers', []):
            if dm.get('pos') and dm.get('sp'):
                self.actuators.append({'key': dm['key'], 'label': dm['label'], 'pos': dm['pos'], 'sp': dm['sp'],
                                       'enabled': dm.get('auto'), 'open': None, 'close': None})
        for v in D.get('veins', []):
            self.actuators.append({'key': v['key'], 'label': f'{v["label"]} – gas servo', 'pos': v['pos'], 'sp': v['sp'],
                                   'enabled': v.get('allowed'), 'open': v.get('gas_open'), 'close': v.get('gas_close')})
        self.probes = []
        for p in K.get('probes', []):
            self.probes.append(dict(p, kind='temp'))
        for p in K.get('pressures', []):             # same keys as some temperature probes (TIRO_1 …): keep them apart
            self.probes.append(dict(p, kind='pres', key='P.' + p['key'], label='Pressure ' + p['label']))
        for p in D.get('temps', []) + D.get('hums', []) + D.get('pressures', []) + D.get('common', []):
            if p.get('scaled') is not False:
                self.probes.append(p)
        # state
        self.st = defaultdict(dict)
        self.flags = set()
        self.hz_win = defaultdict(deque)
        self.hz_hour = defaultdict(lambda: [0.0, 0])
        self.hour = None
        self.normal = {}
        self.normal_ts = 0
        self.acc = defaultdict(float)
        self.last_flush = time.time()
        self.last_ts = None

    # ------------------------------------------------------------------ alarms
    def register(self, defs, AlarmDef):
        def flag(k):
            return lambda s: (k in self.flags)
        for d in self.fans:
            t = d['tag']
            if d.get('status_word'):
                for bit, name in (d.get('status_bits') or {}).items():
                    k = f'HDW:{t}:{bit}'
                    defs[k] = AlarmDef(k, 'rule', f'{t} {d["title"]}: drive {name} (Danfoss status word bit {bit}) – '
                                                  'check motor current, fan, belt, damper', 'warning', AREA, fn=flag(k),
                                       addr=d['status_word'], debounce=5)
            if d.get('pid_inc_bit'):
                k = f'HPID:{t}'
                defs[k] = AlarmDef(k, 'rule', f'{t} {d["title"]}: controller asking for more speed for '
                                              f'{self.c["pid_more_min"]} min – fan at its limit? blocked duct, damper, belt',
                                   'warning', AREA, fn=flag(k), addr=d['pid_inc_bit'])
            if d.get('hz_word'):
                k = f'HHZ:{t}'
                defs[k] = AlarmDef(k, 'rule', f'{t} {d["title"]}: running faster than its usual speed – the fan works '
                                              'harder (filter, duct, damper, belt, bearing)', 'warning', AREA, fn=flag(k),
                                   addr=d['hz_word'])
        for a in self.actuators:
            k = f'HACT:{a["key"]}'
            defs[k] = AlarmDef(k, 'rule', f'{a["label"]}: position not following the setpoint for {self.c["actuator_min"]} '
                                          'min – motor, coupling, end switch or position sensor', 'warning', AREA,
                               fn=flag(k), addr=a['pos'])
        for p in self.probes:
            lab = p['label']
            if p.get('raw'):
                k = f'HOC:{p["key"]}'
                defs[k] = AlarmDef(k, 'rule', f'{lab}: input open circuit (raw {p["raw"]} at full scale) – wire / '
                                              'thermocouple broken', 'warning', AREA, fn=flag(k), addr=p['raw'])
            k = f'HFZ:{p["key"]}'
            defs[k] = AlarmDef(k, 'rule', f'{lab}: value frozen for {self.c["stuck_min"]} min while running – probe, '
                                          'transmitter or card stuck', 'warning', AREA, fn=flag(k), addr=p.get('raw') or p['pv'])
            k = f'HJP:{p["key"]}'
            defs[k] = AlarmDef(k, 'rule', f'{lab}: value jumping (more than {self.c["jumps_per_h"]} jumps per hour) – loose '
                                          'wire, bad thermocouple or transmitter', 'warning', AREA, fn=flag(k), addr=p['pv'])
        if len(self.probes) >= 5:
            defs['HFROZEN'] = AlarmDef('HFROZEN', 'rule', f'All analog values frozen for {self.c["frozen_min"]} min – '
                                                          'link to the analog cards / S7-300 lost? Temperatures shown are '
                                                          'not live', 'critical', AREA, fn=lambda s: 'HFROZEN' in self.flags)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _val(snap, ad):
        if not ad:
            return None
        if 'DBD' in ad:
            v = snap.get_real(ad)
            return v if v is not None and v == v and abs(v) < 1e7 else None
        return snap.get(ad)

    def _set(self, k, on):
        (self.flags.add if on else self.flags.discard)(k)

    def _add(self, key, metric, v):
        self.acc[(key, metric)] += v

    def _normals(self, now):
        if now - self.normal_ts < 3600 and self.normal_ts:
            return
        self.normal_ts = now
        since = now - self.c['baseline_days'] * 86400
        with self.eng.hist.lock:
            rows = self.eng.hist.db.execute("SELECT key, value FROM health_stats WHERE metric='hz_mean' AND ts>=?",
                                            (since,)).fetchall()
        per = defaultdict(list)
        for k, v in rows:
            per[k].append(v)
        self.normal = {k: round(statistics.median(v), 1) for k, v in per.items() if len(v) >= self.c['baseline_min_hours']}

    # ------------------------------------------------------------------ every poll
    def update(self, snap):
        now = snap.ts
        dt = now - self.last_ts if self.last_ts else 0
        if not 0 <= dt < 30:
            dt = 0
        self.last_ts = now
        c = self.c
        running = snap.get(self.running_addr) if self.running_addr else 1
        self._normals(now)
        hour = int(now // 3600)
        if self.hour is not None and hour != self.hour:
            rows = [(self.hour * 3600 + 1800, k, 'hz_mean', round(s / n, 1)) for k, (s, n) in self.hz_hour.items() if n >= 10]
            if rows:
                with self.eng.hist.lock:
                    self.eng.hist.db.executemany('INSERT INTO health_stats VALUES(?,?,?,?)', rows)
                    self.eng.hist.db.commit()
            self.hz_hour.clear()
            self.normal_ts = 0
        self.hour = hour
        # fans
        for d in self.fans:
            t = d['tag']
            run = snap.get(d['run_bit'])
            sw = snap.get_uword(d['status_word']) if d.get('status_word') else None
            for bit in (d.get('status_bits') or {}):
                self._set(f'HDW:{t}:{bit}', bool(run and sw is not None and (sw >> int(bit)) & 1))
            if d.get('pid_inc_bit'):
                st = self.st[f'pid:{t}']
                inc = snap.get(d['pid_inc_bit'])
                if run and inc:
                    st.setdefault('since', now)
                else:
                    st.pop('since', None)
                self._set(f'HPID:{t}', 'since' in st and now - st['since'] >= c['pid_more_min'] * 60)
            if d.get('hz_word'):
                hz = snap.get(d['hz_word'])
                w = self.hz_win[t]
                if run and hz is not None and hz > 0:
                    hz /= 10
                    w.append((now, hz))
                    self.hz_hour[t][0] += hz
                    self.hz_hour[t][1] += 1
                while w and w[0][0] < now - c['speed_window_min'] * 60:
                    w.popleft()
                normal = self.normal.get(t)
                full = len(w) > 5 and w[-1][0] - w[0][0] >= c['speed_window_min'] * 60 * 0.9
                avg = sum(x for _, x in w) / len(w) if w else None
                self.st[f'hz:{t}'] = {'avg': round(avg, 1) if avg else None, 'normal': normal}
                self._set(f'HHZ:{t}', bool(run and full and normal and avg > normal * (1 + c['speed_over_pct'] / 100)
                                           and avg > normal + c['speed_over_hz']))
        # actuators
        for a in self.actuators:
            k = a['key']
            st = self.st[f'act:{k}']
            pos, sp = self._val(snap, a['pos']), self._val(snap, a['sp'])
            en = snap.get(a['enabled']) if a.get('enabled') else 1
            if pos is not None:
                if st.get('pos') is not None and dt:
                    self._add(k, 'travel', abs(pos - st['pos']))
                st['pos'] = pos
            for out in ('open', 'close'):
                if a.get(out):
                    v = snap.get(a[out])
                    if v and st.get(out) == 0:
                        self._add(k, 'moves', 1)
                    if v and dt:
                        self._add(k, 'motor_s', dt)
                    st[out] = v
            dev = en and pos is not None and sp is not None and abs(pos - sp) > c['actuator_dev']
            if dev:
                st.setdefault('dev_since', now)
            else:
                st.pop('dev_since', None)
            self._set(f'HACT:{k}', 'dev_since' in st and now - st['dev_since'] >= c['actuator_min'] * 60)
        # probes
        changed = 0
        for p in self.probes:
            k = p['key']
            st = self.st[f'pr:{k}']
            raw = snap.get(p['raw']) if p.get('raw') else None
            pv = self._val(snap, p['pv'])
            if p.get('raw'):
                oc = raw is not None and (raw >= 32767 or raw <= -32768)
                if oc:
                    st.setdefault('oc_since', now)
                else:
                    st.pop('oc_since', None)
                self._set(f'HOC:{k}', 'oc_since' in st and now - st['oc_since'] >= c['open_s'])
            if p.get('err') and snap.get(p['err']):      # the PLC already reports a reading error: not judged here
                st.pop('pv', None)
                st['ref_since'] = now
                self._set(f'HFZ:{k}', False)
                self._set(f'HJP:{k}', False)
                if raw is not None:
                    st['ref'] = raw
                changed += 1
                continue
            ref = raw if raw is not None else pv
            if ref is not None:
                if st.get('ref') != ref:
                    st['ref'], st['ref_since'] = ref, now
                    changed += 1
                elif now - st.get('ref_since', now) < c['frozen_min'] * 60:
                    changed += 1
            frozen = bool(running and ref is not None and not (raw is not None and (raw >= 32767 or raw <= -32768))
                          and now - st.get('ref_since', now) >= c['stuck_min'] * 60)
            self._set(f'HFZ:{k}', frozen)
            if pv is not None:
                thr = c['jump_' + {'temp': 'temp', 'hum': 'hum', 'pres': 'pres'}.get(p.get('kind'), 'temp')]
                last = st.get('pv')
                jumps = st.setdefault('jumps', deque())
                if last is not None and abs(pv - last) > thr:
                    jumps.append(now)
                    self._add(f'probe:{k}', 'jumps', 1)
                st['pv'] = pv
                while jumps and jumps[0] < now - 3600:
                    jumps.popleft()
                self._set(f'HJP:{k}', len(jumps) > c['jumps_per_h'])
        if len(self.probes) >= 5:
            seen = sum(1 for p in self.probes if self.st[f'pr:{p["key"]}'].get('ref') is not None)
            self._set('HFROZEN', seen >= 5 and changed == 0)
        if now - self.last_flush > 300:
            self.flush(now)

    def flush(self, now=None):
        now = now or time.time()
        rows = [(now, k, m, round(v, 1)) for (k, m), v in self.acc.items() if v]
        if rows:
            with self.eng.hist.lock:
                self.eng.hist.db.executemany('INSERT INTO health_stats VALUES(?,?,?,?)', rows)
                self.eng.hist.db.commit()
        self.acc.clear()
        self.last_flush = now

    # ------------------------------------------------------------------ views
    def current(self):
        fans = {}
        for d in self.fans:
            h = self.st.get(f'hz:{d["tag"]}', {})
            fans[d['tag']] = {'title': d['title'], 'avg_hz': h.get('avg'), 'normal_hz': self.normal.get(d['tag']),
                              'pid_more_min': round((time.time() - self.st[f'pid:{d["tag"]}']['since']) / 60)
                              if self.st.get(f'pid:{d["tag"]}', {}).get('since') else 0,
                              'warnings': sorted(int(k.split(':')[2]) for k in self.flags if k.startswith(f'HDW:{d["tag"]}:'))}
        defs = self.eng.alarm_defs
        return {'fans': fans, 'active': [{'key': k, 'text': defs[k].text if k in defs else k} for k in sorted(self.flags)],
                'actuators': [{'key': a['key'], 'label': a['label'], 'pos': self.st.get(f'act:{a["key"]}', {}).get('pos')}
                              for a in self.actuators],
                'probes_watched': len(self.probes), 'thresholds': self.c}

    def summary(self, t0, t1):
        self.flush(min(time.time(), t1 - 0.001))
        with self.eng.hist.lock:
            rows = self.eng.hist.db.execute("SELECT key, metric, SUM(value) FROM health_stats WHERE ts>=? AND ts<? AND "
                                            "metric IN ('travel','moves','motor_s','jumps') GROUP BY key, metric",
                                            (t0, t1)).fetchall()
        s = defaultdict(dict)
        for k, m, v in rows:
            s[k][m] = v
        acts = [{'key': a['key'], 'label': a['label'], 'travel_pct': round(s.get(a['key'], {}).get('travel', 0)),
                 'moves': int(s.get(a['key'], {}).get('moves', 0)), 'motor_min': round(s.get(a['key'], {}).get('motor_s', 0) / 60)}
                for a in self.actuators]
        jumps = [{'key': p['key'], 'label': p['label'], 'jumps': int(s[f'probe:{p["key"]}']['jumps'])}
                 for p in self.probes if s.get(f'probe:{p["key"]}', {}).get('jumps')]
        return {'actuators': acts, 'jumpy_probes': sorted(jumps, key=lambda x: -x['jumps'])}
