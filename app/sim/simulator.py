"""
Built-in PLC simulator (S7 server on localhost) for training and testing.

It serves the same memory map as the real CPU 315 and animates it:
 * a scenario layer drives what a real line does (groups in AUTO, pallets and wagons
   counted, drives running, cylinders moving with a slowly degrading one, robots cycling,
   random faults with PLC alarm bits, energy meter, scan time, PLC clock);
 * an emulation layer executes the parsed PLC logic (all '=', S, R and S5 timers of the
   exported program) so that the diagnosis tool shows coherent "why" trees;
 * the force block DB900 behaves like FC900/FC901 (watchdog included).
Nothing here is used when connected to the real PLC.
"""
import logging
import math
import random
import re
import struct
import threading
import time
from datetime import datetime

from core import addr as A

log = logging.getLogger('sim')

try:
    import snap7
    from snap7.type import SrvArea
except Exception:  # pragma: no cover
    snap7 = None


class Mem:
    """Snapshot-compatible view over the simulator buffers."""

    def __init__(self, areas):
        self.a = areas  # ('I',None) -> bytearray ...
        self.ts = time.time()

    def _buf(self, a):
        return self.a.get(('DB', a.db) if a.area == 'DB' else (a.area, None))

    def raw(self, area, db, start, size):
        b = self.a.get((area, db))
        if b is None or start + size > len(b):
            return None
        return bytes(b[start:start + size])

    def get(self, a):
        if isinstance(a, str):
            a = A.parse(a)
        if a is None or (a.area == 'DB' and a.db is None):
            return None
        b = self._buf(a)
        if b is None or a.byte + a.size > len(b):
            return None
        r = b[a.byte:a.byte + a.size]
        if a.kind == 'bit':
            return (r[0] >> a.bit) & 1
        if a.kind == 'byte':
            return r[0]
        if a.kind == 'word':
            return struct.unpack('>h', r)[0]
        if a.kind == 'dword':
            return struct.unpack('>i', r)[0]
        if a.kind == 'timer':
            return A.s5time_to_ms(struct.unpack('>H', r)[0])
        if a.kind == 'counter':
            return 0
        return None

    def get_real(self, a):
        if isinstance(a, str):
            a = A.parse(a)
        b = self._buf(a)
        if b is None:
            return None
        return struct.unpack('>f', b[a.byte:a.byte + 4])[0]

    def get_uword(self, a):
        if isinstance(a, str):
            a = A.parse(a)
        b = self._buf(a)
        return struct.unpack('>H', b[a.byte:a.byte + 2])[0]

    def set(self, ad, v):
        a = A.parse(ad) if isinstance(ad, str) else ad
        if a is None or (a.area == 'DB' and a.db is None):
            return
        b = self._buf(a)
        if b is None or a.byte + a.size > len(b):
            return
        if a.kind == 'bit':
            if v:
                b[a.byte] |= 1 << a.bit
            else:
                b[a.byte] &= ~(1 << a.bit) & 0xFF
        elif a.kind == 'byte':
            b[a.byte] = int(v) & 0xFF
        elif a.kind == 'word':
            b[a.byte:a.byte + 2] = struct.pack('>h', max(-32768, min(32767, int(v))))
        elif a.kind == 'dword':
            b[a.byte:a.byte + 4] = struct.pack('>i', int(v))

    def set_real(self, ad, v):
        a = A.parse(ad)
        b = self._buf(a)
        b[a.byte:a.byte + 4] = struct.pack('>f', float(v))

    def set_uword(self, ad, v):
        a = A.parse(ad)
        b = self._buf(a)
        b[a.byte:a.byte + 2] = struct.pack('>H', int(v) & 0xFFFF)


def to_s5(ms):
    if ms <= 0:
        return 0
    for base, unit in ((0, 10), (1, 100), (2, 1000), (3, 10000)):
        v = int(ms // unit)
        if v <= 999:
            return (base << 12) | ((v // 100) << 8) | (((v // 10) % 10) << 4) | (v % 10)
    return 0x3999


def bcd(x):
    return ((x // 10) << 4) | (x % 10)


class Simulator:
    def __init__(self, model, cfg):
        self.model = model
        self.M = model.machine
        self.cfg = cfg
        self.speed = float(cfg.get('speed', 1.0))
        self.kind = self.M.get('machine', {}).get('type', 'packing')
        sizes = {'I': 8192, 'Q': 8192, 'M': 2048, 'T': 4096, 'C': 512}   # drives on PROFINET up to I/Q 5100 (COSMEC)
        self.areas = {(k, None): bytearray(v) for k, v in sizes.items()}
        need = {900: 530}
        if self.kind == 'packing':
            need.update({1: 40, 2: 80, 3: 80, 7: 200, 8: 140, 20: 400, 30: 100, 31: 100, 32: 100, 33: 100, 77: 256, 99: 200})
        for k, d in self.model.base['dbs'].items():
            if k.isdigit():
                need[int(k)] = max(need.get(int(k), 0), int(d.get('size') or 0), 64)
        for ad in self.model.all_addresses():
            a = A.parse(ad)
            if a and a.area == 'DB' and a.db is not None:
                need[a.db] = max(need.get(a.db, 0), a.byte + a.size + 2)
        kiln_ads = list((self.M.get('kiln') or {}).get('read', [])) + list((self.M.get('dryer') or {}).get('read', [])) + [v[0] for v in (self.M.get('trend_points') or {}).values()]
        kiln_ads += [v for d in self.M.get('drives', []) if d.get('kind') == 'db_vt' for k, v in d.items()
                     if k.endswith(('_bit', '_word')) and isinstance(v, str)]
        for ad in kiln_ads:
            a = A.parse(ad)
            if a and a.area == 'DB' and a.db is not None:
                need[a.db] = max(need.get(a.db, 0), a.byte + a.size + 2)
        for db, n in need.items():
            self.areas[('DB', db)] = bytearray(min(n, 65000))
        self.mem = Mem(self.areas)
        self.owned = set()
        self.timers = {}   # T -> dict(start, running, preset)
        self.t_start = time.time()
        self.next_ev = {}
        self.fault_until = {}
        self.cyl_drift = {}
        self._init_static()

    # ------------------------------------------------------------------ init
    def _own(self, *ads):
        for a in ads:
            if a:
                self.owned.add(a)

    @property
    def groups(self):
        return [g for g in self.M['groups'] if g.get('area')]

    def _init_static(self):
        m = self.mem
        # DB900 force block present
        m.set('DB900.DBW12', 9001)
        m.set('DB900.DBW4', 30)
        for off in (14, 270):
            self.areas[('DB', 900)][off:off + 128] = b'\xff' * 128
        # FeedBack RS setpoints (x0.1 s)
        for c in self.M['cylinders']:
            if c.get('sp_word'):
                m.set(c['sp_word'], int((c.get('timeout_s') or 2) * 10))
        # inputs: every input read NEGATED in an alarm condition is a "must be 1" signal (supply OK, safety,
        # key switch, NC limit switch ...): start with it ON so that no alarm is active
        def neg_leaves(e, out, neg=False):
            if not isinstance(e, dict):
                return
            if e.get('t') == 'bit' and e['a'].startswith('I') and neg:
                out.add(e['a'])
            if e.get('t') == 'not':
                neg_leaves(e.get('e'), out, not neg)
                return
            for c in e.get('c', []):
                neg_leaves(c, out, neg)
        must1 = set()
        for al in self.M['alarms']:
            neg_leaves(al.get('shadow_expr') or al['expr'], must1)
        cyl_in = {c[k]['addr'] for c in self.M['cylinders'] for k in ('I_UP', 'I_DN') if c.get(k)}
        for ad in must1 - cyl_in:
            m.set(ad, 1)
        for ps in self.M['power_safety']:
            if ps['addr'].startswith('I'):
                m.set(ps['addr'], 1)
        for x in self.M.get('extra_alarms', []):
            if x.get('neg'):
                m.set(x['addr'], 1)
        for ad, s_ in self.model.symbols.items():
            c = (s_.get('comment') or '').lower()
            n = (s_.get('name') or '').lower()
            if ad.startswith('I') and ('interrupteur' in c or 'pb stop' in n or 'selecteur marche aut' in c or 'n.c' in c
                                       or 'key isolation' in c or 'switch auto/man' in c):
                m.set(ad, 1)
        if self.kind == 'packing':
            m.set('M0.1', 1)
            self._own('M0.1', 'M0.0')
            m.set('MW256', 101); m.set('MW400', 101); m.set('MW402', 105)
            self._own('MW256', 'MW400', 'MW402')
            for i in range(13):
                self._own(f'M{100 + i}.7', f'M{100 + i}.5')
            self._own('M17.0', 'M23.0', 'M23.1', 'M23.5', 'M23.7', 'M802.0', 'M812.0', 'M822.4', 'M832.4')
        elif self.kind in ('setting_tia', 'unloading_packing_tia'):
            m.set('M1.2', 1)
            self._own('M1.2', 'M1.3')
            for c in (self.M.get('production') or {}).get('counters', []):
                self._own(c.get('addr'))
            for pc in (self.M.get('production') or {}).get('plc_counters', []):
                self._own(pc.get('addr'))
            for k_ in ('layers', 'target', 'done'):
                if (self.M.get('pillars') or {}).get(k_):
                    self._own(self.M['pillars'][k_])
        elif self.kind == 'extrusion':
            m.set('M0.1', 1)
            self._own('M0.0', 'M0.1', 'M2.0', 'DB8.DBD22', 'DB8.DBD18', 'DB22.DBD196', 'DB22.DBD188', 'DB30.DBD0', 'I4.0', 'I4.7')
            m.set('M2.0', 1)
            m.set('I2.2', 0)          # vacuum-door bypass switch OFF
            m.set_real('DB8.DBD22', 72663.8); m.set_real('DB22.DBD188', 60.0)
            for i, h in ((96, 5100), (97, 5145), (98, 4300), (99, 4321)):
                m.set(f'DB{i}.DBD12', h)
        else:
            m.set('M1.2', 1)
            self._own('M1.1', 'M1.2')
            m.set('DB17.DBW16', 3)
            self._own('DB500.DBW108', 'DB990.DBW302', 'M6.1', 'M6.2', 'M897.5', 'M897.6', 'M551.2', 'M571.2', 'M551.1', 'M571.1', 'Q2.1', 'Q2.2', 'I1.5', 'I1.4')
            m.set('DB80.DBD4', 17194)
        # group status bits owned by the scenario
        for g in self.groups:
            for k in ('auto_run', 'manual_run', 'aux_auto', 'aux_man'):
                if g.get(k):
                    self._own(g[k])
            for b in g.get('problem_bits', []):
                self._own(b)
        for ag in self.M['alarm_groups']:
            self._own(ag.get('problem_bit'), ag.get('new_bit'))
        for al in self.M['alarms']:
            self._own(al['addr'])
        for r in self.M['robots']:
            for k in ('fault', 'running', 'paused', 'held', 'ready', 'cmd_enabled', 'in_main', 'dp_missing_bit',
                      'dp_error_bit', 'not_ready', 'cycle_bit'):
                if r.get(k):
                    self._own(r[k])
        for d in self.M['drives']:
            for k in ('run_bit', 'fault_bit', 'actual_word', 'ready_bit'):
                if d.get(k):
                    self._own(d[k])
        for s_ in self.M['network']['profibus']:
            self._own(s_['missing_bit'], s_.get('error_bit'))
        for c in self.M['cylinders']:
            for k in ('Q_UP', 'Q_DN', 'I_UP', 'I_DN'):
                if (c.get(k) or {}).get('addr'):
                    self._own(c[k]['addr'])
            self._own(c.get('err_up'), c.get('err_dn'))
        for x in self.M.get('extra_alarms', []):
            self._own(x['addr'])
        # one cylinder and one drive degrade slowly (for the maintenance demo)
        self.cyl_drift = {5: 0.0}
        if self.kind == 'setting_tia':        # B3: gripper head 4 gets slower (movement watch demo)
            self.cyl_drift = {c['index']: 0.0 for c in self.M['cylinders'] if 'PINZA 4' in c.get('name', '')}
        self.drift_per_h = float(self.cfg.get('cyl_drift_per_h', 0.25))
        self.base_travel = {c['index']: random.uniform(0.5, 1.4) for c in self.M['cylinders']}

    # ------------------------------------------------------------------ server
    def start(self, port):
        import ctypes
        srv = snap7.server.Server(log=False)
        self._cbufs = []

        def reg(area, idx, buf):
            # python-snap7 3.x serves the bytearray itself; 2.x (C library) needs a ctypes view that shares its memory
            try:
                srv.register_area(area, idx, buf)
            except TypeError:
                cb = (ctypes.c_char * len(buf)).from_buffer(buf)
                self._cbufs.append(cb)
                srv.register_area(area, idx, cb)
        reg(SrvArea.PE, 0, self.areas[('I', None)])
        reg(SrvArea.PA, 0, self.areas[('Q', None)])
        reg(SrvArea.MK, 0, self.areas[('M', None)])
        reg(SrvArea.TM, 0, self.areas[('T', None)])
        reg(SrvArea.CT, 0, self.areas[('C', None)])
        for (k, db), buf in self.areas.items():
            if k == 'DB':
                reg(SrvArea.DB, db, buf)
        srv.start(tcp_port=port)
        srv.set_cpu_status(8)
        self.srv = srv
        threading.Thread(target=self.loop, daemon=True, name='simulator').start()
        return port

    def loop(self):
        while True:
            t0 = time.time()
            try:
                self.tick(t0)
            except Exception:
                log.exception('sim tick')
            time.sleep(max(0.05, 0.2 - (time.time() - t0)))

    # ------------------------------------------------------------------ scenario
    def every(self, key, mean_s, now, jitter=0.3):
        nxt = self.next_ev.get(key)
        if nxt is None:
            self.next_ev[key] = now + random.uniform(0.2, 1.0) * mean_s / self.speed
            return False
        if now >= nxt:
            self.next_ev[key] = now + random.uniform(1 - jitter, 1 + jitter) * mean_s / self.speed
            return True
        return False

    def tick(self, now):
        m = self.mem
        el = now - self.t_start
        d = datetime.now()
        if self.kind == 'packing':   # clock DT in DB7.DBX144 (BCD)
            for i, v in enumerate((d.year % 100, d.month, d.day, d.hour, d.minute, d.second)):
                self.areas[('DB', 7)][144 + i] = bcd(v)
        st_ = self.M.get('scan_time', {})
        for k, v in (('last', int(18 + 4 * random.random())), ('min', 12), ('max', 41)):
            if st_.get(k):
                m.set(st_[k], v)
        # faults ---------------------------------------------------------
        if self.every('fault', 420, now, 0.6):
            gs = {0} | {i for g in self.groups for i in g.get('alarm_groups', [])}
            cand = [al for al in self.M['alarms'] if al['group'] in gs and not al['possibly_disabled']
                    and (self.kind != 'packing' or al['group'] in (1, 3, 5, 7, 9, 11, 0))]
            if cand:
                al = random.choice(cand)
                self.fault_until[al['addr']] = (now + random.uniform(40, 200) / self.speed, al['group'])
        for ad, (until, grp) in list(self.fault_until.items()):
            if now > until:
                m.set(ad, 0)
                self.fault_until.pop(ad)
            else:
                m.set(ad, 1)
        for ag in self.M['alarm_groups']:
            pre = ag.get('prefix', 'DB7.DBX')
            dw = m.get(f'DB7.DBD{ag.get("byte0", ag.get("dbd"))}' if pre == 'DB7.DBX' else f'MD{ag["byte0"]}')
            if ag.get('problem_bit'):
                m.set(ag['problem_bit'], 1 if dw else 0)
        # groups ---------------------------------------------------------
        manual_n = 6 if self.kind == 'packing' else 1
        for g in self.groups:
            pbits = g.get('problem_bits') or []
            prob = any(m.get(b) for b in pbits) or any(
                self.fault_until.get(al['addr']) for al in self.M['alarms'] if al['group'] in g.get('alarm_groups', []))
            manual = (g['n'] == manual_n and 1800 < (el * self.speed) % 7200 < 2100)
            if g.get('aux_auto') and g.get('aux_auto') != g.get('auto_run'):
                m.set(g['aux_auto'], 0 if (manual or prob) else 1)
            if g.get('aux_man'):
                m.set(g['aux_man'], 1 if manual else 0)
            if g.get('manual_run'):
                m.set(g['manual_run'], 1 if manual else 0)
            m.set(g['auto_run'], 0 if (prob or manual) else 1)
        if self.kind == 'packing':
            line_run = {1: m.get('M101.2') and m.get('M103.2') and m.get('M109.2'),
                        2: m.get('M105.2') and m.get('M107.2') and m.get('M110.2')}
            self._production_b1(m, now, line_run)
        elif self.kind == 'kiln':
            self._kiln(m, now)
            line_run = {1: 1, 2: 1, 3: 1}
        elif self.kind == 'dryer':
            self._dryer(m, now)
            line_run = {1: 1, 2: 1, 3: 1}
        elif self.kind == 'setting_tia':
            run = {g['n']: m.get(g['auto_run']) for g in self.groups}
            line_run = {1: all(run.values()), 2: all(run.values()), 3: all(run.values())}
            st = self.next_ev.setdefault('b3', {'hold': None, 'n': 0})
            done = (self.M.get('pillars') or {}).get('done')
            if st['hold'] is not None:
                if now >= st['hold']:               # end of cycle memory drops, next pillar pair starts
                    st['hold'] = None
                    if done:
                        m.set(done, 0)
                    self._pillar_reset(m)
            elif self._pillar_step(m, now, all(run.values()), 30) == 'full':
                if done:
                    m.set(done, 1)
                st['hold'] = now + 2.5
                st['n'] += 1
                for pc in (self.M.get('production') or {}).get('plc_counters', []):
                    if re.search(r'Attuale_(giorno|turno_1)', pc.get('label', '')):
                        v = (m.get(pc['addr']) or 0) + 2          # FB190: +2 pillars per push,
                        if v % 10 >= 3:                           # 3 pillars on the wagon -> next wagon (+10)
                            v = v - 3 + 10
                        m.set(pc['addr'], v)
        elif self.kind == 'unloading_packing_tia':
            # COSMEC: zone 1 unloads a kiln car in 3 cycles (FB190 DB197: +1, at 3 → -3 +10), the pack grippers add
            # 2 packs per cycle (DB190)
            run = {g['n']: m.get(g['auto_run']) for g in self.groups}
            line_run = {1: all(run.values()), 2: all(run.values()), 3: all(run.values())}
            for b_ in ('M100.0', 'M510.3', 'M560.3'):          # end-of-cycle memories, held a few seconds
                if m.get(b_) and now - self.next_ev.get('eoc_' + b_, 0) > 4:
                    m.set(b_, 0)
            if all(run.values()):
                for pc in (self.M.get('production') or {}).get('plc_counters', []):
                    lab = pc.get('label', '')
                    if not re.search(r'(today|current shift 1)', lab):
                        continue
                    if lab.startswith('Kiln cars') and self.every('cos_car_' + lab, 80, now):
                        v = (m.get(pc['addr']) or 0) + 1
                        if v % 10 >= 3:
                            v = v - 3 + 10
                        m.set(pc['addr'], v)
                        if lab.startswith('Kiln cars today'):
                            m.set('M100.0', 1)
                            self.next_ev['eoc_M100.0'] = now
                    elif lab.startswith('Packs') and self.every('cos_pack_' + lab, 60, now):
                        m.set(pc['addr'], (m.get(pc['addr']) or 0) + 2)
                        if lab.startswith('Packs today'):
                            b_ = 'M510.3' if (m.get(pc['addr']) // 2) % 2 else 'M560.3'
                            m.set(b_, 1)
                            self.next_ev['eoc_' + b_] = now
        elif self.kind == 'extrusion':
            r = m.get('M2.2')
            line_run = {1: r, 2: r, 3: r}
            for c_ in self.M['cylinders']:     # clutch pressure switches / contactor feedback follow their command
                if c_.get('Q_UP') and c_.get('I_UP') and c_['I_UP']['addr'] in ('I4.0', 'I4.7'):
                    m.set(c_['I_UP']['addr'], m.get(c_['Q_UP']['addr']))
            if r:
                m.set_real('DB8.DBD22', (m.get_real('DB8.DBD22') or 0) + 240 / 3600 * 0.2 * self.speed)
                m.set_real('DB22.DBD196', 32 + 4 * math.sin(el / 40) + random.uniform(-0.5, 0.5))
                m.set_real('DB30.DBD0', 16 + 1.5 * math.sin(el / 25) + random.uniform(-0.3, 0.3))
            else:
                m.set_real('DB22.DBD196', 0.0); m.set_real('DB30.DBD0', 0.0)
        else:
            run = {g['n']: m.get(g['auto_run']) for g in self.groups}
            line_run = {1: run.get(1) and run.get(3), 2: run.get(1) and run.get(2), 3: run.get(1)}
            self._production_b2(m, now, run)
        # robots ---------------------------------------------------------
        for r in self.M['robots']:
            if not r.get('active', True):
                continue
            run = line_run[1 if r['n'] in (1, 3) else 2]
            for k, v in (('ready', 1), ('cmd_enabled', 1), ('running', 1 if run else 0), ('in_main', 1), ('fault', 0),
                         ('held', 0), ('not_ready', 0)):
                if r.get(k) and not self.fault_until.get(r[k]):
                    m.set(r[k], v)
        if self.every('robfault', 1800, now):
            act = [r for r in self.M['robots'] if r.get('active', True)]
            if act:
                r = act[-1]
                self.fault_until[r['fault']] = (now + 60 / self.speed, 0)
        # drives ---------------------------------------------------------
        for i, d in enumerate(self.M['drives']):
            if d.get('maybe_disabled') or d.get('kind') == 'acdp':
                continue
            pi = d['pi']
            if self.kind == 'packing':
                grp_line = 1 if pi < 404 else 2
            else:
                grp_line = {'FC113': 3, 'FC114': 1, 'FC115': 2}.get(d.get('caller'), 3)
            run = line_run.get(grp_line) and ((int(el * self.speed / (7 + i % 5)) + i) % 3 != 0)
            fault = 0
            if d.get('kind') == 'siemens':
                b_ = d.get('sw_bits') or {}
                sw = (1 << b_.get('ready', 1)) | (1 << 0) | (1 << 9) | (1 << b_.get('currlim_n', 11)) | (1 << b_.get('overtemp_n', 13)) | (1 << 15)
                if run:
                    sw |= 1 << b_.get('running', 2)
                m.set_uword(f'IW{pi}', sw)
                m.set(f'IW{pi + 2}', int((12000 + 900 * math.sin(el / 30 + i)) if run else 0))
                m.set(f'IW{pi + 4}', int((300 + 40 * math.sin(el / 7 + i))) if run else 0)
                if d.get('fault_bit'):
                    m.set(d['fault_bit'], 0)
                continue
            if d.get('kind') == 'db_vt':          # kiln fans are set by _kiln()
                continue
            if d.get('kind') == 'hardwired':
                hw = d.get('hw') or {}
                if hw.get('fwd'):
                    m.set(hw['fwd'], 1 if run else 0)
                if hw.get('sp2'):
                    m.set(hw['sp2'], 1 if run and i % 2 else 0)
                if d.get('fault_bit'):
                    m.set(d['fault_bit'], 0)
                continue
            sw = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 9) | (1 << 8)
            if run:
                sw |= (1 << 11)
            if fault:
                sw |= 1 << 3
            if i == 7 and (el * self.speed) % 900 < 120:
                sw |= 1 << 7  # periodic warning on one drive
            m.set_uword(f'IW{pi}', sw)
            spd = int((8192 + 900 * math.sin(el / 30 + i)) if run else 0)
            m.set(f'IW{pi + 2}', spd)
            if d.get('actual_word'):
                m.set(d['actual_word'], spd)
            drag = 1 + (el * self.speed / 86400) * 0.3 if i == 3 else 1
            m.set(f'IW{pi + 4}', int((380 + 40 * math.sin(el / 7 + i)) * drag) if run else 0)
            m.set(f'IW{pi + 6}', 560)
            if d.get('run_bit'):
                m.set(d['run_bit'], 1 if run else 0)
            if d.get('fault_bit'):
                m.set(d['fault_bit'], (1 - fault) if d.get('fault_neg') else fault)
            if d.get('ready_bit'):
                m.set(d['ready_bit'], 1)
            for nm_, (ad_, typ_) in (d.get('analog') or {}).items():
                if typ_ == 'real':
                    m.set_real(ad_, (40 + 5 * math.sin(el / 20 + i)) if run else 0.0)
        # encoders --------------------------------------------------------
        for k, e in enumerate(self.M['encoders']):
            if e.get('value'):
                m.set(e['value'], int(1500 + 1400 * math.sin(el / (20 + k * 3) + k)))
        # energy -----------------------------------------------------------
        ef = (self.M.get('energy') or {}).get('fields')
        if ef:
            for k_, v in (('U12', 401), ('U23', 399), ('U31', 402)):
                m.set_real(ef[k_], v + random.uniform(-2, 2))
            load = 70000 if (line_run[1] or line_run[2]) else 15000
            for k_ in ('I1', 'I2', 'I3'):
                m.set_real(ef[k_], load / 690 + random.uniform(-4, 4))
            m.set_real(ef['P'], load + random.uniform(-3000, 3000))
        # cylinders ---------------------------------------------------------
        for c in self.M['cylinders']:
            if self.kind != 'packing' and (c.get('Q_UP') or {}).get('addr') == 'Q2.1':
                continue   # hydraulic pusher is driven by the production scenario
            if self.kind == 'packing':
                crun = line_run[c['bench']]
            else:
                a_ = (c.get('area') or '').lower()
                crun = line_run[1] if 'short' in a_ else line_run[2] if 'long' in a_ else line_run[3]
            self._cyl(c, now, crun)
        # DP diag: occasional slave error
        if self.every('dperr', 2400, now):
            sl = [x for x in self.M['network']['profibus'] if x.get('error_bit')]
            if sl:
                self.fault_until[sl[min(len(sl) - 1, 10)]['error_bit']] = (now + 30 / self.speed, 0)
        # logic emulation + timers + force block
        self._emulate(now)
        self._force_block(now)

    # ------------------------------------------------------------------ kiln (Four1)
    KILN_SP = {'TIRO_1': 180, 'TIRO_2': 200, 'PREC_1': 320, 'PREC_2': 450, 'PREC_3': 560, 'PREC_4': 680, 'FOCL1': 780,
               'FOCL2': 840, 'FOCV1': 890, 'FOCV2': 930, 'ICV1': 960, 'ICV2': 985, 'ICV3': 1000, 'ICV4': 1010,
               'ICV5': 1015, 'ICV6': 1020, 'ICV7': 1015, 'ICV8': 1000, 'ICV9': 980, 'ICV10': 950, 'ENFR': 620,
               'ENFR_aux_1': 560, 'ENFR_aux_2': 500, 'ENF_1': 420, 'ENF_2': 330, 'ENF_3': 240, 'ENF_4': 160, 'ENF_5': 90,
               'RCP_CND': 260, 'BOV_EXT': 210, 'FOSO_IMP': 40, 'FOSO_EXT': 60, 'BOV_IMP': 45, 'BOV': 120}

    def _kiln(self, m, now):
        K = self.M['kiln']
        st = self.next_ev.setdefault('kiln', {'pv': {}, 'gas': 0.0, 'last': now, 'left': None, 'push': None, 'pulse': {}})
        dt = max(0.0, min(5.0, now - st['last'])) * self.speed
        st['last'] = now
        for g in self.groups:
            m.set(g['auto_run'], 1)
        # probes: first-order lag towards setpoint + noise; ICV5 drifts high now and then; RCP_CND loses its reading
        hot = 1 if 1200 < ((now - self.t_start) * self.speed) % 3600 < 1800 else 0
        for p in K['probes'] + K['pressures']:
            is_t = p in K['probes']
            k = p['key'] if is_t else 'P.' + p['key']
            sp = self.KILN_SP.get(k, 50) if is_t else (-2.0 if 'TIRO' in k else 1.5)
            tgt = sp + (45 if hot and k == 'ICV5' else 0)
            pv = st['pv'].get(k, tgt)
            pv += (tgt - pv) * min(1.0, dt / 60) + random.gauss(0, 0.6 if is_t else 0.05)
            st['pv'][k] = pv
            band = 40 if is_t else 3
            m.set_real(p['pv'], pv)
            m.set_real(p['sp'], sp)
            m.set(p['lo'], int(sp - band))
            m.set(p['hi'], int(sp + band))
            m.set(p['a_hi'], 1 if pv > sp + band else 0)
            m.set(p['a_lo'], 1 if pv < sp - band else 0)
            if p.get('raw'):
                m.set(p['raw'], int(pv * 10))
        if self.every('kiln_probe_err', 600, now):
            st['err_until'] = now + 40 / self.speed
        rc = next((p for p in K['probes'] if p['key'] == 'RCP_CND'), None)
        if rc:
            m.set(rc['err'], 1 if now < st.get('err_until', 0) else 0)
        # burners
        for b in K['burners']:
            pv = st['pv'].get(b['probe'], 900)
            sp = self.KILN_SP.get(b['probe'], 900) + (45 if 0 else 0)
            d = pv - sp
            if b.get('stage'):
                stage = 5 if d > 30 else 4 if d > 5 else 3 if d > -5 else 2 if d > -15 else 1
                m.set(b['stage'], stage)
                m.set(b['enabled'], 1)
                m.set(b['ready'], 1)
                m.set(b['gas_valve'], 0 if stage == 5 else 1)
                period = {1: 0, 2: 6, 3: 10, 4: 16, 5: 0}[stage]
                ph = st['pulse'].get(b['key'], 0) + dt
                st['pulse'][b['key']] = ph
                m.set(b['pulse_valve'], 1 if stage == 1 or (period and (ph % period) < period * 0.4) else 0)
                m.set(b['alarms']['high temp.'], 1 if d > 40 else 0)
            else:
                m.set(b['on'], 1)
                m.set(b['ready'], 1)
        for dv in self.M['drives']:
            if dv.get('kind') != 'db_vt':
                continue
            m.set(dv['run_bit'], 1); m.set(dv['ready_bit'], 1); m.set(dv['auto_bit'], 1); m.set(dv['cfm_bit'], 1)
            if dv.get('hz_sp_word'):
                spz = 300 + (hash(dv['tag']) % 200)
                m.set(dv['hz_sp_word'], spz)
                m.set(dv['hz_word'], int(spz + random.gauss(0, 4)))
            if dv.get('current_word'):
                m.set(dv['current_word'], 20 + hash(dv['tag']) % 30)
        for dm in K['dampers']:
            if dm.get('pos'):
                if 'DBD' in dm['pos']:
                    m.set_real(dm['pos'], 40 + 8 * random.random())
                else:
                    m.set(dm['pos'], 40)
            if dm.get('auto'):
                m.set(dm['auto'], 1)
            if dm.get('sp'):
                m.set(dm['sp'], 44)
        # Danfoss status words (DB44): the recovery fan hits its current limit now and then
        el = (now - self.t_start) * self.speed
        for dv in self.M['drives']:
            if dv.get('status_word'):
                hot = dv['tag'] == 'VT_RCP' and 1500 < el % 3600 < 1700
                m.set_uword(dv['status_word'], (1 << 11) | ((1 << 14) if hot else 0))
        # pusher: 48 cars/day x 3 pushes -> one push every 600 s; now and then the handling side is late
        P = K['pusher']
        m.set(P['auto'], 1)
        m.set(P['wagons_day_x10'], 480)
        interval = 600
        m.set(P['interval_s'], interval)
        if st['left'] is None:
            st['left'] = interval * random.random()
        if st['push'] is None:
            st['left'] -= dt
            if st['left'] <= 0:
                st['push'] = {'t': 0.0, 'delay': 420 if random.random() < 0.2 else 0}
        else:
            st['push']['t'] += dt
            t, dl = st['push']['t'], st['push']['delay']
            m.set(P['order'], 1 if t < dl + 30 else 0)
            m.set(P['pushing'], 1 if dl <= t < dl + 25 else 0)
            m.set(P['push_done'], 1 if dl + 25 <= t < dl + 40 else 0)
            m.set(P['no_push_alarm'], 1 if dl and t > 300 and t < dl else 0)
            for i, d in enumerate(self.M['kiln'].get('doors', [])):     # entrance doors open for the push, exit after
                o0 = dl - 10 + (i // 2) * 20
                m.set(d['closed'], 0 if o0 <= t < o0 + 45 else 1)
            if t >= dl + 40:
                st['push'] = None
                st['left'] = interval
        if st['push'] is None:
            for d in self.M['kiln'].get('doors', []):
                m.set(d['closed'], 0 if (getattr(self, '_man_door', 0) and d['key'] == 'PH1') else 1)
        m.set(P['time_left_s'], int(max(0, st['left'])))
        m.set(P['since_push_s'], int(interval - max(0, st['left'])))
        # gas: about 330 m3/h
        st['gas'] += dt * 330 / 3600
        m.set(K['gas']['m3'], int(st['gas']) % 2_000_000_000)

    # ------------------------------------------------------------------ dryers B1/B2/B3
    DRYER_SP = {'T1': 45, 'T2': 55, 'T3': 65, 'T4': 75, 'T_SUP': 110, 'T_RCL': 90, 'H1': 75, 'H2': 60, 'H3': 45, 'H4': 30,
                'P1': -15, 'P2': -25, 'T_HOT': 180, 'P_HOT': 120}

    def _dryer(self, m, now):
        D = self.M['dryer']
        st = self.next_ev.setdefault('dryer', {'pv': {}, 'gas': 0.0, 'last': now, 'pos': {}})
        dt = max(0.0, min(5.0, now - st['last'])) * self.speed
        st['last'] = now
        el = (now - self.t_start) * self.speed
        running = 0 if 5400 < el % 7200 < 5400 + 900 else 1          # a 15-min stop every 2 h
        for g in self.groups:
            m.set(g['auto_run'], running)
        m.set(D['running'], running)
        for p in D['temps'] + D['hums'] + D['pressures'] + D['common']:
            k = p['key']
            if p.get('scaled') is False:
                for ad in (p['pv'], p['sp']):
                    m.set(ad, 0)
                continue
            sp = self.DRYER_SP.get(k, 50)
            tgt = sp if running else (25 if p['kind'] == 'temp' else 60 if p['kind'] == 'hum' else 0)
            if k == 'T3' and 3000 < el % 7200 < 3600:
                tgt += 18                                                 # zone 3 overheats now and then
            pv = st['pv'].get(k, tgt)
            pv += (tgt - pv) * min(1.0, dt / 120) + random.gauss(0, 0.4)
            st['pv'][k] = pv
            band = 10 if p['kind'] != 'pres' else 15
            m.set(p['pv'], round(pv))
            m.set_real(p['pv_real'], pv)
            m.set(p['sp'], sp)
            m.set(p['lo'], sp - band)
            m.set(p['hi'], sp + band)
            m.set(p['a_hi'], 1 if pv > sp + band else 0)
            m.set(p['a_lo'], 1 if running and pv < sp - band else 0)
            if p.get('raw'):
                m.set(p['raw'], int(max(0, min(27648, pv * 100))))
        if self.every('dryer_hum_err', 900, now):
            st['err_until'] = now + 60 / self.speed
        h4 = next((p for p in D['hums'] if p['key'] == 'H4'), None)
        if h4:
            m.set(h4['err'], 1 if now < st.get('err_until', 0) else 0)
        for i, v in enumerate(D['veins']):
            ctrl = st['pv'].get('T_SUP' if v['key'] != 'VA3' else 'T2', 60)
            csp = self.DRYER_SP['T_SUP' if v['key'] != 'VA3' else 'T2']
            fire = 1 if running and ctrl < csp + 3 else 0
            lock = 1 if v['key'] == 'VA2' and 1800 < el % 7200 < 2100 else 0
            fire = fire and not lock
            pos = st['pos'].get(v['key'], 30.0)
            tgt = max(5.0, min(95.0, 40 + (csp - ctrl) * 4)) if fire else 0.0
            pos += (tgt - pos) * min(1.0, dt / 20)
            st['pos'][v['key']] = pos
            for k_, val in (('ready', 1), ('allowed', running), ('on', fire), ('fire', fire), ('duct_mode', 0)):
                m.set(v.get(k_), val)
            m.set(v['alarms'].get('locked out'), lock)
            m.set_real(v['pos'], pos)
            m.set(v['sp'], round(tgt))
            m.set(v['ctrl_pv'], round(ctrl)); m.set(v['ctrl_sp'], csp)
            m.set(v['duct_pv'], round(ctrl + 5)); m.set(v['duct_sp'], csp + 10); m.set(v['duct_alarm'], csp + 40)
            if v.get('pos_raw'):
                m.set(v['pos_raw'], int(pos * 276.48))
        for dv in self.M['drives']:
            if dv.get('kind') != 'db_vt':
                continue
            for k_ in ('run_bit', 'cfm_bit', 'ready_bit', 'auto_bit'):
                m.set(dv.get(k_), running)
            if dv.get('hz_sp_word'):
                spz = (300 + (hash(dv['tag']) % 200)) if running else 0
                m.set(dv['hz_sp_word'], spz)
                m.set(dv['hz_word'], int(spz + random.gauss(0, 4)) if running else 0)
        firing = sum(1 for v in D['veins'] if m.get(v['fire']))
        st['gas'] += dt * 25 * firing / 3600                            # about 25 m3/h per firing vein
        m.set(D['gas']['m3'], int(st['gas']) % 2_000_000_000)

    def _production_b1(self, m, now, line_run):
        for bit in ('M23.0', 'M23.1', 'M23.5', 'M23.7', 'M802.0', 'M812.0', 'M822.4', 'M832.4'):
            m.set(bit, 0)
        if line_run[1] and self.every('pal1', 95, now):
            m.set('DB8.DBD6', (m.get('DB8.DBD6') or 0) + 1); m.set('M23.5', 1); m.set('M822.4', 1)
        if line_run[2] and self.every('pal2', 105, now):
            m.set('DB8.DBD10', (m.get('DB8.DBD10') or 0) + 1); m.set('M23.7', 1); m.set('M832.4', 1)
        m.set('M17.0', 0)
        if (line_run[1] or line_run[2]) and self.every('wagon', 1500, now):
            m.set('M17.0', 1)
        if line_run[1] and self.every('r1', 9, now):
            m.set('M802.0', 1)
        if line_run[2] and self.every('r2', 9, now):
            m.set('M812.0', 1)

    def _pillar_step(self, m, now, running, layer_s):
        """Gripper layer counter of the pillar tracker: one layer every ~layer_s; now and then a pillar is
        abandoned (counter reset before the recipe) or pushed short. Returns 'full' when it may be pushed."""
        P = self.M.get('pillars') or {}
        if not P.get('layers'):
            return 'full'
        T = m.get(P['target']) if P.get('target') else 10
        if not T:
            T = int(P.get('default_target') or 10)
            if P.get('target'):
                m.set(P['target'], T)
        ps = self.next_ev.setdefault('pil', {'L': 0, 't': now + layer_s / self.speed, 'plan': None})
        if ps['plan'] is None:
            r = random.random()
            ps['plan'] = ('abandon', random.randint(2, T - 1)) if r < 0.08 else ('short', T - 1) if r < 0.13 else ('ok', T)
        if not running or now < ps['t']:
            return 'full' if ps['L'] >= ps['plan'][1] and ps['plan'][0] != 'abandon' else None
        ps['L'] += 1
        ps['t'] = now + random.uniform(0.8, 1.25) * layer_s / self.speed
        m.set(P['layers'], ps['L'])
        if ps['plan'][0] == 'abandon' and ps['L'] >= ps['plan'][1]:
            ps.update(L=0, plan=None)
            m.set(P['layers'], 0)
            return None
        return 'full' if ps['L'] >= ps['plan'][1] else None

    def _pillar_reset(self, m):
        P = self.M.get('pillars') or {}
        ps = self.next_ev.setdefault('pil', {'L': 0, 't': 0, 'plan': None})
        ps.update(L=0, plan=None)
        if P.get('layers'):
            m.set(P['layers'], 0)

    def _production_b2(self, m, now, run):
        """Setting line: both robots fill a wagon (~6 min), hydraulic pusher pushes it, every 3rd wagon = kiln count."""
        for bit in ('M551.2', 'M571.2', 'M897.5', 'M897.6', 'M551.1', 'M571.1'):
            m.set(bit, 0)
        st = self.next_ev.setdefault('b2', {'phase': 'fill', 't': now + 30 / self.speed})
        benches = run.get(2) and run.get(3) and run.get(1)
        if st['phase'] == 'fill' and self._pillar_step(m, now, benches, 45) == 'full':
            m.set('M551.2', 1); m.set('M571.2', 1)          # robots: wagon full pulses
            m.set('M6.1', 1)                                # memory: robot pillar finished
            m.set('M6.2', 1)                                # push memory (1 push = 1 pillar)
            m.set('M897.6', 1)
            b0 = (m.get('DB80.DBB0') or 0) + 1
            if b0 >= 3:
                m.set('M897.5', 1)
                m.set('DB80.DBD4', (m.get('DB80.DBD4') or 0) + 1)
                m.set('DB80.DBW2', (m.get('DB80.DBW2') or 0) + 1)
                mat = m.get('DB17.DBW16') or 1
                m.set(f'DB80.DBW{12 + 2 * mat}', (m.get(f'DB80.DBW{12 + 2 * mat}') or 0) + 1)
                b0 = 0
            m.set('DB80.DBB0', b0)
            st.update(phase='push', t=now + 3 / self.speed)
            m.set('Q2.1', 1); m.set('I1.4', 0)
        elif st['phase'] == 'push' and now >= st['t']:
            m.set('I1.5', 1); m.set('Q2.1', 0); m.set('M6.1', 0); m.set('M6.2', 0)
            self._pillar_reset(m)
            m.set('Q2.2', 1)
            st.update(phase='back', t=now + 3 / self.speed)
        elif st['phase'] == 'back' and now >= st['t']:
            m.set('I1.5', 0); m.set('Q2.2', 0); m.set('I1.4', 1)
            m.set('M551.1', 1); m.set('M571.1', 1)          # wagon free
            st.update(phase='fill', t=now)

    def _cyl(self, c, now, run):
        m = self.mem
        i = c['index']
        st = self.next_ev.setdefault(f'cyl{i}', {'state': 'DN', 't': now + random.uniform(1, 20), 'move_end': None})
        qup, iup = c.get('Q_UP') or {}, c.get('I_UP') or {}
        qdn, idn = c.get('Q_DN') or {}, c.get('I_DN') or {}

        def setsig(sig, v):
            if sig.get('addr'):
                m.set(sig['addr'], (1 - v) if sig.get('neg') else v)
        travel = self.base_travel[i]
        if i in self.cyl_drift:
            travel += (now - self.t_start) * self.speed / 3600 * self.drift_per_h   # slower by drift_per_h s per hour
        if not run and st['move_end'] is None:
            return
        if st['move_end'] is None and now >= st['t']:
            st['state'] = 'UP' if st['state'] == 'DN' else 'DN'
            st['move_end'] = now + travel / max(self.speed, 1)
            st['ticks'] = 0
            same_fb = iup.get('addr') == idn.get('addr')
            if st['state'] == 'UP':
                setsig(qdn, 0); setsig(qup, 1)
                setsig(iup, 0)
                if not same_fb:
                    setsig(idn, 0)
            else:
                setsig(qup, 0); setsig(qdn, 1)
                setsig(idn, 0)
                if not same_fb:
                    setsig(iup, 0)
        if st['move_end'] is not None:
            st['ticks'] = st.get('ticks', 0) + 2
            if c.get('cnt_word'):
                m.set(c['cnt_word'], st['ticks'])
            if now >= st['move_end']:
                if st['state'] == 'UP':
                    setsig(iup, 1)
                    if iup.get('addr') != idn.get('addr'):
                        setsig(idn, 0)
                else:
                    setsig(idn, 1)
                    if iup.get('addr') != idn.get('addr'):
                        setsig(iup, 0)
                st['move_end'] = None
                if c.get('cnt_word'):
                    m.set(c['cnt_word'], 0)
                st['t'] = now + random.uniform(8, 25) / self.speed
                to = (c.get('timeout_s') or 2)
                if c.get('err_up'):
                    m.set(c['err_up'], 1 if travel > to and st['state'] == 'UP' else 0)

    # ------------------------------------------------------------------ logic emulation
    def _emulate(self, now):
        m = self.mem
        m.ts = now
        lm = self.model
        for w in lm.base['assigns']:
            t = w['target']
            if t in self.owned or t.startswith('I'):
                continue
            if w.get('dead') or (w['block'].startswith('OB') and w['block'] != 'OB1'):
                continue
            k = w['kind']
            if w.get('guard') is not None and lm.eval(w['guard'], m) == 0:
                continue
            if k in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                inp = lm.eval(w['expr'], m)
                self._timer(t, k, inp, A.s5t_text_to_ms(w.get('preset')) or 1000, now)
                continue
            if k == 'R_T':
                if lm.eval(w['expr'], m) == 1:
                    self.timers.pop(t, None)
                    m.set(t, 0)
                continue
            if k == '=':
                v = lm.eval(w['expr'], m)
                if v is not None:
                    m.set(t, v)
            elif k == 'S':
                if lm.eval(w['expr'], m) == 1:
                    m.set(t, 1)
            elif k == 'R':
                if lm.eval(w['expr'], m) == 1:
                    m.set(t, 0)
            elif k == 'CALL_OUT':
                for s in w.get('sub', []):
                    v = lm.eval(s['expr'], m)
                    if s['kind'] == '=' and v is not None:
                        m.set(t, v)
                    elif s['kind'] == 'S' and v == 1:
                        m.set(t, 1)
                    elif s['kind'] == 'R' and v == 1:
                        m.set(t, 0)

    def _timer(self, t, kind, inp, preset, now):
        a = A.parse(t)
        if a is None:
            return
        st = self.timers.setdefault(t, {'in': 0, 'start': None})
        buf = self.areas[('T', None)]
        rem = 0
        if kind in ('SE', 'SS', 'SD'):
            if inp == 1:
                if not st['in']:
                    st['start'] = now
                rem = max(0, preset - (now - st['start']) * 1000)
            else:
                st['start'] = None
                rem = 0
                # S7: on-delay timer value is 0 when stopped; bit derived from input+remaining in the monitor
        elif kind in ('SA', 'SF'):
            if inp == 1:
                st['start'] = None
                rem = preset
            else:
                if st['in']:
                    st['start'] = now
                rem = max(0, preset - (now - st['start']) * 1000) if st['start'] else 0
        else:
            if inp == 1 and not st['in']:
                st['start'] = now
            rem = max(0, preset - (now - st['start']) * 1000) if st['start'] else 0
        st['in'] = 1 if inp == 1 else 0
        buf[a.byte:a.byte + 2] = struct.pack('>H', to_s5(rem) if (rem > 0 or kind not in ('SE', 'SS', 'SD')) else 0)
        if kind in ('SE', 'SS', 'SD') and inp == 1 and rem == 0:
            buf[a.byte:a.byte + 2] = b'\x00\x00'

    def _force_block(self, now):
        m = self.mem
        en = m.get('DB900.DBX0.0')
        hb = m.get('DB900.DBW2')
        st = self.next_ev.setdefault('force', {'hb': None, 't': now})
        if hb != st['hb']:
            st['hb'] = hb
            st['t'] = now
        active = bool(en) and (now - st['t']) < (m.get('DB900.DBW4') or 30)
        m.set('DB900.DBX6.0', 1 if active else 0)
        if not active:
            return
        db = self.areas[('DB', 900)]
        for area, oa, oo in (('I', 14, 142), ('Q', 270, 398)):
            buf = self.areas[(area, None)]
            for n in range(128):
                buf[n] = (buf[n] & db[oa + n]) | db[oo + n]


def start_simulator(model, cfg):
    port = int(cfg.get('port', 10102))
    sim = Simulator(model, cfg)
    sim.start(port)
    time.sleep(0.5)
    log.info('PLC simulator listening on 127.0.0.1:%s', port)
    return port
