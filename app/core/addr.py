"""Address parsing and value access on PLC snapshots (S7-300, big-endian)."""
import re
import struct

ADDR_RE = re.compile(r'^(?:DB(\d+|\?)\.DB([XBWD])(\d+)(?:\.(\d))?|(P?I|P?Q|M|E|A|PE|PA)([BWD]?)(\d+)(?:\.(\d))?|(T|C|Z)(\d+))$')


class Addr:
    __slots__ = ('text', 'area', 'db', 'kind', 'byte', 'bit', 'size', 'num')

    def __init__(self, text):
        t = text.replace(' ', '').upper()
        t = t.replace('PEW', 'IW').replace('PED', 'ID').replace('PEB', 'IB').replace('PAW', 'QW')
        t = re.sub(r'^PIW', 'IW', t); t = re.sub(r'^PIB', 'IB', t); t = re.sub(r'^PID', 'ID', t)
        t = re.sub(r'^PQW', 'QW', t)
        t = re.sub(r'^EW', 'IW', t); t = re.sub(r'^EB', 'IB', t); t = re.sub(r'^ED', 'ID', t)
        t = re.sub(r'^AW', 'QW', t); t = re.sub(r'^AB', 'QB', t); t = re.sub(r'^AD', 'QD', t)
        t = re.sub(r'^E(\d)', r'I\1', t); t = re.sub(r'^A(\d)', r'Q\1', t); t = re.sub(r'^Z(\d)', r'C\1', t)
        m = ADDR_RE.match(t)
        if not m:
            raise ValueError(f'bad address {text!r}')
        self.text = t
        self.num = None
        if m.group(1) is not None:
            self.area = 'DB'
            self.db = None if m.group(1) == '?' else int(m.group(1))
            k = m.group(2)
            self.byte = int(m.group(3))
            self.bit = int(m.group(4)) if m.group(4) is not None else None
            self.kind = {'X': 'bit', 'B': 'byte', 'W': 'word', 'D': 'dword'}[k]
        elif m.group(9):
            self.area = {'T': 'T', 'C': 'C', 'Z': 'C'}[m.group(9)]
            self.db = None
            self.num = int(m.group(10))
            self.byte = self.num * 2
            self.bit = None
            self.kind = 'timer' if self.area == 'T' else 'counter'
        else:
            ar = m.group(5).replace('P', '')
            self.area = {'I': 'I', 'E': 'I', 'Q': 'Q', 'A': 'Q', 'M': 'M'}[ar]
            self.db = None
            k = m.group(6)
            self.byte = int(m.group(7))
            self.bit = int(m.group(8)) if m.group(8) is not None else None
            self.kind = 'bit' if (self.bit is not None and not k) else {'B': 'byte', 'W': 'word', 'D': 'dword', '': 'bit'}[k]
        self.size = {'bit': 1, 'byte': 1, 'word': 2, 'dword': 4, 'timer': 2, 'counter': 2}[self.kind]

    @property
    def is_bit(self):
        return self.kind == 'bit'

    def __repr__(self):
        return self.text


_cache = {}


def parse(text):
    a = _cache.get(text)
    if a is None:
        try:
            a = Addr(text)
        except ValueError:
            a = False
        _cache[text] = a
    return a or None


def s5time_to_ms(w):
    """Decode S5TIME / timer word: bits 12-13 base, bits 0-11 BCD."""
    base = (w >> 12) & 3
    v = ((w >> 8) & 0xF) * 100 + ((w >> 4) & 0xF) * 10 + (w & 0xF)
    return v * (10, 100, 1000, 10000)[base]


def s5t_text_to_ms(txt):
    """'S5T#2H', 'S5T#10S', 'S5T#1M30S', 'S5T#500MS' -> ms"""
    if not txt or not str(txt).upper().startswith('S5T#'):
        return None
    t = str(txt).upper()[4:]
    total = 0
    for val, unit in re.findall(r'(\d+)(MS|H|M|S|D)', t):
        total += int(val) * {'MS': 1, 'S': 1000, 'M': 60000, 'H': 3600000, 'D': 86400000}[unit]
    return total


class Snapshot:
    """Holds raw PLC memory read in one poll cycle."""

    def __init__(self, ts):
        self.ts = ts
        self.areas = {}  # key ('I',None) / ('DB',7) -> (bytearray, validmask bytearray)

    def put(self, area, db, start, data):
        key = (area, db)
        buf, valid = self.areas.get(key, (bytearray(), bytearray()))
        end = start + len(data)
        if len(buf) < end:
            buf.extend(bytes(end - len(buf)))
            valid.extend(bytes(end - len(valid)))
        buf[start:end] = data
        valid[start:end] = b'\x01' * len(data)
        self.areas[key] = (buf, valid)

    def raw(self, area, db, start, size):
        e = self.areas.get((area, db))
        if not e:
            return None
        buf, valid = e
        if start + size > len(buf) or 0 in valid[start:start + size]:
            return None
        return bytes(buf[start:start + size])

    def get(self, a):
        """Value of an Addr (bit->0/1, word->int signed, dword->int signed, timer->ms remaining)."""
        if isinstance(a, str):
            a = parse(a)
        if a is None:
            return None
        if a.area == 'DB' and a.db is None:
            return None
        key_area = 'DB' if a.area == 'DB' else a.area
        r = self.raw(key_area, a.db, a.byte, a.size)
        if r is None:
            return None
        if a.kind == 'bit':
            return (r[0] >> a.bit) & 1
        if a.kind == 'byte':
            return r[0]
        if a.kind == 'word':
            return struct.unpack('>h', r)[0]
        if a.kind == 'dword':
            return struct.unpack('>i', r)[0]
        if a.kind == 'timer':
            return s5time_to_ms(struct.unpack('>H', r)[0])
        if a.kind == 'counter':
            w = struct.unpack('>H', r)[0]
            return ((w >> 8) & 0xF) * 100 + ((w >> 4) & 0xF) * 10 + (w & 0xF)
        return None

    def get_real(self, a):
        if isinstance(a, str):
            a = parse(a)
        if a is None or a.kind != 'dword':
            return None
        r = self.raw('DB' if a.area == 'DB' else a.area, a.db, a.byte, 4)
        return None if r is None else struct.unpack('>f', r)[0]

    def get_uword(self, a):
        if isinstance(a, str):
            a = parse(a)
        r = self.raw('DB' if a.area == 'DB' else a.area, a.db, a.byte, 2)
        return None if r is None else struct.unpack('>H', r)[0]

    def bytes_of(self, area, db=None):
        e = self.areas.get((area, db))
        return e
