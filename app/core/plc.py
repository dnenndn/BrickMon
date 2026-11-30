"""PLC communication (S7 protocol via python-snap7) – reading snapshots and safe writes."""
import logging
import struct
import threading
import time

from . import addr as A

log = logging.getLogger('plc')

try:
    import snap7
    import snap7.client  # noqa: F401
    try:
        from snap7.type import Area, WordLen          # python-snap7 2.x / 3.x
    except ImportError:
        from snap7.types import Areas as Area, WordLen  # python-snap7 1.x
except Exception:  # pragma: no cover
    snap7 = None

AREA = {}
if snap7:
    AREA = {'I': Area.PE, 'Q': Area.PA, 'M': Area.MK, 'DB': Area.DB, 'T': Area.TM, 'C': Area.CT}


def merge_ranges(ranges, gap=48, max_chunk=200):
    """ranges: list of (start, end_exclusive). Merge close ranges and split into chunks."""
    rs = sorted((int(s), int(e)) for s, e in ranges if e > s)
    merged = []
    for s, e in rs:
        if merged and s <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    out = []
    for s, e in merged:
        while s < e:
            n = min(max_chunk, e - s)
            out.append((s, n))
            s += n
    return out


class ReadPlan:
    """What to read each cycle. items: list of (area, db, start, size, group) group: 'fast'|'slow'."""

    def __init__(self):
        self.items = []

    def add(self, area, db, ranges, group='fast', max_chunk=200):
        for s, n in merge_ranges(ranges, max_chunk=max_chunk):
            self.items.append((area, db, s, n, group))

    def summary(self):
        tot = {}
        for area, db, s, n, g in self.items:
            k = f'{area}{db or ""}'
            tot[k] = tot.get(k, 0) + n
        return tot


class PlcLink:
    def __init__(self, cfg):
        self.ip = cfg['ip']
        self.rack = int(cfg.get('rack', 0))
        self.slot = int(cfg.get('slot', 2))
        self.port = int(cfg.get('port', 102))
        # Ethernet->MPI/PROFIBUS gateways (CPU without Ethernet): optional explicit TSAPs, e.g. "0x0100" / "0x0302"
        tsap = lambda v: int(str(v), 16) if str(v).lower().startswith('0x') else int(v)
        self.local_tsap = tsap(cfg['local_tsap']) if cfg.get('local_tsap') not in (None, '') else None
        self.remote_tsap = tsap(cfg['remote_tsap']) if cfg.get('remote_tsap') not in (None, '') else None
        self.client = None
        self.lock = threading.RLock()
        self.connected = False
        self.last_error = ''
        self.stats = {'reads': 0, 'errors': 0, 'last_cycle_ms': 0, 'reconnects': 0}
        self.pdu = 240

    def connect(self):
        with self.lock:
            try:
                if self.client is None:
                    self.client = snap7.client.Client()
                if self.client.get_connected():
                    return True
                if not self.ip:
                    self.connected = False
                    self.last_error = 'no PLC IP address configured for this machine (config.toml [machines.plc] ip)'
                    return False
                if self.remote_tsap is not None:
                    self.client.set_connection_params(self.ip, self.local_tsap if self.local_tsap is not None else 0x0100,
                                                      self.remote_tsap)
                    if hasattr(self.client, '_connect'):          # python-snap7 3.x
                        self.client._connect(self.ip, self.rack, self.slot, self.port)
                    else:                                         # python-snap7 2.x (C library)
                        self.client._lib.Cli_Connect(self.client._s7_client)
                else:
                    self.client.connect(self.ip, self.rack, self.slot, self.port)
                self.connected = self.client.get_connected()
                try:
                    self.pdu = int(self.client.get_pdu_length())
                except Exception:
                    self.pdu = 240
                self.stats['reconnects'] += 1
                log.info('connected to PLC %s (PDU %s)', self.ip, self.pdu)
                return self.connected
            except Exception as e:
                self.connected = False
                self.last_error = f'connect: {e}'
                return False

    def disconnect(self):
        with self.lock:
            try:
                if self.client:
                    self.client.disconnect()
            except Exception:
                pass
            self.connected = False

    def max_chunk(self):
        return max(64, self.pdu - 30)

    def read_snapshot(self, plan, groups=('fast', 'slow')):
        snap = A.Snapshot(time.time())
        t0 = time.perf_counter()
        with self.lock:
            if not self.connected and not self.connect():
                return None
            bad = getattr(plan, 'bad', None)
            if bad is None:
                bad = plan.bad = {}
            now = time.time()
            for area, db, start, size, g in plan.items:
                if g not in groups:
                    continue
                key = (area, db, start)
                if key in bad and now - bad[key] < 300:
                    continue
                try:
                    if area == 'T':
                        data = self.client.read_area(AREA['T'], 0, start // 2, size // 2)
                        snap.put('T', None, start, bytes(data))
                    elif area == 'C':
                        data = self.client.read_area(AREA['C'], 0, start // 2, size // 2)
                        snap.put('C', None, start, bytes(data))
                    elif area == 'DB':
                        data = self.client.read_area(AREA['DB'], db, start, size)
                        snap.put('DB', db, start, bytes(data))
                    else:
                        data = self.client.read_area(AREA[area], 0, start, size)
                        snap.put(area, None, start, bytes(data))
                    self.stats['reads'] += 1
                    bad.pop(key, None)
                except Exception as e:
                    self.stats['errors'] += 1
                    msg = str(e)
                    item_err = any(x in msg.lower() for x in ('invalid address', 'address out of range', 'item not available',
                                                               'object does not exist', 'invalid data size', 'not available'))
                    connected = False
                    try:
                        connected = self.client.get_connected()
                    except Exception:
                        pass
                    if item_err and connected:
                        # the area does not exist / is shorter in this CPU: skip it for 5 min, keep the rest
                        if key not in bad:
                            log.warning('read %s%s %s..%s refused by the CPU (%s) - skipped for 5 min',
                                        area, db if db is not None else '', start, start + size, msg)
                        bad[key] = now
                        self.last_error = f'area {area}{db if db is not None else ""} {start}..{start + size}: {msg}'
                        continue
                    self.last_error = f'read: {e}'
                    log.warning('read error: %s', e)
                    self.disconnect()
                    return None
        self.stats['last_cycle_ms'] = round((time.perf_counter() - t0) * 1000, 1)
        return snap

    def read_addresses(self, addrs):
        """One-off read of arbitrary addresses (diagnosis of things outside the plan)."""
        snap = A.Snapshot(time.time())
        with self.lock:
            if not self.connected and not self.connect():
                return snap
            for t in addrs:
                a = A.parse(t)
                if not a or (a.area == 'DB' and a.db is None):
                    continue
                try:
                    if a.area == 'T':
                        d = self.client.read_area(AREA['T'], 0, a.num, 1)
                        snap.put('T', None, a.byte, bytes(d))
                    elif a.area == 'C':
                        d = self.client.read_area(AREA['C'], 0, a.num, 1)
                        snap.put('C', None, a.byte, bytes(d))
                    else:
                        d = self.client.read_area(AREA[a.area], a.db or 0, a.byte, a.size)
                        snap.put(a.area, a.db, a.byte, bytes(d))
                except Exception as e:
                    log.debug('read %s failed: %s', t, e)
        return snap

    # ------------------------------------------------------------ writes
    def write(self, text, value):
        """Write a value. Bits use S7 bit access (atomic, no read-modify-write of neighbours)."""
        a = A.parse(text)
        if not a:
            raise ValueError('bad address')
        if a.area in ('T', 'C'):
            raise ValueError('timers/counters cannot be written from here')
        with self.lock:
            if not self.connected and not self.connect():
                raise ConnectionError(self.last_error or 'not connected')
            area = AREA[a.area]
            dbn = a.db or 0
            if a.kind == 'bit':
                data = bytearray([1 if int(value) else 0])
                try:
                    self.client.write_area(area, dbn, a.byte * 8 + a.bit, data, WordLen.Bit)
                except TypeError:
                    # older python-snap7 without word_len: read-modify-write of the byte
                    cur = bytearray(self.client.read_area(area, dbn, a.byte, 1))
                    cur[0] = (cur[0] | (1 << a.bit)) if int(value) else (cur[0] & ~(1 << a.bit) & 0xFF)
                    self.client.write_area(area, dbn, a.byte, cur)
            elif a.kind == 'byte':
                self.client.write_area(area, dbn, a.byte, bytearray([int(value) & 0xFF]))
            elif a.kind == 'word':
                self.client.write_area(area, dbn, a.byte, bytearray(struct.pack('>h', int(value))))
            elif a.kind == 'dword':
                if isinstance(value, float) and not float(value).is_integer():
                    self.client.write_area(area, dbn, a.byte, bytearray(struct.pack('>f', value)))
                else:
                    self.client.write_area(area, dbn, a.byte, bytearray(struct.pack('>i', int(value))))

    def write_raw(self, area, db, start, data):
        with self.lock:
            if not self.connected and not self.connect():
                raise ConnectionError(self.last_error or 'not connected')
            self.client.write_area(AREA[area], db or 0, start, bytearray(data))

    # ------------------------------------------------------------ CPU info
    def cpu_state(self):
        with self.lock:
            try:
                if not self.connected:
                    return 'disconnected'
                s = self.client.get_cpu_state()
                return {'S7CpuStatusRun': 'RUN', 'S7CpuStatusStop': 'STOP'}.get(s, s)
            except Exception as e:
                self.last_error = f'cpu_state: {e}'
                return 'unknown'

    def force_table(self):
        with self.lock:
            try:
                return [vars(x) if hasattr(x, '__dict__') else str(x) for x in self.client.read_force_table()]
            except Exception as e:
                return {'error': str(e)}

    def diag_buffer(self):
        with self.lock:
            try:
                return self.client.read_diagnostic_buffer()
            except Exception as e:
                return {'error': str(e)}
