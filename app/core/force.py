"""
I/O forcing through the optional PLC block FC900/FC901 + DB900 (see plc_addon/BRICKMON_FORCE.AWL).

Why: over S7 communication you cannot force I/Q on an S7-300 – inputs are refreshed
from the field at every scan start and outputs are written by the program.
FC900 (first network of OB1) applies   IB[n] = (IB[n] AND I_AND[n]) OR I_OR[n]
FC901 (last network of OB1)  applies   QB[n] = (QB[n] AND Q_AND[n]) OR Q_OR[n]
only while ENABLE=1 and the PC heartbeat keeps changing. If this program stops,
the PLC drops every force by itself after TIMEOUT seconds (default 30 s).

DB900 layout (bytes):
  0.0 ENABLE   2 HEARTBEAT(INT)  4 TIMEOUT_S(INT)  6.0 ACTIVE (PLC)  6.1 edge mem
  8 LAST_HB    10 TICKS          12 SIGNATURE (INT = 9001)
  14..141  I_AND[0..127]   142..269 I_OR[0..127]
  270..397 Q_AND[0..127]   398..525 Q_OR[0..127]
"""
import threading
import time

from . import addr as A

DB = 900
OFF_IAND, OFF_IOR, OFF_QAND, OFF_QOR = 14, 142, 270, 398
NBYTES = 128
SIGNATURE = 9001


class ForceManager:
    def __init__(self, plc, hist, cfg):
        self.plc = plc
        self.hist = hist
        self.cfg = cfg or {}
        self.forces = {}      # 'I12.3' -> (value, until, user)
        self.lock = threading.RLock()
        self.hb = 0
        self.installed = None
        self.last_check = 0
        self.cpu_forces = []
        t = threading.Thread(target=self._loop, daemon=True, name='force-heartbeat')
        t.start()

    def detect(self, snap=None):
        try:
            if snap is not None and snap.get(f'DB{DB}.DBW12') is not None:
                self.installed = snap.get(f'DB{DB}.DBW12') == SIGNATURE
            else:
                s = self.plc.read_addresses([f'DB{DB}.DBW12'])
                self.installed = s.get(f'DB{DB}.DBW12') == SIGNATURE
        except Exception:
            self.installed = False
        return self.installed

    def any_force_active(self, snap):
        act = snap.get(f'DB{DB}.DBX6.0') if snap is not None else None
        if time.time() - self.last_check > 60:
            self.last_check = time.time()
            ft = self.plc.force_table()
            self.cpu_forces = ft if isinstance(ft, list) else []
        return bool(act) or bool(self.cpu_forces)

    def set(self, ad, value, minutes, user):
        a = A.parse(ad)
        if not a or a.area not in ('I', 'Q') or not a.is_bit or a.byte >= NBYTES:
            raise ValueError('force is only for input/output bits I0.0..I127.7 / Q0.0..Q127.7')
        if not self.installed and not self.detect():
            raise RuntimeError('force block DB900/FC900/FC901 is not installed in the PLC (see plc_addon)')
        maxm = float(self.cfg.get('max_minutes', 30))
        until = time.time() + 60 * min(float(minutes), maxm)
        with self.lock:
            self.forces[a.text] = (int(value), until, user)
            self._push()
        self.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user, 'force', a.text, str(value),
                                                                     f'{minutes} min'))

    def release(self, ad, user):
        with self.lock:
            if ad == '*':
                self.forces.clear()
            else:
                self.forces.pop(ad, None)
            self._push()
        self.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user, 'force-release', ad, '', ''))

    def _masks(self):
        iand = bytearray([0xFF] * NBYTES); ior = bytearray(NBYTES)
        qand = bytearray([0xFF] * NBYTES); qor = bytearray(NBYTES)
        for ad, (v, _, _) in self.forces.items():
            a = A.parse(ad)
            m = 1 << a.bit
            if a.area == 'I':
                iand[a.byte] &= ~m & 0xFF
                if v:
                    ior[a.byte] |= m
            else:
                qand[a.byte] &= ~m & 0xFF
                if v:
                    qor[a.byte] |= m
        return iand, ior, qand, qor

    def _push(self):
        iand, ior, qand, qor = self._masks()
        self.plc.write_raw('DB', DB, OFF_IAND, iand)
        self.plc.write_raw('DB', DB, OFF_IOR, ior)
        self.plc.write_raw('DB', DB, OFF_QAND, qand)
        self.plc.write_raw('DB', DB, OFF_QOR, qor)
        self.plc.write(f'DB{DB}.DBW4', int(self.cfg.get('plc_timeout_s', 30)))
        self.plc.write(f'DB{DB}.DBX0.0', 1 if self.forces else 0)

    def _loop(self):
        while True:
            time.sleep(1)
            with self.lock:
                if not self.forces:
                    continue
                now = time.time()
                expired = [k for k, (_, until, _) in self.forces.items() if now > until]
                try:
                    for k in expired:
                        u = self.forces.pop(k)[2]
                        self.hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (now, u, 'force-expired', k, '', ''))
                    if expired:
                        self._push()
                    self.hb = (self.hb + 1) % 30000
                    self.plc.write(f'DB{DB}.DBW2', self.hb)
                except Exception:
                    pass

    def listing(self):
        now = time.time()
        return [{'addr': k, 'value': v, 'remaining_s': int(u - now), 'user': us} for k, (v, u, us) in self.forces.items()]
