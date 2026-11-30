"""Find pneumatic movements (valve output → end-of-travel sensor) in a PLC model.

Two sources:
  * names   – B3 convention: output "<zone>L<direction> <device>" and input "<zone>K<direction> <device>",
              e.g. Q77.0 "1LSU BARRIERA CENTR." ↔ I53.5 "1KSU BARRIERA CENTR."
  * PLC time-outs – the logic wired into the SET input of a time-out block (B3: FC176) names the valve that is
              on and the sensor that has not arrived yet; VAL_SET gives the limit (0.1 s) and an "OFF" contact
              (M1.3) means the PLC check is switched off.
The result uses the `cylinders` format the BrickMon engine supervises.
"""
import re
from collections import OrderedDict

# direction word -> UP / DN (labels only: SU up, GIU down, AV forward, IND back, AP open, SAP release,
# CH close, SCH unclamp, ROT90 / ROT0 rotation)
DIRS = OrderedDict([('ROT90', 'UP'), ('ROT0', 'DN'), ('SAP', 'DN'), ('SCH', 'DN'), ('GIU', 'DN'), ('IND', 'DN'),
                    ('SU', 'UP'), ('AV', 'UP'), ('AP', 'UP'), ('CH', 'UP')])
_RX = re.compile(r'^(\d)([LK])(' + '|'.join(DIRS) + r')[ _.](.+)$')
OFF_BIT = 'M1.3'
DEFAULT_TIMEOUT_S = 5.0


def _norm(s):
    return re.sub(r'[^A-Z0-9]', '', s.upper())


def _parse(name):
    m = _RX.match((name or '').strip().upper())
    if not m:
        return None
    zone, kind, word, dev = m.groups()
    return {'zone': zone, 'kind': kind, 'word': word, 'dir': DIRS[word], 'device': _norm(dev), 'label': dev.strip()}


def name_pairs(symbols):
    """Valve/sensor pairs whose names differ only by L (output) / K (input)."""
    outs, ins = {}, {}
    for ad, s in symbols.items():
        p = _parse(s.get('name', ''))
        if not p:
            continue
        key = (p['zone'], p['word'], p['device'])
        if p['kind'] == 'L' and ad.startswith('Q'):
            outs[key] = (ad, s.get('name', ''), p)
        elif p['kind'] == 'K' and ad.startswith('I'):
            ins[key] = (ad, s.get('name', ''), p)
    out = []
    for key, (q, qn, p) in outs.items():
        if key in ins:
            i, iname, _ = ins[key]
            out.append({'zone': p['zone'], 'device': p['device'], 'label': p['label'], 'dir': p['dir'],
                        'valve': q, 'valve_name': qn, 'sensor': i, 'sensor_name': iname})
    return out


def _bits(e, acc, neg=False):
    """[(addr, negated)] in order of appearance."""
    if not isinstance(e, dict):
        return acc
    if e.get('t') == 'bit':
        acc.append((e['a'], neg))
    for c in e.get('c', []):
        _bits(c, acc, neg)
    if isinstance(e.get('e'), dict):
        _bits(e['e'], acc, not neg if e.get('t') == 'not' else neg)
    return acc


def _moves_in(e, symbols):
    """(valve, sensor) pairs of one time-out SET expression: the valves that are on (positive Q bits) and the
    sensors not reached yet (negated I bits), matched by direction word in their names, else by order."""
    seen, qs, iz = set(), [], []
    for a, neg in _bits(e, []):
        if a in seen:
            continue
        seen.add(a)
        if a.startswith('Q') and not neg:
            qs.append(a)
        elif a.startswith('I') and neg:
            iz.append(a)
    dir_of = {a: (_parse(symbols.get(a, {}).get('name', '')) or {}).get('dir') for a in qs + iz}
    pairs, free = [], list(iz)
    for q in qs:
        s = next((i for i in free if dir_of[i] and dir_of[i] == dir_of[q]), None) or (free[0] if free else None)
        if s:
            pairs.append((q, s))
            free.remove(s)
    return pairs


def _positive_bits(e, acc, neg=False):
    if not isinstance(e, dict):
        return acc
    if e.get('t') == 'bit' and not neg:
        acc.add(e['a'])
    for c in e.get('c', []):
        _positive_bits(c, acc, neg)
    if isinstance(e.get('e'), dict):
        _positive_bits(e['e'], acc, not neg if e.get('t') == 'not' else neg)
    return acc


def plc_timeout_movements(model, block='FC176'):
    S = model.get('symbols', {})
    out = []
    for c in model.get('calls', []):
        if c.get('callee_id', c.get('callee')) != block:
            continue
        e = (c.get('pin_exprs') or {}).get('SET')
        if not e:
            continue
        try:
            to = int(str(c.get('params', {}).get('VAL_SET', '')).strip()) / 10
        except ValueError:
            to = None
        disabled = OFF_BIT in _positive_bits(e, set())
        for q, i in _moves_in(e, S):
            p = _parse(S.get(q, {}).get('name', ''))
            out.append({'valve': q, 'sensor': i, 'valve_name': S.get(q, {}).get('name', ''),
                        'sensor_name': S.get(i, {}).get('name', ''), 'dir': p['dir'] if p else None,
                        'zone': p['zone'] if p else None, 'label': p['label'] if p else S.get(q, {}).get('name', q),
                        'timeout_s': to, 'plc_timeout_disabled': disabled, 'alarm': c.get('params', {}).get('ON_TIMER'),
                        'where': f'{c.get("caller")} N{c.get("net")}', 'val_set': c.get('params', {}).get('VAL_SET')})
    return out


def _sig(addr, name):
    return {'addr': addr, 'alt': [], 'neg': False, 'name': name} if addr else None


def _entry(index, zone, label, source):
    nm = f'Z{zone} {label}' if zone else label
    return {'index': index, 'title': nm, 'name': nm, 'area': f'Zone {zone}' if zone else '', 'bench': f'Zone {zone}' if zone else '',
            'Q_UP': None, 'I_UP': None, 'Q_DN': None, 'I_DN': None, 'err_up': None, 'err_dn': None, 'sp_word': None,
            'cnt_word': None, 'timeout_s': DEFAULT_TIMEOUT_S, 'timeout_src': 'monitor default', 'source': source,
            'confirmed': True, 'plc_timeout_disabled': False}


def _put(entry, d, m):
    d = d if d in ('UP', 'DN') else ('DN' if entry['Q_UP'] else 'UP')
    entry['Q_' + d] = _sig(m['valve'], m.get('valve_name', ''))
    entry['I_' + d] = _sig(m['sensor'], m.get('sensor_name', ''))


def _apply_timeout(entry, t):
    if t.get('timeout_s'):
        entry['timeout_s'] = t['timeout_s']
    entry['timeout_src'] = f'PLC {t["where"]} (VAL_SET {t.get("val_set")}' + (', switched off)' if t['plc_timeout_disabled'] else ')')
    entry['plc_timeout_disabled'] = bool(entry['plc_timeout_disabled'] or t['plc_timeout_disabled'])
    if t.get('alarm'):
        entry['plc_alarm'] = t['alarm']


def build_cylinders(name, plc, start_index=0):
    cyl = OrderedDict()
    for m in name:
        key = (m['zone'], m['device'])
        if key not in cyl:
            cyl[key] = _entry(0, m['zone'], m['label'], 'name')
        _put(cyl[key], m['dir'], m)
    by_valve = {}
    for e in cyl.values():
        for d in ('UP', 'DN'):
            if e['Q_' + d]:
                by_valve[e['Q_' + d]['addr']] = e
    groups = OrderedDict()
    for t in plc:
        if t['valve'] in by_valve:
            e = by_valve[t['valve']]
            _apply_timeout(e, t)
            d = 'UP' if (e['Q_UP'] or {}).get('addr') == t['valve'] else 'DN'
            named = (e['I_' + d] or {}).get('addr')
            if named and named != t['sensor']:
                # the names and the PLC program disagree: no alarm until the real data (or an engineer) settles it
                e['confirmed'] = False
                e['conflict'] = (e.get('conflict', '') + f'{t["valve"]}: names → {named} ({e["I_" + d]["name"]}), '
                                 f'PLC time-out {t["where"]} → {t["sensor"]} ({t["sensor_name"]}). ').strip() + ' '
        else:
            groups.setdefault(t['where'], []).append(t)
    for where, ts in groups.items():
        e = _entry(0, ts[0]['zone'], ts[0]['label'], 'plc_timeout')
        for t in ts[:2]:
            _put(e, t['dir'], t)
            _apply_timeout(e, t)
        cyl[('plc', where)] = e
    out = list(cyl.values())
    for i, e in enumerate(out):
        e['index'] = start_index + i
    return out
