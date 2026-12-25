"""
Runtime engine: polls the PLC, logs every bit change, records trends, runs the
alarm engine (416 PLC alarms + derived rules), tracks production / group states /
stops / OEE per shift, maintenance counters (motor hours, cylinder cycles and
travel times, contactor operations, robot cycles), flight-recorder incidents
with automatic root-cause trace, and triggers shift reports.
"""
import json
import logging
import re
import statistics
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta

from . import addr as A
from .plc import ReadPlan
from .pillars import PillarTracker
from .historian import trend_should_store

log = logging.getLogger('engine')

CLOCK_BYTES = {50, 51, 52, 230}  # default CPU clock / pulse bytes: never log (machine.json clock_bytes overrides)


class AlarmDef:
    __slots__ = ('key', 'source', 'no', 'text', 'severity', 'area', 'groups', 'addr', 'fn', 'notify', 'hint', 'debounce',
                 'op_groups')

    def __init__(self, key, source, text, severity='critical', area='', groups=(), addr=None, fn=None, notify=True,
                 hint='', no=None, debounce=1.0):
        self.key, self.source, self.text, self.severity, self.area = key, source, text, severity, area
        self.groups, self.addr, self.fn, self.notify, self.hint, self.no = tuple(groups), addr, fn, notify, hint, no
        self.debounce = debounce
        self.op_groups = ()           # operating groups (zones) this alarm can stop, when known (drive zone)


class Engine:
    def __init__(self, cfg, model, plc, hist, notifier):
        self.cfg = cfg
        self.model = model
        self.M = model.machine
        if cfg.get('var_dir') and cfg.get('id'):        # movements found in the data and confirmed by an engineer
            from .movements import load_learned, merge
            self.M['cylinders'] = merge(self.M.get('cylinders', []), load_learned(cfg['var_dir'], cfg['id']))
        self.analog_in = self._analog_in_bytes()
        self.energy_hidden = bool((cfg.get('energy') or {}).get('hidden'))
        if self.energy_hidden:              # [machines.energy] hidden = true: meter sends no pulses, card hidden
            self.M['energy'] = None
        if not self.robots_in_use():        # robots taken out of service: no robot alarms / counters
            for r in self.M.get('robots', []):
                r['active'] = False
            self.M['extra_alarms'] = [x for x in self.M.get('extra_alarms', [])
                                      if not x.get('robot') and x.get('area') != 'Robots']
            rc = set(self.M.get('robot_cycle_counters') or [])
            self.M['cycle_counters'] = {k: v for k, v in (self.M.get('cycle_counters') or {}).items() if k not in rc}
        self.plc = plc
        self.hist = hist
        self.notifier = notifier
        self.snap = None
        self.prev = None
        self.slow_cache = {}
        self.status = {'connected': False, 'cpu': 'unknown', 'last_poll': 0, 'poll_ms': 0, 'cycles': 0,
                       'started': time.time(), 'errors': 0}
        self.lock = threading.RLock()
        self.stop_flag = False
        self.user_trends = dict(self.hist.kv_get('user_trends') or {})   # analog addresses added on the Courbes page
        self.build_plan()
        self.build_alarms()
        self.active = {}        # key -> dict(row id, start, def)
        self.pending_on = {}    # key -> first seen time (debounce)
        self.pending_off = {}
        self.counters = defaultdict(float, hist.load_counters())
        for mg in self.M.get('production', {}).get('migrate', []):     # e.g. B2: 'wagons' were really pillars
            if not hist.kv_get(f'migrated.{mg["id"]}'):
                for a_, b_ in mg['items'].items():
                    hist.execute('UPDATE production SET item=? WHERE item=?', (b_, a_))
                    if f'prod.{a_}' in self.counters:
                        self.counters[f'prod.{b_}'] += self.counters.pop(f'prod.{a_}')
                        hist.execute('DELETE FROM counters WHERE key=?', (f'prod.{a_}',))
                hist.save_counters(dict(self.counters))
                hist.kv_set(f'migrated.{mg["id"]}', time.time())
                log.info('production history migrated: %s', mg['id'])
        self.last_counter_save = time.time()
        self.event_ring = deque(maxlen=20000)   # (ts, addr, v) for flight recorder
        self.analog_ring = deque(maxlen=3000)   # (ts, {tag: value})
        self.pending_incidents = []
        self.group_state = {}
        self.group_state_since = {}
        self.open_stops = {}
        self.prod_last = {}
        self.prod_last_ts = {}
        self.cyl_state = {}
        self.cyl_hist = defaultdict(lambda: deque(maxlen=50))
        self.cyl_flags = {}
        self.cyl_timeouts = {}
        self.bd_last = 0.0
        self.idle_since = None
        self.notrun_sent = False
        self._kwh_win = deque()
        self.prod_time_acc = defaultdict(float)
        self.drive_live = {}
        self.drive_last_ok = {}           # drive tag -> (ts, live values) while its PROFIBUS slave was present
        self.push_last = None             # last time a push bit was on ([breakdowns] push_dropout)
        self.run_start = {}               # group -> time it last went to RUN
        self._trips, self._trip_alerted = {}, {}
        self.power_until = 0              # stops starting before this belong to a plant power event
        self._push_upgraded = set()
        self.clock_bytes = set(self.M.get('clock_bytes', CLOCK_BYTES))
        self.mid = self.M.get('machine', {}).get('id', '')
        self.trend_last = {}
        self.noisy = {}
        self.toggle_count = defaultdict(int)
        self.toggle_window = time.time()
        self.energy_valid = False
        self.last_cpu_check = 0
        self.last_purge = 0
        self.last_flush = 0
        self.last_slow = 0
        self.holds = {}          # addr -> (value, until, user)
        self.force_mgr = None
        self.report_cb = None
        self.shift = self.current_shift(datetime.now())
        self.hist.kv_set('engine_started', time.time())
        if not self.hist.kv_get('first_seen'):
            self.hist.kv_set('first_seen', time.time())
        if self.hist.kv_get(f'cnt@{int(self.shift["start"])}') is None:
            self.hist.kv_set(f'cnt@{int(self.shift["start"])}', dict(self.counters, _ts=time.time()))
        self.stops_pending = []
        with self.hist.lock:
            self.hist.db.execute('CREATE TABLE IF NOT EXISTS micro_stops(ts REAL, grp INTEGER, dur REAL)')
            self.hist.db.commit()
        try:
            self.close_orphan_stops()
        except Exception:
            log.exception('closing stops left open')
        self.event_alarms = {}   # key -> time the one-off alarm ends by itself
        self.pillars = PillarTracker(self)
        from .kiln import KilnTracker
        self.kiln = KilnTracker(self) if self.M.get('kiln') else None
        from .dryer import DryerTracker
        self.dryer = DryerTracker(self) if self.M.get('dryer') else None
        from .health import HealthMonitor
        self.health = HealthMonitor(self) if (self.M.get('kiln') or self.M.get('dryer')) else None
        if self.health is not None:
            self.health.register(self.alarm_defs, AlarmDef)

    # ================================================================ read plan
    def build_plan(self):
        p = ReadPlan()
        mc = self.cfg.get('plc', {}).get('max_chunk', 200)
        hw = self.M['network']
        rd = self.cfg.get('read', {})
        # inputs/outputs: all configured module ranges (central rack + DP + PN)
        in_r, out_r = [], []
        base = self.model.base['hardware']
        for mod in base['rack']:
            if mod['io'].get('in'):
                s, n = mod['io']['in']; in_r.append((s, s + max(n, 1)))
            if mod['io'].get('out'):
                s, n = mod['io']['out']; out_r.append((s, s + max(n, 1)))
        for sl in base['dp_slaves']:
            for mod in sl['modules']:
                for k, lst in (('in', in_r), ('out', out_r)):
                    if mod['io'].get(k):
                        s, n = mod['io'][k]
                        if 0 < n <= 64 and s < 2048:
                            lst.append((s, s + n))
        for dev in base['profinet']:
            for mod in dev['modules']:
                for k, lst in (('in', in_r), ('out', out_r)):
                    if mod['io'].get(k):
                        s, n = mod['io'][k]
                        if 0 < n <= 64 and s < 1900:
                            lst.append((s, s + n))
        # symbol-table I/O (covers anything the HW parse missed)
        for ad in self.model.symbols:
            a = A.parse(ad)
            if a and a.area in ('I', 'Q') and a.byte < 16384:
                (in_r if a.area == 'I' else out_r).append((a.byte, a.byte + a.size))
        for d in self.M['drives']:
            if d.get('kind') == 'hardwired' or d.get('maybe_disabled') or not d.get('pi'):
                continue
            in_r.append((d['pi'], d['pi'] + 8)); out_r.append((d['pq'], d['pq'] + 8))
        # I/O bits the machine profile relies on (e.g. a process-image-only output like Q9.2 with no module)
        prof = [g.get(k) for g in self.M.get('groups', []) for k in ('auto_run', 'manual_run', 'lamp')]
        prof += [c.get('addr') for c in (self.M.get('production') or {}).get('counters', [])]
        prof += [(c.get(k) or {}).get('addr') for c in self.M.get('cylinders', []) for k in ('Q_UP', 'Q_DN', 'I_UP', 'I_DN')]
        prof += list((self.M.get('cycle_counters') or {}).values())
        # car sensors watched by the wagon sensor study (B2 / B3 Déchargeur)
        wsc = self.cfg.get('wagon_sensor') or {}
        prof += [w.get('addr') for w in (self.M.get('pillars') or {}).get('wagon_sensors', [])]
        prof += [w.get('addr') if isinstance(w, dict) else w for w in wsc.get('watch', [])]
        prof += [(wsc.get('auto') or {}).get('addr')]
        for ad in prof:
            a = A.parse(ad) if isinstance(ad, str) else None
            if a and a.area in ('I', 'Q') and a.byte < 16384:
                (in_r if a.area == 'I' else out_r).append((a.byte, a.byte + max(a.size, 1)))
        in_r += [tuple(x) for x in rd.get('extra_inputs', [])]
        out_r += [tuple(x) for x in rd.get('extra_outputs', [])]
        p.add('I', None, in_r, 'fast', mc)
        p.add('Q', None, out_r, 'fast', mc)
        # merkers: everything referenced by the program
        m_bytes = set()
        for ad in self.model.all_addresses():
            a = A.parse(ad)
            if a and a.area == 'M':
                m_bytes.update(range(a.byte, a.byte + a.size))
        for ad in self.model.symbols:
            a = A.parse(ad)
            if a and a.area == 'M':
                m_bytes.update(range(a.byte, a.byte + a.size))
        m_max = int(rd.get('m_max', 1300))
        p.add('M', None, [(b, b + 1) for b in sorted(m_bytes) if b < m_max], 'fast', mc)
        # data blocks: config ranges + every DB address the machine model uses
        dbs_fast = {k: list(v) for k, v in rd.get('db_fast', {}).items()}
        dbs_slow = {k: list(v) for k, v in rd.get('db_slow', {}).items()}
        for db, (s0, e0) in self.auto_db_ranges().items():
            if db in dbs_slow:
                continue
            if db in dbs_fast:
                dbs_fast[db] = [min(dbs_fast[db][0], s0), max(dbs_fast[db][1], e0)]
            else:
                dbs_fast[db] = [s0, e0]
        dbs_slow.setdefault('900', [0, 526])
        # never read past the end of a DB (the CPU refuses the whole request) – but keep what the program addresses
        maxref = {}
        for ad in self.model.all_addresses():
            a = A.parse(ad)
            if a and a.area == 'DB' and a.db is not None:
                maxref[str(a.db)] = max(maxref.get(str(a.db), 0), a.byte + a.size)
        for rng in (dbs_fast, dbs_slow):
            for db, r in rng.items():
                size = int(self.model.base['dbs'].get(db, {}).get('size') or 0)
                if size and db != '900':
                    r[1] = max(r[0] + 2, min(r[1], max(size, maxref.get(db, 0))))
        # optimized-access DBs (TIA) cannot be read by absolute address – never request them
        for rng in (dbs_fast, dbs_slow):
            for db in [d for d in rng if self.model.base['dbs'].get(d, {}).get('optimized')]:
                log.warning('DB%s uses optimized access – skipped (cannot be read)', db)
                rng.pop(db)
        self.slow_dbs = set(dbs_slow)
        self.db_ranges = {'fast': dbs_fast, 'slow': dbs_slow}
        for db, (s, e) in dbs_fast.items():
            p.add('DB', int(db), [(s, e)], 'fast', mc)
        for db, (s, e) in dbs_slow.items():
            p.add('DB', int(db), [(s, e)], 'slow', mc)
        # timers (2 bytes each) – slow group
        tmax = max([int(t[1:]) for t in self.model.timer_cfg] + [0]) + 1
        p.add('T', None, [(0, 2 * int(rd.get('timers', tmax)))], 'slow', mc - (mc % 2))
        self.plan = p
        log.info('read plan: %s', p.summary())

    def trend_key(self, addr):
        """Trend tag name for a PLC address (trend points are stored under their key)."""
        for k, (ad, _) in (self.M.get('trend_points') or {}).items():
            if ad == addr:
                return k
        return None

    def add_user_trend(self, addr):
        """Record an analog address asked on the Courbes page from now on (read plan rebuilt if needed)."""
        a = A.parse(addr)
        if not a or a.is_bit or addr in self.user_trends or len(self.user_trends) >= 40:
            return False
        typ = 'int'
        if a.size == 4:
            typ = 'dint'
            if a.area == 'DB':
                for f in (self.model.base['dbs'].get(str(a.db)) or {}).get('fields', []):
                    if f.get('byte') == a.byte and f.get('bit') is None:
                        typ = 'real' if f.get('type') == 'REAL' else 'dint'
                        break
                else:
                    typ = 'real'
            else:
                typ = 'real'
        self.user_trends[addr] = typ
        self.hist.kv_set('user_trends', self.user_trends)
        try:
            self.build_plan()
        except Exception:
            log.exception('read plan rebuild after adding %s', addr)
        return True

    def auto_db_ranges(self):
        M = self.M
        addrs = []
        addrs += [a['addr'] for a in M['alarms']]
        P = M.get('production', {})
        for c in P.get('counters', []):
            addrs += [c.get('addr'), c.get('recipe'), c.get('alt_total')]
        addrs += [c.get('addr') for c in P.get('plc_counters', [])] + [P.get('recipe_addr')]
        addrs += list(P.get('per_material', {}).values())
        addrs += [v for k, v in M.get('scan_time', {}).items() if k != 'note']
        if M.get('energy'):
            addrs += list(M['energy'].get('fields', {}).values())
        for e in M.get('encoders', []):
            addrs += [e.get(k) for k in ('value', 'alarm_stop', 'alarm_max', 'alarm_min', 'alarm_jump', 'alarm_pos')]
        for d in M.get('drives', []):
            addrs += [d.get(k) for k in ('actual_word', 'run_bit', 'fault_bit', 'ready_bit', 'speed_ref', 'dp_missing_bit')]
            addrs += [v[0] for v in (d.get('analog') or {}).values()]
        addrs += [v[0] for v in (M.get('trend_points') or {}).values()]
        addrs += list(getattr(self, 'user_trends', {}) or {})
        addrs += [v for k, v in (M.get('energy') or {}).items() if isinstance(v, str) and re.match(r'^DB\d+\.DB', v)]
        for g in M.get('groups', []):
            addrs += [g.get(k) for k in ('auto_run', 'manual_run', 'aux_auto')] + list(g.get('problem_bits') or [])
        for sl in M.get('network', {}).get('profibus', []):
            addrs += [sl.get('missing_bit'), sl.get('error_bit')]
        for c in M.get('cylinders', []):
            addrs += [c.get('cnt_word'), c.get('sp_word')]
        addrs += [x['addr'] for x in M.get('extra_alarms', [])]
        addrs += [v for k, v in (M.get('pillars') or {}).items() if k in ('layers', 'target', 'done')]
        addrs += (M.get('kiln') or {}).get('read', [])
        addrs += (M.get('dryer') or {}).get('read', [])
        for d in M.get('drives', []):
            if d.get('kind') == 'db_vt':
                addrs += [v for k, v in d.items() if k.endswith(('_bit', '_word')) and isinstance(v, str)]
        out = {}
        for ad in addrs:
            a = A.parse(ad) if ad else None
            if a and a.area == 'DB' and a.db is not None:
                k = str(a.db)
                s0, e0 = out.get(k, (a.byte, a.byte + a.size))
                out[k] = (min(s0, a.byte), max(e0, a.byte + max(a.size, 1)))
        # small gaps are cheaper to read in one go
        return {k: (max(0, s0 - (s0 % 2)), e0 + (e0 % 2)) for k, (s0, e0) in out.items()}

    # ================================================================ alarm catalogue
    def _analog_in_bytes(self):
        """Input bytes that hold numbers (analog words), not sensors: IW/ID tags, dryer probe raw inputs, drive
        speed / current words (the status word stays). A byte that also has Bool tags is never treated as analog."""
        words, bools = set(), set()
        base = getattr(self.model, 'base', {}) or {}
        xr, xw = base.get('xref_read') or {}, base.get('xref_write') or {}
        if not xr and not xw:                    # no cross reference in the model: every Bool tag counts
            xr = {ad: 1 for ad in self.model.symbols}
        for ad in self.model.symbols:
            a = A.parse(ad)
            if not a or a.area != 'I':
                continue
            if a.kind in ('word', 'dword'):
                words.update(range(a.byte, a.byte + a.size))
            elif a.kind == 'bit' and (ad in xr or ad in xw):     # an unused Bool tag (old program) does not count
                bools.add(a.byte)
        D = self.M.get('dryer') or {}
        for s in D.get('temps', []) + D.get('hums', []) + D.get('pressures', []) + D.get('common', []):
            a = A.parse(s['raw']) if s.get('raw') else None
            if a and a.area == 'I':
                words.update(range(a.byte, a.byte + max(2, a.size)))
        for d in self.M.get('drives', []):
            if d.get('pi') and d.get('kind') != 'hardwired' and not d.get('maybe_disabled'):
                words.update(range(d['pi'] + 2, d['pi'] + 8))
        for x in (self.cfg.get('logging') or {}).get('analog_inputs', []) or []:
            a = A.parse(x)
            if a and a.area == 'I':
                words.update(range(a.byte, a.byte + max(2, a.size)))
        return words - bools

    def close_orphan_stops(self):
        """Stops still open in the database at start-up were left by a restart (the open stops live in memory):
        end them when BrickMon last saw the machine (last event / last counter save), not 'now'."""
        db = self.hist.db
        with self.hist.lock:
            rows = db.execute('SELECT id, start FROM stops WHERE end IS NULL').fetchall()
            if not rows:
                return 0
            last = max([x for x in (db.execute('SELECT MAX(ts) FROM events').fetchone()[0],
                                    db.execute('SELECT MAX(updated) FROM counters').fetchone()[0]) if x] or [0])
            for sid, st in rows:
                db.execute('UPDATE stops SET end=? WHERE id=?', (max(st, min(last or st, time.time())), sid))
            db.commit()
        log.info('%d stop(s) left open by a restart closed', len(rows))
        return len(rows)

    def _groups_of_bit(self, bit):
        """Alarm groups of the PLC alarms whose condition reads this bit (e.g. a PROFIBUS slave-missing bit)."""
        needle = json.dumps(bit)
        return tuple(sorted({al['group'] for al in self.M.get('alarms', [])
                             if al.get('group') and needle in json.dumps(al.get('expr'))}))

    def build_alarms(self):
        defs = {}
        self.dp_drive = {}                # slave-missing alarm key -> drive tag
        M = self.M
        sev_cfg = self.cfg.get('alarms', {})
        ag_area = {g['index']: g.get('area', '') for g in M['alarm_groups']}
        # --- PLC alarms (DB7.DBD80.., 13 groups x 32)
        for al in M['alarms']:
            leaves = []

            def walk(e):
                if not isinstance(e, dict):
                    return
                if e.get('t') == 'bit':
                    leaves.append(e['a'])
                for c in e.get('c', []):
                    walk(c)
                if isinstance(e.get('e'), dict):
                    walk(e['e'])
            walk(al['expr'])
            hints = []
            for lf in leaves[:4]:
                c = self.model.comment(lf)
                if c and '�' not in c:
                    hints.append(f'{lf}: {c}')
            text = al['text'] or f'PLC alarm {al["no"]}'
            k = f'PLC{al["no"]}'
            if al.get('possibly_disabled') and al.get('shadow_expr'):
                # alarm switched off in the PLC ("AND OFF"): evaluate the original condition here
                ks = f'S{al["no"]:03d}'
                defs[ks] = AlarmDef(ks, 'shadow', f'S{al["no"]:03d} {text} (disabled in PLC – monitor only)',
                                    sev_cfg.get('shadow_severity', 'warning'), ag_area.get(al['group'], ''),
                                    groups=(al['group'],), fn=self._expr_fn(al['shadow_expr']),
                                    hint='; '.join(hints), no=al['no'], debounce=2)
                continue
            if al.get('possibly_disabled') and al['expr'] == {'t': 'bit', 'a': 'M1.1'}:
                continue
            defs[k] = AlarmDef(k, 'plc', f'A{al["no"]:03d} {text}', al.get('severity') or sev_cfg.get('plc_severity', 'critical'),
                               (al.get('area') if al.get('text_source') else None) or ag_area.get(al['group'], ''),
                               groups=(al['group'],), addr=al['addr'],
                               hint='; '.join(hints), no=al['no'])
        known = {al['addr'] for al in M['alarms']}
        for g in M['alarm_groups']:
            if g.get('prefix', 'DB7.DBX') != 'DB7.DBX':
                continue   # M-area alarm words: unused bits carry no meaning
            for i in range(32):
                no = g['first'] + i
                byte = g.get('byte0', g.get('dbd')) + {0: 1, 1: 0, 2: 3, 3: 2}[i // 8]
                ad = f'{g.get("prefix", "DB7.DBX")}{byte}.{i % 8}'
                if ad not in known:
                    k = f'PLC{no}'
                    defs[k] = AlarmDef(k, 'plc', f'A{no:03d} PLC alarm bit (not set by the exported logic)', 'warning',
                                       ag_area.get(g['index'], ''), groups=(g['index'],), addr=ad, no=no)
        # --- PROFIBUS slaves
        for s in M['network']['profibus']:
            if not s.get('missing_bit'):
                continue
            k = f'DP{s["dp"]}'
            defs[k + 'M'] = AlarmDef(k + 'M', 'rule', f'PROFIBUS slave {s["dp"]} ({s["name"]}) missing', 'critical',
                                     'Network', addr=s['missing_bit'], hint=s.get('symbol_comment', ''),
                                     groups=self._groups_of_bit(s['missing_bit']))
            for d_ in M.get('drives', []):
                if d_.get('dp_address') == s['dp'] or d_.get('dp_missing_bit') == s['missing_bit']:
                    self.dp_drive[k + 'M'] = d_['tag']
            if s.get('error_bit'):
                defs[k + 'E'] = AlarmDef(k + 'E', 'rule', f'PROFIBUS slave {s["dp"]} ({s["name"]}) diagnostic error',
                                         'warning', 'Network', addr=s['error_bit'])
        # --- PROFINET IO devices without diagnosis in the program: every input byte at 0 = device probably lost
        for dv in (M.get('network') or {}).get('profinet', []) or []:
            if not dv.get('watch_inputs') or not dv.get('in_bytes'):
                continue
            k = f'PN{dv["device"]}'
            defs[k] = AlarmDef(k, 'rule', f'PROFINET device {dv["device"]} {dv["name"]} ({dv.get("ip") or ""}): no input '
                                          f'signal – all inputs 0, device lost?', 'critical', 'Network',
                               fn=self._pn_zero_fn(dv['in_bytes']), debounce=15)
        # --- drives
        for d in M['drives']:
            if d.get('maybe_disabled') or not d.get('fault_bit') or d.get('kind') == 'acdp':
                continue
            k = f'DRV{d["tag"]}'
            if d.get('kind') == 'siemens':
                b_ = d.get('sw_bits') or {}
                if not any(al.get('addr') == d['fault_bit'] for al in M['alarms']):
                    defs[k] = AlarmDef(k, 'rule', f'Drive {d["tag"]} fault ({d["name"]})', 'critical', 'Drives', addr=d['fault_bit'])
                defs[k + 'S'] = AlarmDef(k + 'S', 'rule', f'Drive {d["tag"]} fault in status word ZSW1.3', 'critical', 'Drives',
                                         fn=self._drive_bit_fn(d, b_.get('fault', 3)), debounce=2)
                defs[k + 'W'] = AlarmDef(k + 'W', 'rule', f'Drive {d["tag"]} warning (ZSW1.7)', 'warning', 'Drives',
                                         fn=self._drive_bit_fn(d, b_.get('warning', 7)), notify=False)
                defs[k + 'T'] = AlarmDef(k + 'T', 'rule', f'Drive {d["tag"]} motor over-temperature warning (ZSW1.13 = 0)',
                                         'warning', 'Drives', fn=self._drive_bit_fn(d, b_.get('overtemp_n', 13), neg=True))
                defs[k + 'C'] = AlarmDef(k + 'C', 'rule', f'Drive {d["tag"]} current/torque limit (ZSW1.11 = 0)', 'warning',
                                         'Drives', fn=self._drive_bit_fn(d, b_.get('currlim_n', 11), neg=True), notify=False)
                continue
            if d.get('kind') == 'db_vt':      # kiln fans: their faults are bits of the PLC alarm words (DB10)
                continue
            if d.get('kind') == 'hardwired':
                defs[k] = AlarmDef(k, 'rule', f'Drive {d["tag"]} fault – hard-wired input {d["fault_bit"]} ({d["name"]})',
                                   'critical', 'Drives', addr=d['fault_bit'])
                continue
            if d.get('fault_neg'):
                defs[k] = AlarmDef(k, 'rule', f'Drive {d["tag"]} fault / not ready ({d["name"]})', 'critical', 'Drives',
                                   fn=self._drive_fault_neg_fn(d))
            else:
                defs[k] = AlarmDef(k, 'rule', f'Drive {d["tag"]} fault ({d["name"]})', 'critical', 'Drives',
                                   addr=d['fault_bit'])
            defs[k + 'W'] = AlarmDef(k + 'W', 'rule', f'Drive {d["tag"]} warning (status word bit 7)', 'warning', 'Drives',
                                     fn=self._drive_bit_fn(d, 7), notify=False)
            defs[k + 'T'] = AlarmDef(k + 'T', 'rule', f'Drive {d["tag"]} thermal warning (motor/drive temperature)',
                                     'warning', 'Drives', fn=self._drive_bit_fn(d, 15))
            defs[k + 'C'] = AlarmDef(k + 'C', 'rule', f'Drive {d["tag"]} current/torque limit', 'warning', 'Drives',
                                     fn=self._drive_bit_fn(d, 14), notify=False)
        # --- robots
        for r in M['robots']:
            if not r.get('active', True):
                continue
            k = f'ROB{r["n"]}'
            defs[k] = AlarmDef(k, 'rule', f'{r["name"]} in FAULT', 'critical', 'Robots', addr=r['fault'])
            if r.get('held'):
                defs[k + 'H'] = AlarmDef(k + 'H', 'rule', f'{r["name"]} motion held', 'warning', 'Robots', addr=r['held'],
                                         notify=False, debounce=10)
        # --- cylinders: PLC reed-switch timeouts (SABO FC77); without PLC supervision the monitor times them itself
        for c in M['cylinders']:
            if c.get('confirmed') is False:      # a movement nobody confirmed yet must never raise an alarm
                continue
            for d_ in ('up', 'dn'):
                k = f'CYL{c["index"]}{d_.upper()}'
                area = c.get('area') or f'Bench {c.get("bench")}'
                if c.get('err_' + d_):
                    defs[k] = AlarmDef(k, 'rule', f'Cylinder {c["index"]} ({c["name"]}) {d_.upper()} feedback timeout '
                                       f'(> {c.get("timeout_s")} s)', 'warning', area, addr=c['err_' + d_], notify=False)
                elif c.get('Q_' + d_.upper()) and c.get('I_' + d_.upper()):
                    defs[k] = AlarmDef(k, 'rule', f'Cylinder {c["index"]} ({c["name"]}) {d_.upper()}: reed switch not '
                                       f'reached within {c.get("timeout_s")} s (monitor supervision)', 'warning', area,
                                       fn=lambda s, i=c['index'], d=d_.upper(): self.cyl_timeouts.get((i, d), 0),
                                       notify=True, debounce=0)
        # --- encoders
        for e in M['encoders']:
            for kk, lab in (('alarm_stop', 'not moving / stopped'), ('alarm_max', 'above max'), ('alarm_min', 'below min'),
                            ('alarm_jump', 'value jump (> 50 increments – noise / loose coupling)'),
                            ('alarm_pos', 'position error')):
                if e.get(kk):
                    k = f'ENC{e["value"]}{kk[6:]}'
                    defs[k] = AlarmDef(k, 'rule', f'Encoder {e["name"]} ({e["value"]}) {lab}', 'warning', 'Encoders',
                                       addr=e[kk])
        # --- power / safety supervision
        for ps in M['power_safety']:
            if ps['addr'].startswith('I') or ps.get('alarm'):
                k = f'PWR{ps["addr"]}'
                defs[k] = AlarmDef(k, 'rule', f'{ps["what"]} – signal OFF', 'critical', 'Power & safety',
                                   fn=self._not_fn(ps['addr']), debounce=2)
        # --- machine specific extra alarm bits (SABO: 6-head gripper M610..M612; B2: OB faults, servo faults ...)
        extra = M.get('extra_alarms')
        if extra is None and M.get('gripper6t'):
            extra = [{'key': f'G6T{ad}', 'addr': ad, 'text': f'6-head gripper: {self.model.comment(ad) or self.model.sym(ad)}',
                      'area': 'Doubling gripper', 'severity': 'critical'} for ad in M['gripper6t']['alarms']]
        for x in extra or []:
            fn = self._expr_fn(x['expr']) if x.get('expr') else self._not_fn(x['addr']) if x.get('neg') else None
            defs[x['key']] = AlarmDef(x['key'], 'rule', x['text'], x.get('severity', 'warning'), x.get('area', ''),
                                      addr=None if fn else x['addr'], fn=fn, notify=x.get('notify', True),
                                      debounce=x.get('debounce', 1.0))
        # --- system
        defs['SYS_COMM'] = AlarmDef('SYS_COMM', 'system', 'No communication with the PLC', 'critical', 'System',
                                    fn=lambda s: None, debounce=0)
        defs['SYS_CPU'] = AlarmDef('SYS_CPU', 'system', 'PLC CPU not in RUN', 'critical', 'System', fn=lambda s: None)
        if self.M.get('scan_time', {}).get('last'):
            defs['SYS_SCAN'] = AlarmDef('SYS_SCAN', 'system',
                                    f'PLC scan time above {self.cfg.get("limits", {}).get("scan_ms", 100)} ms',
                                        'warning', 'System', fn=self._scan_fn, debounce=5)
        defs['SYS_FORCE'] = AlarmDef('SYS_FORCE', 'system', 'Forcing active in the PLC (CPU force table or monitor force block)',
                                     'warning', 'System', fn=lambda s: None, debounce=0)
        for g in self.groups():
            if g.get('no_stall'):
                continue
            k = f'STALL{g["n"]}'
            defs[k] = AlarmDef(k, 'rule', f'Group {g["n"]} ({g["area"]}) in AUTO but no production for '
                               f'{self.cfg.get("limits", {}).get("stall_min", 10)} min', 'warning', g['area'],
                               fn=lambda s, g=g: self._stall(g), debounce=0)
        if (M.get('energy') or {}).get('fields'):
            defs['NRG_V'] = AlarmDef('NRG_V', 'rule', 'Supply voltage out of range or unbalanced (> 2 %)', 'warning',
                                     'Energy', fn=self._voltage_fn, debounce=10)
        # disabled by config
        for k in self.cfg.get('alarms', {}).get('disabled', []):
            defs.pop(k, None)
        zones = {g['n'] for g in M.get('groups', [])}
        for ps in M.get('power_safety', []):      # "Emergency stop circuit zone 10": stops zone 10 only
            mz = re.search(r'\bzone (\d+)\b', ps.get('what') or '', re.I)
            k = f'PWR{ps["addr"]}'
            if mz and k in defs:
                n = int(mz.group(1))
                gz = [g['n'] for g in M.get('groups', []) if re.match(rf'^zone {n}\b', g.get('title') or g.get('area') or '', re.I)]
                if gz or n in zones:
                    defs[k].op_groups = tuple(gz) or (n,)
        for d in M.get('drives', []):            # a drive fault stops its own zone only
            z = d.get('zone')
            if isinstance(z, int) and z in zones:
                for suf in ('', 'S', 'W', 'T', 'C'):
                    if f'DRV{d["tag"]}{suf}' in defs:
                        defs[f'DRV{d["tag"]}{suf}'].op_groups = (z,)
        self.alarm_defs = defs

    def _drive_fault_neg_fn(self, d):
        def fn(s):
            v = s.get(d['fault_bit'])
            if v is None:
                return None
            if d.get('direct_start_bit') and s.get(d['direct_start_bit']):
                return 0          # motor runs direct-on-line: inverter not used
            run = s.get(d['run_bit']) if d.get('run_bit') else None
            return int(not v and bool(run))
        return fn

    def groups(self):
        return [g for g in self.M['groups'] if g.get('area')]

    def _pn_zero_fn(self, in_bytes):
        addrs = [A.parse(f'IB{b0 + i}') for b0, n in in_bytes for i in range(n)]
        addrs = [a for a in addrs if a]

        def fn(s):
            vals = [s.get(a) for a in addrs]
            if not vals or any(v is None for v in vals):
                return None
            return int(all(v == 0 for v in vals))
        return fn

    def _expr_fn(self, e):
        def fn(s):
            try:
                return self.model.eval(e, s)
            except Exception:
                return None
        return fn

    def _drive_bit_fn(self, d, bit, neg=False):
        a = A.parse(f'IW{d["pi"]}')

        def fn(s):
            w = s.get_uword(a) if a else None
            if w is None:
                return None
            v = (w >> bit) & 1
            return 1 - v if neg else v
        return fn

    @staticmethod
    def _not_fn(ad):
        def fn(s):
            v = s.get(ad)
            return None if v is None else 1 - v
        return fn

    def _scan_fn(self, s):
        v = s.get(self.M['scan_time']['last'])
        lim = self.cfg.get('limits', {}).get('scan_ms', 100)
        return None if v is None else int(0 < v < 30000 and v > lim)

    def _voltage_fn(self, s):
        if not self.energy_valid:
            return None
        f = self.M['energy']['fields']
        u = [s.get_real(f[k]) for k in ('U12', 'U23', 'U31')]
        if None in u:
            return None
        lo, hi = self.cfg.get('limits', {}).get('voltage', [360, 440])
        avg = sum(u) / 3
        unb = max(abs(x - avg) for x in u) / avg * 100 if avg else 0
        return int(min(u) < lo or max(u) > hi or unb > 2)

    def _stall(self, g):
        st = self.group_state.get(g['n'])
        if st != 'RUN':
            return 0
        key = g.get('prod_key') or {1: 'pallets_l1', 2: 'pallets_l2'}.get(g.get('line'), 'wagons')
        last = self.prod_last_ts.get(key, self.status['started'])
        since = self.group_state_since.get(g['n'], time.time())
        ref = max(last, since)
        return int(time.time() - ref > 60 * self.cfg.get('limits', {}).get('stall_min', 10))

    # ================================================================ shifts
    def shift_starts(self):
        return self.cfg.get('shifts', {}).get('starts', self.M['shifts']['starts'])

    def current_shift(self, now):
        starts = sorted(datetime.strptime(x, '%H:%M').time() for x in self.shift_starts())
        names = self.cfg.get('shifts', {}).get('names', [f'Shift {i + 1}' for i in range(len(starts))])
        cands = []
        for dd in (-1, 0):
            day = (now + timedelta(days=dd)).date()
            for i, st in enumerate(starts):
                cands.append((datetime.combine(day, st), i))
        cands = [c for c in cands if c[0] <= now]
        start, idx = max(cands)
        nxt_idx = (idx + 1) % len(starts)
        end = datetime.combine(start.date() + (timedelta(days=1) if nxt_idx == 0 else timedelta()), starts[nxt_idx])
        return {'start': start.timestamp(), 'end': end.timestamp(), 'name': names[idx] if idx < len(names) else f'Shift {idx + 1}',
                'label': f'{names[idx] if idx < len(names) else idx + 1} {start:%Y-%m-%d %H:%M}–{end:%H:%M}'}

    # ================================================================ main loop
    def run(self):
        poll = self.cfg.get('plc', {}).get('poll_ms', 300) / 1000
        slow = self.cfg.get('plc', {}).get('slow_ms', 1000) / 1000
        while not self.stop_flag:
            t0 = time.time()
            groups = ('fast', 'slow') if t0 - self.last_slow >= slow else ('fast',)
            snap = self.plc.read_snapshot(self.plan, groups)
            if snap is None:
                self.status['connected'] = False
                self.status['errors'] += 1
                self._system_alarm('SYS_COMM', True)
                time.sleep(min(5, poll * 5))
                continue
            self._system_alarm('SYS_COMM', False)
            if 'slow' in groups:
                self.last_slow = t0
                for k, v in snap.areas.items():
                    if k[0] in ('T', 'C') or (k[0] == 'DB' and str(k[1]) in self.slow_dbs):
                        self.slow_cache[k] = v
            else:
                for k, v in self.slow_cache.items():
                    snap.areas.setdefault(k, v)
            self.status['connected'] = True
            try:
                self.process(snap)
            except Exception:
                log.exception('process failed')
            self.status['last_poll'] = snap.ts
            self.status['poll_ms'] = round((time.time() - t0) * 1000)
            self.status['cycles'] += 1
            dt = poll - (time.time() - t0)
            if dt > 0:
                time.sleep(dt)

    def _system_alarm(self, key, on):
        d = self.alarm_defs.get(key)
        if not d:
            return
        now = time.time()
        if on and key not in self.active:
            self._alarm_start(d, now)
        elif not on and key in self.active:
            self._alarm_end(key, now)

    # ================================================================ processing
    def process(self, snap):
        now = snap.ts
        prev = self.prev
        with self.lock:
            self.snap = snap
        self._apply_holds(now)
        if now - self.last_cpu_check > 10:
            self.last_cpu_check = now
            st = self.plc.cpu_state()
            self.status['cpu'] = st
            self._system_alarm('SYS_CPU', st == 'STOP')
            if self.force_mgr:
                self._system_alarm('SYS_FORCE', self.force_mgr.any_force_active(snap))
        if prev is not None:
            self._log_changes(prev, snap)
        self._trends(snap)
        self._alarms(snap)
        self._production(snap, prev)
        try:
            self.pillars.update(snap)
        except Exception:
            log.exception('pillar tracker')
        if self.kiln is not None:
            try:
                self.kiln.update(snap)
            except Exception:
                log.exception('kiln tracker')
        if self.dryer is not None:
            try:
                self.dryer.update(snap)
            except Exception:
                log.exception('dryer tracker')
        if self.health is not None:
            try:
                self.health.update(snap)
            except Exception:
                log.exception('health watch')
        for k_, until in list(self.event_alarms.items()):
            if now >= until:
                self.event_alarms.pop(k_, None)
                self._alarm_end(k_, now)
        if self.stops_pending:
            self._refine_stops(now)
        try:
            if self._push_cfg():
                self._push_track(snap)
                self._push_dropout_check(now)
            self._line_off_check(now)
        except Exception:
            log.exception('push drop-out / line off')
        try:
            self._breakdown_live(now)
        except Exception:
            log.exception('breakdown live message')
        try:
            self._not_running_check(now)
        except Exception:
            log.exception('not running message')
        self._maintenance(snap, prev)
        self._incidents(now)
        if now - self.last_flush > 2:
            self.hist.flush()
            self.last_flush = now
        if now - self.last_counter_save > 30:
            self.hist.save_counters(dict(self.counters))
            self.last_counter_save = now
        if now - self.last_purge > 3600:
            self.last_purge = now
            r = self.cfg.get('retention', {})
            self.hist.purge(r.get('events_days', 60), r.get('trend_days', 365), r.get('trend_thin_after_days', 7))
        if now >= self.shift['end']:
            old = self.shift
            self.shift = self.current_shift(datetime.fromtimestamp(now))
            self._close_shift_states(old['end'])
            self.pillars.shift_change(old, self.shift)
            self.hist.save_counters(dict(self.counters))
            self.hist.kv_set(f'cnt@{int(self.shift["start"])}', dict(self.counters, _ts=now))
            if self.report_cb:
                threading.Thread(target=self.report_cb, args=(old,), daemon=True).start()
        self.prev = snap

    # ---------------------------------------------------------------- event log
    _skip_rules = None

    def skip_event(self, ad):
        """[machines.logging] event_skip = ["M200-M299", "I3.0", "DB190", "Q5"]: bits kept out of the event log
        (still in the flight recorder). An entry is a byte range of an area, one byte, one bit, or a whole DB."""
        if self._skip_rules is None:
            rules = []
            for x in self.cfg.get('logging', {}).get('event_skip', []) or []:
                x = str(x).strip().upper().replace('E', 'I', 1) if str(x).strip().upper().startswith('E') else str(x).strip().upper()
                m = re.fullmatch(r'DB(\d+)', x)
                if m:
                    rules.append(('DB', int(m.group(1)), None, None)); continue
                m = re.fullmatch(r'([IQM])(\d+)\.(\d)', x)
                if m:
                    rules.append(('BIT', m.group(1), int(m.group(2)), int(m.group(3)))); continue
                m = re.fullmatch(r'([IQM])(\d+)(?:-[IQM]?(\d+))?', x)
                if m:
                    lo = int(m.group(2)); hi = int(m.group(3)) if m.group(3) else lo
                    rules.append(('RANGE', m.group(1), lo, hi))
            self._skip_rules = rules
        if not self._skip_rules:
            return False
        if ad.startswith('DB'):
            db = int(ad[2:ad.index('.')])
            return any(r[0] == 'DB' and r[1] == db for r in self._skip_rules)
        area, rest = ad[0], ad[1:]
        byte, bit = (int(v) for v in rest.split('.'))
        for r in self._skip_rules:
            if r[0] == 'BIT' and r[1] == area and r[2] == byte and r[3] == bit:
                return True
            if r[0] == 'RANGE' and r[1] == area and r[2] <= byte <= r[3]:
                return True
        return False

    def _log_changes(self, prev, snap):
        now = snap.ts
        if now - self.toggle_window > 60:
            limit = self.cfg.get('logging', {}).get('noisy_toggles_per_min', 30)
            for k, n in self.toggle_count.items():
                if n > limit:
                    self.noisy[k] = now
            self.toggle_count.clear()
            self.toggle_window = now
        log_db = self.cfg.get('logging', {}).get('db_bits') or self.M.get('log_dbs', ['7', '8', '900'])
        for key, (buf, valid) in snap.areas.items():
            area, db = key
            if area in ('T', 'C'):
                continue
            if area == 'DB' and str(db) not in log_db:
                continue
            pe = prev.areas.get(key)
            if not pe:
                continue
            pbuf, pvalid = pe
            n = min(len(buf), len(pbuf))
            if buf[:n] == pbuf[:n]:
                continue
            for i in range(n):
                if buf[i] != pbuf[i] and valid[i] and pvalid[i]:
                    if area == 'M' and i in self.clock_bytes:
                        continue
                    if area == 'I' and i in self.analog_in:      # analog value, kept in the trends
                        continue
                    x = buf[i] ^ pbuf[i]
                    for bit in range(8):
                        if x >> bit & 1:
                            ad = f'{area}{i}.{bit}' if area != 'DB' else f'DB{db}.DBX{i}.{bit}'
                            v = buf[i] >> bit & 1
                            self.toggle_count[ad] += 1
                            self.event_ring.append((now, ad, v))
                            if ad in self.noisy and now - self.noisy[ad] < 3600:
                                continue
                            if area in ('I', 'Q') and ad not in self.model.symbols and not self.cfg.get('logging', {}).get(
                                    'log_unnamed_io', True):
                                continue
                            if self.skip_event(ad):
                                continue
                            self.hist.event(now, ad, v)

    # ---------------------------------------------------------------- analog trends
    def analog_tags(self, snap):
        """Current analog values (name -> value)."""
        out = {}
        for d in self.M['drives']:
            if d.get('maybe_disabled'):
                continue
            if d.get('kind') == 'acdp':
                v = d.get('values', {})
                hz = snap.get(v['o_VFD_HZ']) if v.get('o_VFD_HZ') else None
                amp = snap.get(v['o_VFD_AMP']) if v.get('o_VFD_AMP') else None
                out[f'{d["tag"]}.speed_hz'] = hz / 100 if hz is not None else None
                out[f'{d["tag"]}.current'] = amp
                self.drive_live[d['tag']] = {'speed_hz': out[f'{d["tag"]}.speed_hz'], 'current': amp,
                                             'running': int(bool(hz)) if hz is not None else None, 'fault': 0,
                                             'ready': 1, 'warning': 0}
                continue
            if d.get('kind') == 'siemens':
                pi = d['pi']
                sw = snap.get_uword(A.parse(f'IW{pi}'))
                if sw is None:
                    continue
                b_ = d.get('sw_bits') or {}
                spd = snap.get(f'IW{pi + 2}')
                cur = snap.get(f'IW{pi + 4}')
                pct = round(spd * 100 / float(d.get('speed_scale') or 16384), 1) if spd is not None else None
                out[f'{d["tag"]}.speed_pct'] = pct
                out[f'{d["tag"]}.current'] = cur
                self.drive_live[d['tag']] = {'sw': sw, 'speed_hz': None, 'speed_pct': pct, 'current': cur,
                                             'running': (sw >> b_.get('running', 2)) & 1, 'fault': (sw >> b_.get('fault', 3)) & 1,
                                             'warning': (sw >> b_.get('warning', 7)) & 1, 'ready': (sw >> b_.get('ready', 1)) & 1,
                                             'overtemp': 1 - ((sw >> b_.get('overtemp_n', 13)) & 1),
                                             'currlim': 1 - ((sw >> b_.get('currlim_n', 11)) & 1),
                                             'run_bit': None, 'source': 'status word ZSW1 (Siemens)'}
                continue
            if d.get('kind') == 'db_vt':      # kiln fans (Four1): status bits + 0.1 Hz words in the fan's own DB
                run = snap.get(d['run_bit']) if d.get('run_bit') else None
                if run is None:
                    continue
                hz = snap.get(d['hz_word']) if d.get('hz_word') else None
                sp = snap.get(d['hz_sp_word']) if d.get('hz_sp_word') else None
                cur = snap.get(d['current_word']) if d.get('current_word') else None
                hz = round(hz / 10, 1) if hz is not None else None
                out[f'{d["tag"]}.speed_hz'] = hz
                if cur is not None:
                    out[f'{d["tag"]}.current'] = cur
                g = lambda k: (snap.get(d[k]) if d.get(k) else None)   # noqa: E731
                self.drive_live[d['tag']] = {'speed_hz': hz, 'sp_hz': round(sp / 10, 1) if sp is not None else None,
                                             'current': cur, 'running': run, 'fault': g('fault_bit') or 0,
                                             'ready': g('ready_bit'), 'warning': g('overload_bit'),
                                             'overload': g('overload_bit'), 'confirmed': g('cfm_bit'),
                                             'auto': g('auto_bit'), 'local': g('local_bit'), 'source': 'fan DB (kiln)'}
                continue
            if d.get('kind') == 'hardwired':
                hw = d.get('hw') or {}
                fw = snap.get(hw['fwd']) if hw.get('fwd') else None
                rv = snap.get(hw['rev']) if hw.get('rev') else None
                s2 = snap.get(hw['sp2']) if hw.get('sp2') else None
                flt = snap.get(d['fault_bit']) if d.get('fault_bit') else None
                if fw is None and rv is None:
                    continue
                self.drive_live[d['tag']] = {'speed_hz': None, 'current': None, 'running': int(bool(fw or rv)),
                                             'fault': flt, 'warning': None, 'ready': None, 'cmd_fwd': fw, 'cmd_rev': rv,
                                             'speed2': s2, 'source': 'hard-wired outputs'}
                continue
            pi = d['pi']
            sw = snap.get_uword(A.parse(f'IW{pi}'))
            if sw is None:
                # drive words outside the CPU process image (read by the program with L PED): use what the
                # program copies to memory – run / fault bits and the actual-speed word (MAV, 0x4000 = 100 %)
                run = snap.get(d['run_bit']) if d.get('run_bit') else None
                flt = snap.get(d['fault_bit']) if d.get('fault_bit') else None
                mav = snap.get(d['actual_word']) if d.get('actual_word') else None
                if d.get('fault_neg') and flt is not None:
                    flt = int(not flt and bool(run))
                for nm_, (ad_, typ_) in (d.get('analog') or {}).items():
                    v_ = snap.get_real(ad_) if typ_ == 'real' else snap.get(ad_)
                    if v_ is not None and v_ == v_ and abs(v_) < 1e9:
                        out[f'{d["tag"]}.{nm_}'] = round(v_, 3)
                if run is None and flt is None and mav is None:
                    continue
                out[f'{d["tag"]}.speed_pct'] = round(mav * 100 / 16384, 1) if mav is not None else None
                self.drive_live[d['tag']] = {'speed_hz': None, 'speed_pct': out[f'{d["tag"]}.speed_pct'], 'current': None,
                                             'running': run, 'fault': flt, 'warning': None, 'ready': None,
                                             'run_bit': run, 'source': 'program memory (no PIW access)'}
                continue
            spd = snap.get(f'IW{pi + 2}')
            cur = snap.get(f'IW{pi + 4}')
            dcv = snap.get(f'IW{pi + 6}')
            sc = self.cfg.get('drives', {}).get('scale', {})
            out[f'{d["tag"]}.speed_hz'] = round(spd * 100 / 16384, 2) if spd is not None else None
            out[f'{d["tag"]}.current'] = cur * float(sc.get('current', 1)) if cur is not None else None
            out[f'{d["tag"]}.dclink'] = dcv
            self.drive_live[d['tag']] = {'sw': sw, 'speed_hz': out[f'{d["tag"]}.speed_hz'], 'current': out[f'{d["tag"]}.current'],
                                         'dclink': dcv, 'running': (sw >> 11) & 1, 'fault': (sw >> 3) & 1,
                                         'warning': (sw >> 7) & 1, 'ready': (sw >> 1) & 1, 'bus': (sw >> 9) & 1,
                                         'overtemp': (sw >> 15) & 1, 'currlim': (sw >> 14) & 1, 'overvolt': (sw >> 13) & 1,
                                         'run_bit': snap.get(d['run_bit']) if d.get('run_bit') else None,
                                         'cmd_fwd': snap.get(d['cmd'].get('fwd')) if d.get('cmd') else None,
                                         'cmd_rev': snap.get(d['cmd'].get('rev')) if d.get('cmd') else None,
                                         'setpoint_raw': snap.get(f'QW{pi + 2}')}
        for d in self.M['drives']:          # last values while the drive's PROFIBUS slave was present (drop-out record)
            mb = d.get('dp_missing_bit')
            if mb and d['tag'] in self.drive_live and snap.get(mb) == 0:
                lv = self.drive_live[d['tag']]
                self.drive_last_ok[d['tag']] = (snap.ts, {k: lv.get(k) for k in (
                    'sw', 'running', 'fault', 'ready', 'warning', 'bus', 'speed_hz', 'speed_pct', 'current',
                    'cmd_fwd', 'cmd_rev', 'run_bit', 'source') if k in lv})
        for e in self.M['encoders']:
            v = snap.get(e['value'])
            if v is not None:
                out[f'ENC.{e["value"]}'] = v
        st = self.M.get('scan_time', {})
        for k, kk in (('scan.last', 'last'), ('scan.max', 'max')):
            v = snap.get(st[kk]) if st.get(kk) else None
            if v is not None:
                out[k] = v
        ef = (self.M.get('energy') or {}).get('fields')
        u = [snap.get_real(ef[k]) for k in ('U12', 'U23', 'U31', 'I1', 'I2', 'I3', 'P')] if ef else [None]
        if None not in u:
            self.energy_valid = all(250 < x < 600 for x in u[:3]) and all(-1 <= x < 5000 for x in u[3:6])
            if self.energy_valid:
                for k, v in zip(('U12', 'U23', 'U31', 'I1', 'I2', 'I3', 'P_kW'), u):
                    out[f'energy.{k}'] = round(v / 1000, 3) if k == 'P_kW' else round(v, 1)
        for c in self.M['cylinders']:
            v = snap.get(c['cnt_word']) if c.get('cnt_word') else None
            if v is not None:
                out[f'cyl{c["index"]}.cnt'] = v
        PP = self.M.get('pillars') or {}
        for k, ad in (('pillar.layers', PP.get('layers')), ('pillar.wagon_code', (PP.get('wagon_code') or {}).get('addr'))):
            v = snap.get(ad) if ad else None
            if v is not None:
                out[k] = v                      # kept in the trend so the counter's exact sequence can be checked
        for k, (ad, typ) in (self.M.get('trend_points') or {}).items():
            v = snap.get_real(ad) if typ == 'real' else snap.get(ad)
            if v is not None and v == v and abs(v) < 1e9:
                out[k] = round(v, 3)
        kt = (self.M.get('energy') or {}).get('kwh_total')
        if kt:
            v = snap.get_real(kt)
            if v is not None and v == v and 0 <= v < 1e12:
                self.energy_valid = True
                out['energy.kWh_meter'] = round(v, 1)
                last = self.trend_last.get('_kwh')
                now = snap.ts
                if last is not None:
                    dv = v - last[1]
                    if 0 <= dv < 50:
                        self.counters['energy.kWh'] += dv
                        self._kwh_win.append((now, dv))
                while self._kwh_win and now - self._kwh_win[0][0] > 120:
                    self._kwh_win.popleft()
                if last is not None and now - self.status['started'] > 120:
                    out['energy.P_kW_avg2min'] = round(sum(x[1] for x in self._kwh_win) * 30, 1)
                self.trend_last['_kwh'] = (now, v)
        for ad, typ in list((self.user_trends or {}).items()):
            v = snap.get_real(ad) if typ == 'real' else snap.get(ad)
            if v is not None and v == v and abs(v) < 1e12:
                out[ad] = round(v, 3)
        for k, ad in self.cfg.get('trend_extra', {}).items():
            v = snap.get(ad)
            if v is not None:
                out[k] = v
        return out

    def _trends(self, snap):
        now = snap.ts
        vals = self.analog_tags(snap)
        self.analog_ring.append((now, vals))
        lg = self.cfg.get('logging', {})
        db = lg.get('trend_deadband', {})
        rule = dict(rel=lg.get('trend_deadband_pct', 0.5) / 100, abs_=lg.get('trend_deadband_min', 0.1),
                    min_s=lg.get('trend_min_interval_s', 5), max_s=lg.get('trend_max_interval_s', 300))
        for k, v in vals.items():
            if v is None:
                continue
            last = self.trend_last.get(k)
            if trend_should_store(last, now, v, band=db.get(k.split('.')[-1]), **rule):
                self.hist.trend(now, k, v)
                self.trend_last[k] = (now, v)
        # energy integration (kWh) from a power measurement (meters with U/I/P)
        if self.energy_valid and 'energy.P_kW' in vals and self.prev is not None:
            dt = now - self.prev.ts
            if 0 < dt < 10:
                self.counters['energy.kWh'] += vals['energy.P_kW'] * dt / 3600

    # ---------------------------------------------------------------- alarms
    def _alarm_value(self, d, snap):
        if d.fn:
            return d.fn(snap)
        if d.addr:
            return snap.get(d.addr)
        return None

    def _alarms(self, snap):
        now = snap.ts
        for k, d in self.alarm_defs.items():
            if d.source == 'system' and d.fn is not self._scan_fn:
                continue
            v = self._alarm_value(d, snap)
            if v is None:
                continue
            if v:
                self.pending_off.pop(k, None)
                if k not in self.active:
                    t0 = self.pending_on.setdefault(k, now)
                    if now - t0 >= d.debounce:
                        self.pending_on.pop(k, None)
                        self._alarm_start(d, t0)
            else:
                self.pending_on.pop(k, None)
                if k in self.active:
                    t0 = self.pending_off.setdefault(k, now)
                    if now - t0 >= 1.5:
                        self.pending_off.pop(k, None)
                        self._alarm_end(k, t0)

    def _alarm_start(self, d, ts):
        det = {'addr': d.addr, 'hint': d.hint}
        if d.key in self.dp_drive:             # PROFIBUS drive drop-out: what the drive said just before, push timing
            tag = self.dp_drive[d.key]
            lo = self.drive_last_ok.get(tag)
            det['drive'] = dict(lo[1], tag=tag, age_s=round(ts - lo[0], 1)) if lo else {'tag': tag}
            det['push_age_s'] = round(ts - self.push_last, 1) if self.push_last is not None else None
            det['others'] = sorted(k for k in self.active if k != d.key and re.match(r'^DP\d+M$', k))
        cur = self.hist.execute('INSERT INTO alarms(key,source,no,text,severity,area,start,details) VALUES(?,?,?,?,?,?,?,?)',
                                (d.key, d.source, d.no, d.text, d.severity, d.area, ts, json.dumps(det)))
        self.active[d.key] = {'id': cur.lastrowid, 'start': ts, 'def': d}
        try:
            from .plantpower import PLANT
            if PLANT.is_power(self, d):
                PLANT.report(self, ts, d.text)
        except Exception:
            log.exception('plant power watch')
        if d.severity == 'critical':
            self.pending_incidents.append({'key': d.key, 'ts': ts, 'due': ts + self.cfg.get('recorder', {}).get('post_s', 20),
                                           'alarm_id': cur.lastrowid, 'title': d.text,
                                           'trace': self._auto_trace(d)})
        if d.notify and self.cfg.get('notify', {}).get('enabled', True):
            sev_ok = d.severity in self.cfg.get('notify', {}).get('severities', ['critical'])
            if sev_ok:
                body = f'{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M:%S}  area: {d.area}'
                if d.hint:
                    body += f'\nSignals: {d.hint}'
                tr = self.pending_incidents[-1]['trace'] if d.severity == 'critical' and self.pending_incidents else None
                if tr and tr.get('root_causes'):
                    rc = tr['root_causes'][:3]
                    body += '\nLikely cause: ' + '; '.join(f'{r["addr"]} {r.get("comment") or r.get("name")} = {r["v"]} '
                                                         f'(needs {r["want"]})' for r in rc)
                self.notifier.alert(d.text, body, d.severity, key=d.key)

    def _alarm_end(self, key, ts):
        a = self.active.pop(key, None)
        if a:
            self.hist.execute('UPDATE alarms SET end=? WHERE id=?', (ts, a['id']))

    def _auto_trace(self, d):
        """At alarm time: why did the affected group's AUTO drop / why is the alarm condition true."""
        try:
            if d.addr and d.addr in self.model.writers:
                return self.model.trace(d.addr, self.snap, want=0, max_depth=5)
        except Exception:
            log.exception('trace failed')
        return None

    def ack(self, ids, user):
        for i in ids:
            self.hist.execute('UPDATE alarms SET ack=?, ack_by=? WHERE id=? AND ack IS NULL', (time.time(), user, i))

    def event_alarm(self, key, text, severity='warning', area='', hint='', hold_s=600, notify=True):
        """One-off alarm for an event (e.g. a pillar left incomplete): shown as active for hold_s, kept in the
        alarm history and sent like the other alerts (notify=True sends it whatever its severity)."""
        if key in self.active:
            self._alarm_end(key, time.time())
        d = AlarmDef(key, 'rule', text, severity, area, hint=hint, notify=False)
        self._alarm_start(d, time.time())
        self.event_alarms[key] = time.time() + hold_s
        if notify and self.cfg.get('notify', {}).get('enabled', True):
            try:
                self.notifier.alert(text, f'{datetime.now():%Y-%m-%d %H:%M:%S}  area: {area}' + (f'\n{hint}' if hint else ''),
                                    severity, key=key)
            except Exception:
                log.exception('notify')

    def active_list(self):
        out = []
        for k, a in sorted(self.active.items(), key=lambda x: -x[1]['start']):
            d = a['def']
            out.append({'id': a['id'], 'key': k, 'text': d.text, 'severity': d.severity, 'area': d.area,
                        'start': a['start'], 'addr': d.addr, 'hint': d.hint, 'source': d.source})
        return out

    # ---------------------------------------------------------------- flight recorder
    def _incidents(self, now):
        keep = []
        pre = self.cfg.get('recorder', {}).get('pre_s', 60)
        for inc in self.pending_incidents:
            if now < inc['due']:
                keep.append(inc)
                continue
            t0, t1 = inc['ts'] - pre, inc['due']
            ev = [(ts, ad, v) for ts, ad, v in self.event_ring if t0 <= ts <= t1]
            evs = [{'ts': ts, 'addr': ad, 'v': v, 'name': self.model.sym(ad), 'comment': self.model.comment(ad)}
                   for ts, ad, v in ev]
            series = defaultdict(list)
            for ts, vals in self.analog_ring:
                if t0 <= ts <= t1:
                    for k, v in vals.items():
                        if v is not None:
                            series[k].append((round(ts, 2), v))
            # keep only series that moved
            series = {k: v for k, v in series.items() if len({x[1] for x in v}) > 1}
            others = [{'key': k, 'text': a['def'].text, 'start': a['start']} for k, a in self.active.items()
                      if abs(a['start'] - inc['ts']) < 10]
            others.sort(key=lambda r: r['start'])
            data = {'alarm': inc['key'], 'title': inc['title'], 'ts': inc['ts'], 'window': [t0, t1], 'events': evs[-3000:],
                    'series': series, 'first_out': others, 'trace': inc.get('trace')}
            cur = self.hist.execute('INSERT INTO incidents(ts,alarm_key,title,data) VALUES(?,?,?,?)',
                                    (inc['ts'], inc['key'], inc['title'], json.dumps(data)))
            self.hist.execute('UPDATE alarms SET incident=? WHERE id=?', (cur.lastrowid, inc['alarm_id']))
        self.pending_incidents = keep

    # ---------------------------------------------------------------- production & states
    def robots_in_use(self):
        v = self.cfg.get('robots', {}).get('in_use')
        return bool(self.M.get('robots_in_use', True) if v is None else v) and bool(self.M.get('robots'))

    def prod_counters(self):
        P = self.M['production']
        if P.get('counters'):
            out = [dict(c) for c in P['counters']]
        else:   # older machine.json (SABO before the multi-machine version)
            out = [{'key': 'wagons', 'kind': 'edge', 'addr': P.get('wagon_edge'), 'line': 'wagon',
                    'recipe': P.get('recipe_db_common'), 'alt_total': P.get('wagons_total')},
                   {'key': 'pallets_l1', 'kind': 'total', 'addr': P.get('pallets_l1_total'), 'line': 'L1', 'recipe': P.get('recipe_db_l1')},
                   {'key': 'pallets_l2', 'kind': 'total', 'addr': P.get('pallets_l2_total'), 'line': 'L2', 'recipe': P.get('recipe_db_l2')}]
        pc = self.cfg.get('production', {})
        for c in out:
            if c['key'] == 'wagons' and pc.get('wagon_source') == 'plc' and c.get('alt_total'):
                c.update(kind='total', addr=c['alt_total'])
            if c['kind'] == 'edge' and c['key'] == 'wagons' and pc.get('wagon_edge'):
                c['addr'] = pc['wagon_edge']
            # pillar arithmetic from config.toml ([machines.production] pillars_per_push / pushes_per_wagon /
            # pillars_per_wagon / wagons_per_count) – machine.json gives the defaults
            f = {k: float(pc.get(k, P.get(k, d)) or d) for k, d in (('pillars_per_push', 1), ('pushes_per_wagon', 1),
                                                                    ('pillars_per_wagon', 0), ('wagons_per_count', 1))}
            if not f['pillars_per_wagon']:
                f['pillars_per_wagon'] = f['pillars_per_push'] * f['pushes_per_wagon']
            if c.get('div_by'):
                c['div'] = f.get(c['div_by'], 1)
            sb = c.get('scale_by')
            if sb:
                sc = 1.0
                for k in ([sb] if isinstance(sb, str) else sb):
                    sc *= f.get(k, 1)
                c['scale'] = sc
        for cc in pc.get('check_counters', []):      # independent checks from config.toml (e.g. pusher limit switch)
            out.append(dict(cc, check=True, line=cc.get('line', 'check')))
        if not self.robots_in_use():
            out = [c for c in out if not c.get('robot')]
        return [c for c in out if c.get('addr')]

    def _production(self, snap, prev):
        now = snap.ts
        fmt = self.M['production'].get('formats', {})
        for c in self.prod_counters():
            key, ad = c['key'], c['addr']
            v = snap.get(ad)
            if v is None:
                continue
            delta = 0
            if c['kind'] == 'tracker':        # counted by a tracker (kiln cars: push position 1-2-3)
                continue
            if c['kind'] == 'time':
                if prev is not None and v == 1:
                    dt = now - prev.ts
                    if 0 < dt < 10:
                        self.prod_time_acc[key] += dt
                if self.prod_time_acc[key] >= 60:
                    mins = int(self.prod_time_acc[key] // 60)
                    self.prod_time_acc[key] -= mins * 60
                    self.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (now, c.get('line', key), key, mins, '', None))
                    self.prod_last_ts[key] = now
                    self.counters[f'prod.{key}'] += mins
                continue
            if c['kind'] == 'edge':
                if prev is not None and v == 1 and prev.get(ad) == 0:
                    delta = 1
            elif c['kind'] == 'coded':
                # B3 FB190: value = wagons × base + pillars on the wagon in progress (base 10, 3 pillars per wagon)
                base, per = int(c.get('base', 10)), int(c.get('per_wagon', 3))
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    continue
                val = v // base if c.get('part') == 'wagons' else (v // base) * per + v % base
                last = self.prod_last.get(key)
                lim = 50
                if last is None and f'prod_last.{key}' in self.counters:
                    # first read after a BrickMon restart: the PLC kept counting while BrickMon was off – catch up
                    last = int(self.counters[f'prod_last.{key}'])
                    lim = int(c.get('catchup_max', 500))
                    catchup = True
                else:
                    catchup = False
                if last is not None and val != last:
                    d = val - last if val > last else (val if val < lim else 0)   # day / shift reset
                    delta = d if 0 < d < lim else 0
                    # live: one cycle adds 2 pillars (1 wagon); a bigger jump without catch-up is the counter being
                    # set / corrected in the PLC, not production
                    mx = int(c.get('max_step', 1 if c.get('part') == 'wagons' else 4))
                    if not catchup and delta > mx:
                        log.warning('%s: PLC counter jumped by %s (%s -> %s) – not counted as production', key, delta, last, val)
                        delta = 0
                self.prod_last[key] = val
                self.counters[f'prod_last.{key}'] = val
            else:
                last = self.prod_last.get(key)
                if last is not None and v != last:
                    d = v - last if v > last else (v if v < 1000 else 0)  # reset handling
                    delta = d if 0 < d < 50 else 0
                self.prod_last[key] = v
            if delta and c.get('scale'):
                delta *= c['scale']
            if delta and c.get('div') and c['div'] > 1:
                rk = f'prod_rem.{key}'          # remainder kept with the counters (survives a restart)
                self.counters[rk] += delta
                delta = int(self.counters[rk] // c['div'])
                self.counters[rk] -= delta * c['div']
            if delta:
                rdb = snap.get(c['recipe']) if c.get('recipe') else None
                fname = fmt.get(str(rdb), str(rdb) if rdb else '')
                if c['kind'] == 'coded' and catchup:
                    fname = 'catch-up'          # made while BrickMon was off, counted at its restart
                lt = self.prod_last_ts.get(key)
                cyc = round(now - lt, 1) if lt else None
                self.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)',
                                  (now, c.get('line', key), key, delta, fname, cyc))
                self.prod_last_ts[key] = now
                self.counters[f'prod.{key}'] += delta
        # group states
        for g in self.groups():
            run = snap.get(g['auto_run'])
            man = snap.get(g['manual_run']) if g.get('manual_run') else None
            aux_a = snap.get(g['aux_auto']) if g.get('aux_auto') else None
            aux_m = snap.get(g['aux_man']) if g.get('aux_man') else None
            pbits = g.get('problem_bits') or [f'M{100 + i}.7' for i in g.get('alarm_groups', [])]
            prob = any(snap.get(b) for b in pbits) or any(
                a['def'].source == 'plc' and a['def'].severity == 'critical' and set(a['def'].groups) & set(g.get('alarm_groups', []))
                for a in self.active.values())
            local = snap.get(g['local_bit']) if g.get('local_bit') else None
            if run is None:
                continue
            if run:
                st = 'RUN'
            elif prob:
                st = 'FAULT'
            elif man or aux_m or local:
                st = 'MANUAL'
            elif aux_a:
                st = 'STARTING'
            else:
                st = 'STOPPED'
            old = self.group_state.get(g['n'])
            if st != old:
                since = self.group_state_since.get(g['n'])
                if old is not None and since is not None:
                    self.hist.execute('INSERT INTO states VALUES(?,?,?,?)', (since, now, g['n'], old))
                self.group_state[g['n']] = st
                self.group_state_since[g['n']] = now
                if st == 'RUN':
                    self.run_start[g['n']] = now
                if old == 'RUN' and st != 'RUN':
                    self._stop_begin(g, now, st)
                if st == 'RUN' and g['n'] in self.open_stops:
                    self._stop_end(g['n'], now)
        self._idle_update(snap, now)

    def _idle_update(self, snap, now):
        """Machine idle period: no operating group in RUN. No PLC data → unchanged (offline has its own alarm)."""
        if not any(snap.get(g['auto_run']) is not None for g in self.groups()):
            return
        running = any(self.group_state.get(g['n']) == 'RUN' for g in self.groups())
        if running:
            if self.idle_since is not None and self.notrun_sent is True:
                self.notifier.alert(f'{self.machine_name()} running again after {round((now - self.idle_since) / 60)} min',
                                    f'Not running since {datetime.fromtimestamp(self.idle_since):%H:%M}.', severity='info',
                                    key=f'NOTRUNEND{int(self.idle_since)}')
            self.idle_since, self.notrun_sent = None, False
        elif self.idle_since is None:
            self.idle_since, self.notrun_sent = now, False

    def _not_running_check(self, now):
        if self.idle_since is None or self.notrun_sent:
            return
        thr = float(self._bd_cfg().get('not_running_after_min', 20)) * 60
        if thr <= 0 or now - self.idle_since < thr:
            return
        db = self.hist.db
        with self.hist.lock:
            ann = db.execute('SELECT COUNT(*) FROM breakdowns b JOIN stops s ON s.id=b.stop_id '
                             'WHERE b.announced IS NOT NULL AND s.start>=?', (self.idle_since - 60,)).fetchone()[0]
            last = db.execute('SELECT b.data FROM stops s LEFT JOIN breakdowns b ON b.stop_id=s.id '
                              'ORDER BY s.start DESC LIMIT 1').fetchone()
        if ann:
            self.notrun_sent = 'skip'          # a breakdown message already covers this stoppage
            return
        states = ', '.join(f'{g.get("title") or g["area"]}: {self.group_state.get(g["n"], "?")}' for g in self.groups())
        body = f'Not running since {datetime.fromtimestamp(self.idle_since):%H:%M}. {states}.'
        if last and last[0]:
            try:
                body += '\nLast stop: ' + json.loads(last[0]).get('text', '')
            except ValueError:
                pass
        self.notifier.alert(f'{self.machine_name()} not running for {round((now - self.idle_since) / 60)} min', body,
                            severity='info', key=f'NOTRUN{int(self.idle_since)}')
        self.notrun_sent = True

    def _alarm_for_group(self, d, g):
        """An alarm with groups counts only for the operating groups holding one of them; one without groups
        (BrickMon rule / system alarm) counts for every group."""
        if getattr(d, 'op_groups', ()):
            return g['n'] in d.op_groups
        if d.groups:
            return bool(set(d.groups) & set(g.get('alarm_groups', []) + [0]))
        return d.source in ('rule', 'system')

    # ---- [breakdowns] push_dropout = {alarms = ["DP26M"], bits = ["M6.2", "Q2.1"], window_s = 60, max_s = 120}
    def _push_cfg(self):
        return self._bd_cfg().get('push_dropout') or {}

    def _push_track(self, snap):
        bits = self._push_cfg().get('bits') or []
        if any(snap.get(b) for b in bits):
            self.push_last = snap.ts

    def _at_push(self, t):
        return self.push_last is not None and 0 <= t - self.push_last <= float(self._push_cfg().get('window_s', 60))

    def _push_dropout_check(self, now):
        """A drop-out excused at the push that goes on longer than max_s: from then on it is the stop's cause."""
        pc = self._push_cfg()
        mx = float(pc.get('max_s', 120))
        for k in pc.get('alarms') or []:
            a = self.active.get(k)
            if not a or now - a['start'] < mx or (k, a['start']) in self._push_upgraded:
                continue
            self._push_upgraded.add((k, a['start']))
            d = a['def']
            for g in self.groups():
                sid = self.open_stops.get(g['n'])
                if sid is None or not self._alarm_for_group(d, g):
                    continue
                r = self.hist.db.execute('SELECT kind, start FROM stops WHERE id=?', (sid,)).fetchone()
                if r and r[0] != 'fault' and r[1] >= a['start'] - 15:
                    self.hist.execute("UPDATE stops SET kind='fault', cause_key=?, cause_text=? WHERE id=?",
                                      (k, f'{d.text} (lasted more than {round(mx)} s after the push)', sid))
                    try:
                        self.explain_stop(sid, now)
                    except Exception:
                        log.exception('breakdown explanation')

    # ---- [breakdowns] line_off_after_min = 120: long shutdown, only a slave-missing alarm (drives powered off)
    def _line_off_check(self, now):
        bd = self._bd_cfg()
        thr = float(bd.get('line_off_after_min', 0) or 0) * 60
        if thr <= 0 or self.idle_since is None or now - self.idle_since < thr:
            return
        rx = re.compile(bd.get('line_off_causes') or r'^(DP\d+M|PN\d+)$')
        for n, sid in list(self.open_stops.items()):
            r = self.hist.db.execute('SELECT kind, start, cause_key, cause_text FROM stops WHERE id=?', (sid,)).fetchone()
            if not r or r[0] == 'line off' or r[1] < self.idle_since - 60:
                continue
            if r[2] and not rx.match(r[2]):
                continue
            txt = f'Line shut down: no group running for more than {round(thr / 60)} min'
            if r[3]:
                txt += f' ({r[3]})'
            self.hist.execute("UPDATE stops SET kind='line off', cause_text=? WHERE id=?", (txt, sid))
            try:
                self.explain_stop(sid, now)
            except Exception:
                log.exception('breakdown explanation')

    def power_event(self, ev):
        """Called by the plant power watch: record the event and turn this machine's stops of that moment into
        'power cut' (not breakdowns)."""
        lst = [e for e in (self.hist.kv_get('power_events') or []) if abs(e['start'] - ev['start']) > 1]
        lst.append({'start': ev['start'], 'end': ev['end'], 'machines': ev['machines']})
        self.hist.kv_set('power_events', sorted(lst, key=lambda e: e['start'])[-200:])
        self.power_until = max(self.power_until, ev['end'] + 300)
        self.hist.execute("UPDATE stops SET kind='power cut', cause_text='Plant power event – ' || COALESCE(cause_text, '') "
                          "WHERE start BETWEEN ? AND ? AND kind != 'power cut'", (ev['start'] - 60, ev['end'] + 120))

    def _drive_trip(self, tag, now):
        """[drives] trips_24h (5): a drive tripping again and again (fan, motor, its supply) – one warning per 24 h."""
        n = int((self.cfg.get('drives') or {}).get('trips_24h', 5))
        q = self._trips.setdefault(tag, deque())
        q.append(now)
        while q and now - q[0] > 86400:
            q.popleft()
        last = self._trip_alerted.get(tag)
        if n > 0 and len(q) >= n and (last is None or now - last > 86400):
            self._trip_alerted[tag] = now
            self.event_alarm(f'DRVTRIPS:{tag}', f'Drive {tag}: {len(q)} faults in 24 h – check the motor, the drive and '
                             f'its supply', 'warning', area='Drives', hold_s=3600)
            return True
        return False

    def cycle_counters(self):
        return self.cfg.get('maintenance', {}).get('cycle_counters', self.M.get('cycle_counters', {})) or {}

    def counter_names(self):
        """Names of the cyc:* counters in use (cycle counters + short-run counters)."""
        return set(self.cycle_counters()) | set(self.cfg.get('short_runs') or {})

    def _short_runs(self, snap, prev):
        """[machines.short_runs] name = {addr, max_s}: runs of an output shorter than max_s (e.g. extruder)."""
        for name, sr in (self.cfg.get('short_runs') or {}).items():
            ad = sr.get('addr')
            v, pv = snap.get(ad), prev.get(ad)
            if v is None or pv is None:
                continue
            k = f'_sr_{name}'
            if v and not pv:
                self.counters[k] = snap.ts
            elif pv and not v and self.counters.get(k):
                if snap.ts - self.counters[k] < float(sr.get('max_s', 120)):
                    self.counters[f'cyc:{name}'] += 1
                self.counters[k] = 0

    def _follow_group(self, g, now, sid):
        """[breakdowns] follow = {lead = 1, groups = [2, 4], window_s = 60}: a follower group stopping with the lead
        group is part of the lead's stop ('follows'), so one line stop is counted once."""
        fc = self._bd_cfg().get('follow') or {}
        lead = fc.get('lead')
        if not lead:
            return
        win = float(fc.get('window_s', 60))
        followers = set(fc.get('groups') or [])
        db = self.hist.db
        title = next((x.get('title') or x.get('area') for x in self.groups() if x['n'] == lead), f'group {lead}')
        if g['n'] in followers:
            lid = self.open_stops.get(lead)
            r = db.execute('SELECT start FROM stops WHERE id=?', (lid,)).fetchone() if lid else None
            if r and abs(now - r[0]) <= win:
                self.hist.execute("UPDATE stops SET kind='follows', cause_text=? WHERE id=? AND kind!='fault'",
                                  (f'Stopped with {title}', sid))
        elif g['n'] == lead:
            for n in followers:
                fid = self.open_stops.get(n)
                r = db.execute('SELECT start FROM stops WHERE id=?', (fid,)).fetchone() if fid else None
                if r and abs(now - r[0]) <= win:
                    self.hist.execute("UPDATE stops SET kind='follows', cause_text=? WHERE id=? AND kind!='fault'",
                                      (f'Stopped with {title}', fid))

    def _stop_begin(self, g, now, st):
        cands = []
        excused = []
        push_alarms = set(self._push_cfg().get('alarms') or [])
        at_push = bool(push_alarms) and self._at_push(now)
        for k, a in self.active.items():
            d = a['def']
            if d.severity != 'critical' or not self._alarm_for_group(d, g):
                continue
            rs = self.run_start.get(g['n'])
            if rs is not None and a['start'] < rs - 2:
                continue            # already on when the group started: it did not stop it
            if at_push and k in push_alarms:
                excused.append(d.text)
                continue
            cands.append((a['start'], k, d.text))
        cands.sort()
        recent = [c for c in cands if now - 15 <= c[0] <= now + 2]
        cause = (recent or cands or [(None, '', '')])[0]
        mv = self._stop_movement(g, now)
        if not cause[1] and mv and mv['timed_out']:     # BrickMon's own movement time-out counts as an alarm
            cause = (now, f'CYL{mv["index"]}{mv["dir"]}', f'{mv["name"]} {mv["dir"]}: end sensor {mv["sensor"]} not reached')
        kind = 'fault' if cause[1] else ('manual' if st == 'MANUAL' else 'operator/no alarm')
        text = cause[2]
        if not cause[1] and excused:
            kind = 'manual' if st == 'MANUAL' else 'push'
            text = f'During the push: {excused[0]} – short drop-out, not counted as a fault'
        elif not cause[1]:
            try:
                tr = self.model.trace(g['auto_run'], self.snap, want=1, max_depth=6)
                rc = [r for r in tr['root_causes'] if r['v'] is not None][:3]
                if rc:
                    text = 'No alarm. Missing: ' + '; '.join(f'{r["addr"]} {r.get("comment") or r.get("name")}' for r in rc)
            except Exception:
                pass
        self.hist.execute('UPDATE stops SET end=? WHERE grp=? AND end IS NULL AND id!=?',
                          (now, g['n'], self.open_stops.get(g['n']) or -1))      # left open by a restart
        cur = self.hist.execute('INSERT INTO stops(grp,start,kind,cause_key,cause_text) VALUES(?,?,?,?,?)',
                                (g['n'], now, kind, cause[1], text))
        self.open_stops[g['n']] = cur.lastrowid
        if now <= self.power_until:
            self.hist.execute("UPDATE stops SET kind='power cut', cause_text=? WHERE id=?",
                              (f'Plant power event – {text}' if text else 'Plant power event', cur.lastrowid))
        try:
            self._follow_group(g, now, cur.lastrowid)
        except Exception:
            log.exception('follow group')
        if not cause[1]:
            self.stops_pending.append((cur.lastrowid, g, now, st))
        try:
            self.explain_stop(cur.lastrowid, now, movement=mv)
        except Exception:
            log.exception('breakdown explanation')

    def _refine_stops(self, now):
        """An alarm may appear a moment after the group stopped (debounce): re-attribute the cause."""
        keep = []
        for sid, g, t0, st in self.stops_pending:
            if now - t0 < 6:
                keep.append((sid, g, t0, st))
                continue
            db = self.hist.db
            push_alarms = set(self._push_cfg().get('alarms') or [])
            row = None
            for r_ in db.execute("SELECT key, text FROM alarms WHERE severity='critical' AND start BETWEEN ? AND ? "
                                 "ORDER BY start", (t0 - 15, t0 + 6)).fetchall():
                if r_[0] in push_alarms and self._at_push(t0):
                    continue
                row = r_
                break
            if row:
                ok = True
                d = self.alarm_defs.get(row[0])
                if d and d.groups and not (set(d.groups) & set(g.get('alarm_groups', []) + [0])):
                    ok = False
                if ok:
                    self.hist.execute("UPDATE stops SET kind='fault', cause_key=?, cause_text=? WHERE id=?", (row[0], row[1], sid))
                    try:
                        self.explain_stop(sid, now)
                    except Exception:
                        log.exception('breakdown explanation')
        self.stops_pending = keep

    # ---------------------------------------------------------------- breakdown explanation
    def _bd_cfg(self):
        return self.cfg.get('breakdowns', {}) or {}

    def machine_name(self):
        return self.cfg.get('name') or self.M.get('machine', {}).get('name') or self.cfg.get('id', '')

    def movement_status(self, now):
        """Watched movements that are moving, timed out or flagged slow right now."""
        out = []
        for c in self.M.get('cylinders', []):
            if c.get('confirmed') is False:
                continue
            i = c['index']
            st = self.cyl_state.get(f'cyl{i}') or {}
            for d_ in ('UP', 'DN'):
                if not c.get('Q_' + d_):
                    continue
                moving = st.get('move') == d_ and st.get('t0')
                timed_out = self.cyl_timeouts.get((i, d_)) == 1
                fl = self.cyl_flags.get((i, d_), {})
                if not (moving or timed_out or fl.get('slow')):
                    continue
                out.append({'index': i, 'name': c.get('name') or c.get('title'), 'dir': d_, 'area': c.get('area') or '',
                            'valve': (c.get('Q_' + d_) or {}).get('addr'), 'sensor': (c.get('I_' + d_) or {}).get('addr'),
                            'elapsed': round(now - st['t0'], 1) if moving else fl.get('recent'),
                            'baseline': self.counters.get(f'cyl:{i}:{d_.lower()}:baseline'), 'limit': c.get('timeout_s'),
                            'timed_out': timed_out, 'slow': bool(fl.get('slow')), 'moving': bool(moving)})
        return out

    def _stop_movement(self, g, now):
        areas = {x.get('area') for x in self.groups()}
        ms = [m for m in self.movement_status(now)          # a movement of another zone did not stop this one
              if not m['area'] or m['area'] not in areas or m['area'] == g.get('area')]
        for m in ms:
            if m['timed_out']:
                return m
        for m in ms:
            if m['moving'] and m['elapsed'] is not None and (
                    (m['limit'] and m['elapsed'] > 0.7 * m['limit']) or (m['baseline'] and m['elapsed'] > 1.5 * m['baseline'])):
                return m
        for m in ms:
            if m['slow'] and m['area'] and m['area'] == g.get('area'):
                return m
        return None

    def _bd_row(self, sid):
        r = self.hist.db.execute('SELECT data, announced, ended_sent FROM breakdowns WHERE stop_id=?', (sid,)).fetchone()
        return (json.loads(r[0]) if r and r[0] else {}), (r[1] if r else None), (r[2] if r else None)

    def _first_signal(self, t):
        for ts, ad, v in reversed(self.event_ring):
            if ts > t:
                continue
            if ts < t - 10:
                break
            if ad.startswith('I'):
                return f'{ad} {self.model.comment(ad) or self.model.sym(ad) or ""} → {v}'.strip()
        return None

    def explain_stop(self, sid, now, movement=None, also=None):
        with self.hist.lock:      # also called from web threads: one user of the shared connection at a time
            return self._explain_stop_locked(sid, now, movement, also)

    def _explain_stop_locked(self, sid, now, movement=None, also=None):
        from core import breakdowns as BD
        db = self.hist.db
        r = db.execute('SELECT id, grp, start, end, kind, cause_key, cause_text FROM stops WHERE id=?', (sid,)).fetchone()
        if not r:
            return None
        stop = dict(zip(('id', 'grp', 'start', 'end', 'kind', 'cause_key', 'cause_text'), r))
        old, _, _ = self._bd_row(sid)
        g = next((x for x in self.M['groups'] if x['n'] == stop['grp']), {})
        mv = movement if movement is not None else old.get('movement')
        if mv is None and (stop['cause_key'] or '').startswith('CYL'):
            mv = next((m for m in self.movement_status(now) if f'CYL{m["index"]}{m["dir"]}' == stop['cause_key']), None)
        first = old.get('first_out')
        if first is None:
            fs = self._first_signal(stop['start']) if stop['kind'] == 'fault' else None
            first = [fs] if fs else []
        cfg = self._bd_cfg()
        days = float(cfg.get('history_days', 7))
        facts = {'machine': self.machine_name(), 'group': g.get('title') or g.get('area') or f'group {stop["grp"]}',
                 'movement': mv, 'first_out': first,
                 'history': BD.history(db, stop['cause_key'], stop['cause_text'], now, days),
                 'also': also if also is not None else old.get('also', [])}
        ad = self.alarm_defs.get(stop['cause_key'] or '')
        if ad is not None and ad.addr:
            facts['alarm'] = {'addr': ad.addr if isinstance(ad.addr, str) else str(ad.addr), 'hint': (ad.hint or '')[:200]}
        e = BD.explain(stop, facts, now, advice=cfg.get('advice'), days=days)
        e['lead'] = old.get('lead')
        e['parts'] = old.get('parts', [])
        self.hist.execute('INSERT INTO breakdowns(stop_id, data) VALUES(?,?) '
                          'ON CONFLICT(stop_id) DO UPDATE SET data=excluded.data', (sid, json.dumps(e)))
        return e

    def _breakdown_live(self, now):
        with self.hist.lock:      # also called from web threads: one user of the shared connection at a time
            return self._breakdown_live_locked(now)

    def _breakdown_live_locked(self, now):
        cfg = self._bd_cfg()
        if not cfg.get('live', True) or now - self.bd_last < 1:
            return
        self.bd_last = now
        thr = float(cfg.get('live_after_min', 10)) * 60
        win = float(cfg.get('group_window_s', 60))
        db = self.hist.db
        opn = []
        for n, sid in self.open_stops.items():
            r = db.execute('SELECT start, kind FROM stops WHERE id=?', (sid,)).fetchone()
            if r and r[1] == 'fault':
                opn.append((r[0], sid, n))
        opn.sort()
        for start, sid, n in opn:
            if now - start < thr:
                continue
            data, ann, _ = self._bd_row(sid)
            if ann:
                continue
            parts = [(s2, n2) for st2, s2, n2 in opn if s2 != sid and abs(st2 - start) <= win and not self._bd_row(s2)[1]]
            names = [next((g.get('title') or g.get('area') for g in self.M['groups'] if g['n'] == n2), f'group {n2}')
                     for _, n2 in parts]
            for s2, _ in parts:
                self.hist.execute('INSERT INTO breakdowns(stop_id, announced) VALUES(?,?) '
                                  'ON CONFLICT(stop_id) DO UPDATE SET announced=excluded.announced', (s2, now))
                d2, _, _ = self._bd_row(s2)
                d2['lead'] = sid
                self.hist.execute('UPDATE breakdowns SET data=? WHERE stop_id=?', (json.dumps(d2), s2))
            e = self.explain_stop(sid, now, also=names)
            e['parts'] = [s2 for s2, _ in parts]
            self.hist.execute('UPDATE breakdowns SET data=?, announced=? WHERE stop_id=?', (json.dumps(e), now, sid))
            self.notifier.alert(f'{self.machine_name()} stopped – {e["cause"][:80]}', e['text'], severity='breakdown',
                                key=f'BD{sid}')

    def _stop_end(self, n, now):
        with self.hist.lock:      # also called from web threads: one user of the shared connection at a time
            return self._stop_end_locked(n, now)

    def _stop_end_locked(self, n, now):
        sid = self.open_stops.pop(n, None)
        if sid is None:
            return
        ms = float(self._bd_cfg().get('min_stop_s', 0) or 0)
        if ms > 0:
            r = self.hist.db.execute('SELECT start FROM stops WHERE id=?', (sid,)).fetchone()
            if r and now - r[0] < ms:          # micro-stop: counted per zone, not listed as a stop
                self.hist.execute('INSERT INTO micro_stops VALUES(?,?,?)', (r[0], n, round(now - r[0], 1)))
                self.hist.execute('DELETE FROM breakdowns WHERE stop_id=?', (sid,))
                self.hist.execute('DELETE FROM stops WHERE id=?', (sid,))
                return
        self.hist.execute('UPDATE stops SET end=? WHERE id=?', (now, sid))
        try:
            self.explain_stop(sid, now)
            data, ann, _ = self._bd_row(sid)
            if not ann:
                return
            lead = data.get('lead') or sid
            ld, _, lend = self._bd_row(lead)
            if lend:
                return
            ids = [lead] + list(ld.get('parts', []))
            db = self.hist.db
            if any(db.execute('SELECT end FROM stops WHERE id=?', (i,)).fetchone()[0] is None for i in ids):
                return          # the breakdown is over only when all its groups run again
            st0 = db.execute('SELECT start FROM stops WHERE id=?', (lead,)).fetchone()[0]
            self.hist.execute('UPDATE breakdowns SET ended_sent=? WHERE stop_id=?', (now, lead))
            self.notifier.alert(f'{self.machine_name()} running again after {round((now - st0) / 60)} min',
                                f'Cause: {ld.get("cause", "")}', severity='breakdown', key=f'BDEND{lead}')
        except Exception:
            log.exception('breakdown end')

    def _close_shift_states(self, ts):
        for n, st in self.group_state.items():
            since = self.group_state_since.get(n)
            if since and since < ts:
                self.hist.execute('INSERT INTO states VALUES(?,?,?,?)', (since, ts, n, st))
                self.group_state_since[n] = ts

    # ---------------------------------------------------------------- maintenance counters
    def _maintenance(self, snap, prev):
        if prev is None:
            return
        now = snap.ts
        dt = now - prev.ts
        if not (0 < dt < 10):
            return
        C = self.counters
        # every output bit: on-time and operations
        qa = snap.areas.get(('Q', None))
        pq = prev.areas.get(('Q', None))
        if qa and pq:
            buf, valid = qa
            pbuf = pq[0]
            for i in range(min(len(buf), len(pbuf), 128)):
                if not valid[i]:
                    continue
                b, pb = buf[i], pbuf[i]
                if b:
                    for bit in range(8):
                        if b >> bit & 1:
                            C[f'q:Q{i}.{bit}:on_s'] += dt
                if b != pb:
                    r = b & ~pb
                    for bit in range(8):
                        if r >> bit & 1:
                            C[f'q:Q{i}.{bit}:ops'] += 1
        ia = snap.areas.get(('I', None))
        pi = prev.areas.get(('I', None))
        if ia and pi:
            buf, valid = ia
            pbuf = pi[0]
            for i in range(min(len(buf), len(pbuf), 128)):
                if valid[i] and buf[i] != pbuf[i] and i not in self.analog_in:
                    r = buf[i] & ~pbuf[i]
                    for bit in range(8):
                        if r >> bit & 1:
                            C[f'in:I{i}.{bit}:ops'] += 1
                            self.counters[f'in:I{i}.{bit}:last'] = now
        # drives
        for d in self.M['drives']:
            lv = self.drive_live.get(d['tag'])
            if not lv:
                continue
            run = lv.get('running')
            key = f'drv:{d["tag"]}'
            if run:
                C[key + ':run_s'] += dt
                if lv.get('current') is not None:
                    C[key + ':max_i'] = max(C[key + ':max_i'], lv['current'])
                    C[key + ':sum_i'] += lv['current'] * dt
            prevrun = self.cyl_state.get('drv' + d['tag'])
            if run and not prevrun:
                C[key + ':starts'] += 1
            if lv.get('fault') and not self.cyl_state.get('drvf' + d['tag']):
                C[key + ':faults'] += 1
                self._drive_trip(d['tag'], now)
            self.cyl_state['drv' + d['tag']] = run
            self.cyl_state['drvf' + d['tag']] = lv.get('fault')
        # robots: running time, faults, cycles
        robot_cycle_bits = self.cfg.get('robots', {}).get('cycle_bits', {})
        for r in self.M['robots']:
            if not r.get('active', True):
                continue
            k = f'rob:{r["n"]}'
            if r.get('running') and snap.get(r['running']):
                C[k + ':run_s'] += dt
            f, pf = snap.get(r['fault']), prev.get(r['fault'])
            if f and not pf:
                C[k + ':faults'] += 1
            if f:
                C[k + ':fault_s'] += dt
            cb = robot_cycle_bits.get(str(r['n'])) or r.get('cycle_bit')
            if cb and snap.get(cb) and not prev.get(cb):
                C[k + ':cycles'] += 1
        for name, ad in self.cycle_counters().items():
            if snap.get(ad) and not prev.get(ad):
                C[f'cyc:{name}'] += 1
        self._short_runs(snap, prev)
        # cylinders: cycles + travel time
        for c in self.M['cylinders']:
            self._cylinder(c, snap, prev, now)

    def _sig(self, snap, s):
        if not s or not s.get('addr'):
            return None
        v = snap.get(s['addr'])
        if v is None:
            return None
        return 1 - v if s.get('neg') else v

    def _cylinder(self, c, snap, prev, now):
        i = c['index']
        st = self.cyl_state.setdefault(f'cyl{i}', {'move': None, 't0': None, 'peak': 0})
        cnt = (snap.get(c['cnt_word']) if c.get('cnt_word') else 0) or 0
        for d_ in ('UP', 'DN'):
            q = self._sig(snap, c.get('Q_' + d_))
            pq_ = self._sig(prev, c.get('Q_' + d_))
            fb = self._sig(snap, c.get('I_' + d_))
            if q is None or pq_ is None or fb is None:
                continue
            if q and not pq_:
                self.counters[f'cyl:{i}:{d_.lower()}'] += 1
                st['move'] = d_
                st['t0'] = (now + prev.ts) / 2
                st['peak'] = cnt
                st['fb0'] = fb
            if st['move'] == d_:
                st['peak'] = max(st['peak'], cnt)
                to = c.get('timeout_s')
                if not c.get('err_' + d_.lower()) and to and q and not fb and st['t0'] and now - st['t0'] > to:
                    self.cyl_timeouts[(i, d_)] = 1
                if fb and q:
                    self.cyl_timeouts[(i, d_)] = 0
                    poll_t = now - st['t0'] if not st.get('fb0') else None
                    cnt_t = st['peak'] * 0.1 + 0.05 if st['peak'] else None
                    travel = cnt_t if cnt_t is not None else poll_t
                    if travel is not None and 0 < travel < 120:
                        travel = round(travel, 2)
                        self.hist.execute('INSERT INTO cyl VALUES(?,?,?,?)', (now, i, d_, travel))
                        h = self.cyl_hist[(i, d_)]
                        h.append(travel)
                        bk = f'cyl:{i}:{d_.lower()}:baseline'
                        n_base = self.counters.get(f'cyl:{i}:{d_.lower()}:nbase', 0)
                        if n_base < 200:
                            old = self.counters.get(bk, travel)
                            self.counters[bk] = old + (travel - old) / (n_base + 1)
                            self.counters[f'cyl:{i}:{d_.lower()}:nbase'] = n_base + 1
                        self._cyl_health(c, d_, h)
                    st['move'] = None
                elif not q:
                    st['move'] = None
                    self.cyl_timeouts[(i, d_)] = 0

    def _cyl_health(self, c, d_, h):
        if len(h) < 10 or c.get('confirmed') is False:
            return
        i = c['index']
        recent = statistics.median(list(h)[-10:])
        base = self.counters.get(f'cyl:{i}:{d_.lower()}:baseline')
        to = c.get('timeout_s') or 0
        lim = self.cfg.get('maintenance', {})
        slow = (to and recent > to * lim.get('cyl_warn_ratio_timeout', 0.7)) or \
               (base and self.counters.get(f'cyl:{i}:{d_.lower()}:nbase', 0) >= 200 and
                recent > base * lim.get('cyl_warn_ratio_baseline', 1.5) and recent - base > 0.3)
        key = f'CYLSLOW{i}{d_}'
        if slow and key not in self.active:
            if key not in self.alarm_defs:
                self.alarm_defs[key] = AlarmDef(key, 'pm', f'Cylinder {i} ({c["name"]}) {d_} getting slow: {recent:.2f} s '
                                                f'(baseline {base or 0:.2f} s, PLC timeout {to} s) – check air pressure, '
                                                f'valve, cylinder seals, reed-switch position', 'warning',
                                                c.get('area') or f'Bench {c.get("bench")}', fn=lambda s: None, notify=True)
            self._alarm_start(self.alarm_defs[key], time.time())
        elif not slow and key in self.active:
            self._alarm_end(key, time.time())
        self.cyl_flags[(i, d_)] = {'recent': recent, 'baseline': base, 'slow': bool(slow)}

    # ================================================================ holds (cyclic modify)
    def _apply_holds(self, now):
        for ad, (v, until, user) in list(self.holds.items()):
            if now > until:
                self.holds.pop(ad, None)
                self.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (now, user, 'hold-expired', ad, str(v), ''))
                continue
            try:
                cur = self.snap.get(ad) if self.snap else None
                if cur is None or cur != v:
                    self.plc.write(ad, v)
            except Exception as e:
                log.warning('hold write %s failed: %s', ad, e)
