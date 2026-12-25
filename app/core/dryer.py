"""Dryer tracker (dryers B1/B2/B3, one S7-1500): probes outside their limits and reading errors, burner (air vein)
firing time, running time, gas. Read only from the dryer PLC's own data blocks (machine.json 'dryer' section, built by
tools/extract_dryer.py); nothing is written to the PLC.

Counters (engine.counters, kept across restarts):
  dry:probe:<key>:out_s    seconds outside the PLC limits (LIM.INF / LIM.SUP) while the dryer runs
  dry:probe:<key>:errors   reading-error episodes
  dry:<vein>:fire_s        seconds with the burner start output on
  dry:run_s                seconds with the run permission (all fans running)
The same quantities go every 5 minutes to the table dryer_stats so a shift report can sum them per period.
"""
import time
from collections import defaultdict, deque

SCHEMA = """CREATE TABLE IF NOT EXISTS dryer_stats(ts REAL, key TEXT, metric TEXT, value REAL);
CREATE INDEX IF NOT EXISTS ds_ts ON dryer_stats(ts);"""


class DryerTracker:
    def chart_groups(self, nv):
        """Burner charts: veins drawn on one chart (burners 1 and 2 share measured value and setpoint on site).
        [machines.dryer] chart_groups in config.toml, else machine.json dryer.chart_groups, else one chart per vein."""
        g = (self.eng.cfg.get('dryer') or {}).get('chart_groups') or self.D.get('chart_groups')
        if not g:
            return [[i] for i in range(nv)]
        g = [[i for i in grp if 0 <= i < nv] for grp in g]
        seen = {i for grp in g for i in grp}
        return [grp for grp in g if grp] + [[i] for i in range(nv) if i not in seen]

    def __init__(self, eng):
        self.eng = eng
        self.D = eng.M['dryer']
        with eng.hist.lock:
            eng.hist.db.executescript(SCHEMA)
            eng.hist.db.commit()
        self.prev = {}
        self.last_ts = None
        self.acc = defaultdict(float)
        self.last_flush = time.time()
        self.err_times = defaultdict(deque)      # probe key -> times of its reading errors (last 8 h)
        self.err_alerted = {}

    # ------------------------------------------------------------------ helpers
    def sensors(self):
        D = self.D
        return D.get('temps', []) + D.get('hums', []) + D.get('pressures', []) + D.get('common', [])

    def _edge(self, key, v):
        p = self.prev.get(key)
        self.prev[key] = v
        return p == 0 and v == 1

    def _add(self, key, metric, v):
        self.eng.counters[f'dry:{key}:{metric}' if key else f'dry:{metric}'] += v
        self.acc[(key or '', metric)] += v

    @staticmethod
    def _val(snap, ad):
        if not ad:
            return None
        if 'DBD' in ad:
            v = snap.get_real(ad)
            return round(v, 1) if v is not None and v == v and abs(v) < 1e6 else None
        return snap.get(ad)

    # ------------------------------------------------------------------ every poll
    def update(self, snap):
        now = snap.ts
        dt = now - self.last_ts if self.last_ts else 0
        if not 0 <= dt < 10:
            dt = 0
        self.last_ts = now
        run = snap.get(self.D['running']) if self.D.get('running') else None
        if run and dt:
            self._add('', 'run_s', dt)
        for v in self.D.get('veins', []):
            if v.get('fire') and dt and snap.get(v['fire']):
                self._add(v['key'], 'fire_s', dt)
        for s in self.sensors():
            k = f'probe:{s["key"]}'
            err = snap.get(s['err']) if s.get('err') else None
            if err is not None and self._edge(f'err:{k}', err):
                self._add(k, 'errors', 1)
                self._probe_error_alert(s, now)
            if err or not dt or not run or s.get('scaled') is False:
                continue
            pv, lo, hi = self._val(snap, s['pv']), snap.get(s['lo']), snap.get(s['hi'])
            if pv is not None and lo is not None and hi is not None and hi > lo and (pv > hi or pv < lo):
                self._add(k, 'out_s', dt)
        if now - self.last_flush > 300:
            self.flush(now)

    def _probe_error_alert(self, s, now):
        """[dryer] probe_errors_8h (20): a probe that keeps losing its reading = loose wire or failing transmitter."""
        thr = int((self.eng.cfg.get('dryer') or {}).get('probe_errors_8h', 20))
        q = self.err_times[s['key']]
        q.append(now)
        while q and now - q[0] > 8 * 3600:
            q.popleft()
        last = self.err_alerted.get(s['key'])
        if thr > 0 and len(q) >= thr and (last is None or now - last > 8 * 3600):
            self.err_alerted[s['key']] = now
            self.eng.event_alarm(f'DRYERR:{s["key"]}', f'{s["label"]}: {len(q)} reading errors in 8 h – check the wiring '
                                 f'and the transmitter', 'warning', area='Dryer',
                                 hint=f'error bit {s.get("err")}, input {s.get("raw") or "?"}', hold_s=3600)

    def flush(self, now=None):
        now = now or time.time()
        rows = [(now, k, m, round(v, 1)) for (k, m), v in self.acc.items() if v]
        if rows:
            with self.eng.hist.lock:
                self.eng.hist.db.executemany('INSERT INTO dryer_stats VALUES(?,?,?,?)', rows)
                self.eng.hist.db.commit()
        self.acc.clear()
        self.last_flush = now

    # ------------------------------------------------------------------ live view
    def _sensor(self, snap, s):
        pv, sp = self._val(snap, s['pv']), self._val(snap, s.get('sp'))
        lo, hi = snap.get(s['lo']), snap.get(s['hi'])
        err = snap.get(s['err']) if s.get('err') else None
        raw = snap.get(s['raw']) if s.get('raw') else None
        state = 'error' if err else ('high' if pv is not None and hi and hi > (lo or 0) and pv > hi else
                                     'low' if pv is not None and hi and lo is not None and hi > lo and pv < lo else 'ok')
        if pv is None:
            state = 'no data'
        if s.get('scaled') is False:
            state = 'not read by PLC'
        c = self.eng.counters
        return {'key': s['key'], 'label': s['label'], 'kind': s.get('kind'), 'zone': s.get('zone'), 'unit': s.get('unit'),
                'in_profile': s.get('in_profile'), 'pv': pv, 'sp': sp, 'lo': lo, 'hi': hi, 'raw': raw, 'state': state,
                'note': s.get('note'), 'dev': round(pv - sp, 1) if pv is not None and sp else None,
                'errors_total': int(c.get(f'dry:probe:{s["key"]}:errors', 0)),
                'out_min_total': round(c.get(f'dry:probe:{s["key"]}:out_s', 0) / 60)}

    def current(self, snap=None):
        snap = snap or self.eng.snap
        if snap is None:
            return {'ok': False}
        c = self.eng.counters
        D = self.D
        g = lambda ad: (snap.get(ad) if ad else None)   # noqa: E731
        veins = []
        for v in D.get('veins', []):
            veins.append({'key': v['key'], 'label': v['label'], 'duct': v.get('duct'), 'ready': g(v.get('ready')),
                          'allowed': g(v.get('allowed')), 'firing': g(v.get('fire')), 'gas_open': g(v.get('gas_open')),
                          'gas_close': g(v.get('gas_close')), 'duct_mode': g(v.get('duct_mode')),
                          'pos': self._val(snap, v.get('pos')), 'sp': g(v.get('sp')),
                          'ctrl_pv': g(v.get('ctrl_pv')), 'ctrl_sp': g(v.get('ctrl_sp')),
                          'ctrl_pv_addr': v.get('ctrl_pv'), 'ctrl_sp_addr': v.get('ctrl_sp'),
                          'duct_pv': g(v.get('duct_pv')), 'duct_sp': g(v.get('duct_sp')), 'duct_alarm': g(v.get('duct_alarm')),
                          'blocks': g(v.get('blocks')),
                          'alarms': [n for n, ad in (v.get('alarms') or {}).items() if g(ad)],
                          'fire_h': round(c.get(f'dry:{v["key"]}:fire_s', 0) / 3600, 1)})
        dl = self.eng.drive_live
        fans = []
        for d in self.eng.M.get('drives', []):
            if d.get('kind') != 'db_vt':
                continue
            lv = dl.get(d['tag'], {})
            fans.append({'tag': d['tag'], 'title': d['title'], 'controller': d.get('controller'),
                         'input_only': 'optimized' in (d.get('source') or ''), **{
                             k: lv.get(k) for k in ('running', 'speed_hz', 'sp_hz', 'current', 'fault', 'overload', 'auto', 'local')},
                         'run_h': round(c.get(f'drv:{d["tag"]}:run_s', 0) / 3600, 1),
                         'starts': int(c.get(f'drv:{d["tag"]}:starts', 0))})
        gas = snap.get(D['gas']['m3']) if D.get('gas') else None
        return {'ok': True, 'ts': snap.ts, 'n': D.get('n'), 'running': g(D.get('running')),
                'temps': [self._sensor(snap, s) for s in D.get('temps', [])],
                'hums': [self._sensor(snap, s) for s in D.get('hums', [])],
                'pressures': [self._sensor(snap, s) for s in D.get('pressures', [])],
                'common': [self._sensor(snap, s) for s in D.get('common', [])],
                'veins': veins, 'fans': fans, 'gas_m3': gas, 'run_h': round(c.get('dry:run_s', 0) / 3600, 1),
                'chart_groups': self.chart_groups(len(veins))}

    # ------------------------------------------------------------------ period summary (shift report)
    def summary(self, t0, t1):
        self.flush(min(time.time(), t1 - 0.001))
        db = self.eng.hist.db
        with self.eng.hist.lock:
            prod = dict(db.execute("SELECT item, SUM(n) FROM production WHERE ts>=? AND ts<? AND item IN ('run_min','gas_m3') "
                                   "GROUP BY item", (t0, t1)).fetchall())
            st = db.execute('SELECT key, metric, SUM(value) FROM dryer_stats WHERE ts>=? AND ts<? GROUP BY key, metric',
                            (t0, t1)).fetchall()
        stats = defaultdict(dict)
        for k, m_, v in st:
            stats[k][m_] = v
        run_min = round(stats.get('', {}).get('run_s', 0) / 60)
        veins = [{'key': v['key'], 'label': v['label'], 'fire_min': round(stats.get(v['key'], {}).get('fire_s', 0) / 60)}
                 for v in self.D.get('veins', [])]
        probes = []
        for p in self.sensors():
            s = stats.get(f'probe:{p["key"]}', {})
            if s.get('out_s') or s.get('errors'):
                probes.append({'key': p['key'], 'label': p['label'], 'out_min': round(s.get('out_s', 0) / 60),
                               'errors': int(s.get('errors', 0))})
        gas = float(prod.get('gas_m3') or 0)
        return {'run_min': run_min, 'gas_m3': round(gas), 'gas_m3_per_h': round(gas / (run_min / 60), 1) if run_min >= 30 else None,
                'veins': veins, 'probes': sorted(probes, key=lambda p: -(p['out_min'] + p['errors']))}
