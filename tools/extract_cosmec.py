#!/usr/bin/env python3
"""
Machine profile for COSMEC (kiln-car unloading and packing line, TIA Portal), built from the model produced by
tia_pdf_model.py from the French TIA printout and the PLC tag table PLCTagsCosmec.xlsx (no comments).

  python extract_cosmec.py --model ../app/machines/COSMEC/model_base.json --out ../app/machines/COSMEC/machine.json

Same program family as B3 › Déchargeur (Cosmec): FC101 MAN-AUT per zone, ALL.nnn alarm bits M1200…, FC181 Siemens
inverters, FC176/FC170 movement time-outs, FB21 Kübler / FB31 virtual encoders, FB190 production history.
"""
import argparse
import json
import re
from collections import defaultdict, Counter
from pathlib import Path

from movements import build_cylinders, name_pairs, plc_timeout_movements

TYPE_SIZE = {'Bool': 1, 'Byte': 1, 'Char': 1, 'Int': 2, 'Word': 2, 'UInt': 2, 'S5Time': 2, 'Date': 2,
             'DInt': 4, 'DWord': 4, 'Real': 4, 'Time': 4, 'UDInt': 4, 'LInt': 8, 'LReal': 8}
# zones = the 11 FC101 MAN-AUT instances in FC1 (AUT1…AUT10 = M11.0…M20.0, AUT11 = M10.0), named from their I/O
ZONES = {1: 'Zone 1 – kiln-car unloading gripper (6 heads)', 2: 'Zone 2 – infeed rollers / layer laying (L1, L2)',
         3: 'Zone 3 – line 1: chains, layer turner, tipper, paddles', 4: 'Zone 4 – line 2: chains, layer turner, tipper, paddles',
         5: 'Zone 5 – line 1 pack gripper', 6: 'Zone 6 – line 1 pack conveyor (IPE)', 7: 'Zone 7 – line 2 pack conveyor (IPE)',
         8: 'Zone 8 – overlap gripper (pack stacking)', 9: 'Zone 9 – slat conveyor / fork centring',
         10: 'Zone 10 – fork gantry, truck loading (X, Y, lift, rotation, tilt)', 11: 'Zone 11 – line 2 pack gripper'}
BLOCK_ZONE = {'FC1': 0, 'FC6': 0, 'FC110': 0, 'FC193': 0, 'FC194': 0, 'FC192': 0,
              **{f'FC{n}': 1 for n in range(10, 14)}, **{f'FC{n}': 2 for n in range(20, 23)},
              **{f'FC{n}': 3 for n in range(30, 39)}, **{f'FC{n}': 4 for n in range(40, 49)},
              **{f'FC{n}': 5 for n in range(50, 54)}, **{f'FC{n}': 11 for n in range(55, 59)},
              **{f'FC{n}': 6 for n in range(60, 63)}, **{f'FC{n}': 7 for n in range(70, 73)},
              **{f'FC{n}': 8 for n in range(80, 84)}, **{f'FC{n}': 9 for n in range(90, 93)},
              **{f'FC{n}': 10 for n in range(95, 99)}, 'FB10': 2, 'FB11': 3, 'FB50': 0}


def leaves(e, acc, neg=False):
    if not isinstance(e, dict):
        return acc
    t = e.get('t')
    if t == 'bit':
        acc.append((e['a'], neg))
    elif t == 'not':
        leaves(e.get('e'), acc, not neg)
        return acc
    elif t == 'cmp':
        acc.append((f'{e.get("l")} {e.get("op", "")[:-1]} {e.get("r")}', False))
    for c in e.get('c', []):
        leaves(c, acc, neg)
    if t == 'edge':
        leaves(e.get('e'), acc, neg)
    return acc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--ip', default='')
    a = ap.parse_args()
    mp_ = Path(a.model)
    m = json.loads(mp_.read_text(encoding='utf-8'))
    S = m['symbols']
    by_name = {v['name']: k for k, v in S.items()}
    nc = set(m.get('not_called', []))
    blocks = {b['id']: b for b in m['blocks']}
    W = defaultdict(list)
    for x in m['assigns']:
        if not x.get('dead'):
            W[x['target']].append(x)
    findings = []

    def finding(sev, title, detail):
        findings.append({'sev': sev, 'title': title, 'detail': detail})

    def sym(ad):
        return S.get(ad, {}).get('name', '')

    db_by_name = {d['name']: k for k, d in m['dbs'].items()}

    def field_name(ad):
        mm_ = re.match(r'^DB(\d+)\.DB([XBWD])(\d+)(?:\.(\d))?$', ad or '')
        if not mm_:
            return ''
        off = f'{mm_.group(3)}.{mm_.group(4) or 0}'
        return next((f['name'] for f in m['dbs'].get(mm_.group(1), {}).get('fields', []) if f.get('offset') == off), '')

    def res(v):
        """call parameter text -> address"""
        if not isinstance(v, str):
            return None
        v = v.strip()
        mm_ = re.match(r'^"([^"]+)"\.(.+)$', v)
        if mm_ and mm_.group(1) in db_by_name:
            k = db_by_name[mm_.group(1)]
            last = mm_.group(2).split('.')[-1].strip('"')
            f = [x for x in m['dbs'][k]['fields'] if x['name'] == last and x.get('offset')]
            if len(f) == 1:
                b_, bit = f[0]['offset'].split('.')
                return f'DB{k}.DBX{b_}.{bit}' if f[0]['type'] == 'Bool' else \
                    f'DB{k}.DB{ {1: "B", 2: "W", 4: "D"}.get(TYPE_SIZE.get(f[0]["type"], 2), "W")}{b_}'
            return None
        if v.startswith('"') and v.endswith('"'):
            return by_name.get(v.strip('"'))
        if re.match(r'^(DB\d+\.DB[XBWD]\d|[IQM][BWD]?\d|[TC]\d)', v):
            return v
        return None

    # ------------------------------------------------------------ DB sizes (for the read plan) + optimized DBs
    opt = []
    for k, d in m['dbs'].items():
        size = 0
        for f in d.get('fields', []):
            if f.get('offset'):
                b_ = int(f['offset'].split('.')[0])
                size = max(size, b_ + TYPE_SIZE.get(f['type'], 2))
        d['size'] = size
        if d.get('optimized'):
            opt.append(f'DB{k} "{d["name"]}"')
    mp_.write_text(json.dumps(m, ensure_ascii=False), encoding='utf-8')
    if opt:
        finding('warning', f'{len(opt)} data blocks use optimized access – not readable from outside',
                'These DBs have no fixed offsets (TIA "Optimized block access"), so an S7 client cannot read them: ' +
                ', '.join(opt[:25]) + (' …' if len(opt) > 25 else '') + '. They include the virtual encoders (FB31 instances: '
                'MISURA_mm). To monitor them, clear "Optimized block access" in the DB properties (download needed, the '
                'CPU stays in RUN for most changes) – or ignore them: BrickMon works without.')

    WORDS = {'CAT': 'chain', 'PAL.MIS': 'measuring paddle', 'PAL.PROGR': 'programming paddle', 'PAL': 'paddle',
             'RIB': 'tipper', 'SOLL': 'lift', 'TRASL': 'travel', 'ROT': 'rotation', 'PINZA': 'gripper', 'RULLI': 'rollers',
             'RESTI': 'leftovers', 'PRESA': 'pick-up', 'GIRASTRATO': 'layer turner', 'MIS': 'measuring', 'IPE': 'pack conveyor', 'TAP': 'slat conveyor', 'TAPPETO': 'belt', 'ASSE': 'axis',
             'BRANDEGGIO': 'tilt', 'TESTA': 'head', 'SX': 'left', 'DX': 'right', 'SU': 'up', 'GIU': 'down', 'LON': 'far', 'VIC': 'near'}

    def drive_name(c):
        """Siemens inverter called by FC181: name from the speed locals (#LENTA_CAT_11 → chain 11) or the command bit."""
        p = c['params']
        for k in ('LENTA', 'VEL_1', 'VEL_2'):
            v = str(p.get(k) or '')
            mm_ = re.match(r'^#(?:LENTA|VEL\d?|VEL)_(.+?)_?$', v)
            if mm_:
                raw = mm_.group(1).replace('_', ' ').strip()
                break
        else:
            raw = ''
        fwd = re.sub(r'^\d+C', '', sym(res(p.get('CL_FWD')) or '') or '').strip(' ._')
        if raw in ('', 'ALL', 'MAN'):
            raw = re.sub(r'^(AV|IND|SU|GIU|ONS)_?', '', fwd).strip(' ._') or raw
        if raw == 'RULLI':
            raw = re.sub(r'^(AV|IND|SU|GIU)_?', '', fwd).strip(' ._') or raw
        mh = re.search(r'TESTA\s*(\d)', fwd)
        if mh and 'TESTA' not in raw:
            raw = f'{raw} TESTA {mh.group(1)}'
        mr = re.search(r'(SX|DX)$', fwd)
        if mr and mr.group(1) not in raw:
            raw = f'{raw} {mr.group(1)}'
        txt = raw
        for k_, v_ in sorted(WORDS.items(), key=lambda kv: -len(kv[0])):
            txt = re.sub(rf'(?<![A-Za-z]){re.escape(k_)}(?![A-Za-z])', v_, txt)
        z = BLOCK_ZONE.get(c['caller'], 0)
        return f'Z{z} {txt}'.strip() if z else txt, raw

    # ------------------------------------------------------------ alarms: "ALL.nnn" memory bits (M1200…M1299)
    alarms = []
    for ad, r in S.items():
        mm = re.match(r'^ALL\.(\d+)$', r['name'])
        if not mm:
            continue
        ws = [x for x in W.get(ad, []) if x['kind'] in ('S', '=', 'CALL_OUT')]
        if not ws:
            continue
        no = int(mm.group(1))
        x = ws[0]
        e = x.get('expr')
        ls = leaves(e, [])
        dis = any(l_ == 'M1.3' and not ng for l_, ng in ls)
        blk = x['block']
        bname = blocks.get(blk, {}).get('name', blk)
        if x['kind'] == 'CALL_OUT':
            cal = next((c for c in m['calls'] if c['caller'] == blk and c['net'] == x['net'] and
                        any(res(v) == ad or v == ad for v in c['params'].values())), None)
            if cal and cal['callee_id'] in ('FC181', 'FC182'):
                text = f'Inverter {drive_name(cal)[0]} fault (I/O address {cal["params"].get("ADDRESS")})'
            elif cal and cal['callee_id'] in ('FC176', 'FC170', 'FC171'):
                gl = [(sym(l_) or l_) + (' = 0' if ng else '') for l_, ng in leaves(cal.get('guard'), [])
                      if l_ not in ('M1.2', 'M1.3') and not str(l_).startswith(('T2', '#'))]
                mot = sym(res(cal['params'].get('MOTORE')) or '')
                what = ', '.join(dict.fromkeys(gl))[:100] or (mot if mot not in ('ON', '') else '')
                text = f'Time-out: {what} (limit {cal["params"].get("VAL_SET")})' if what else \
                    f'Time-out (limit {cal["params"].get("VAL_SET")} – {cal["callee_id"]} in {blk} network {x["net"]})'
            elif cal and cal['callee_id'] in ('FB20', 'FB21'):
                text = f'Encoder {cal.get("instance") or ""} {x.get("param", "")}'.strip()
            else:
                text = f'{x.get("callee") or "call"}.{x.get("param", "")}'
        else:
            names = [(sym(l_) or l_) + (' = 0' if ng else '') for l_, ng in ls if l_ not in ('M1.2', 'M1.3')]
            mdp = re.search(r'DB400\.DBX(\d+)\.(\d)', json.dumps(e))
            if mdp:
                node = (int(mdp.group(1)) - 6) * 8 + int(mdp.group(2))
                text = f'PROFINET device {node} missing (FB35 DP_ALLARMI[{node}])'
            else:
                text = ', '.join(dict.fromkeys(names))[:120] or f'Alarm {no}'
        zone = BLOCK_ZONE.get(blk, 0)
        mb = re.match(r'^M(\d+)\.(\d)$', ad)
        gi = (int(mb.group(1)) - 1200) // 4 if mb else 0
        alarms.append({'no': no, 'group': gi, 'addr': ad, 'fc': blk, 'net': x['net'], 'line': x['line'],
                       'text': f'{text}', 'text2': f'{r["name"]} – {bname}', 'latched': x['kind'] == 'S',
                       'possibly_disabled': dis, 'expr': e, 'zone': zone,
                       'area': ZONES.get(zone, 'General') if zone else 'General'})
    alarms.sort(key=lambda r: r['no'])
    ngr = max((al['group'] for al in alarms), default=0) + 1
    alarm_groups = [{'index': gi, 'first': gi * 32 + 1, 'last': gi * 32 + 32, 'fc': '', 'title': '', 'prefix': 'M',
                     'byte0': 1200 + 4 * gi, 'dword': f'MD{1200 + 4 * gi}', 'problem_bit': None, 'new_bit': None,
                     'area': Counter(al['area'] for al in alarms if al['group'] == gi).most_common(1)[0][0]
                     if any(al['group'] == gi for al in alarms) else ''} for gi in range(ngr)]
    dis = [al['no'] for al in alarms if al['possibly_disabled']]
    if dis:
        finding('warning', f'{len(dis)} alarm(s) disabled with "OFF" (M1.3)',
                'Alarm conditions ANDed with the always-0 bit "OFF": ' + ', '.join(f'ALL.{n:03d}' for n in dis[:40]) + '.')
    finding('warning', 'Alarm texts are not in this export',
            f'{len(alarms)} alarm bits "ALL.nnn" (M1200–M1299, copied to DB193 for the HMI) are set in the alarm FCs; their '
            'texts live in the HMI project (Discrete alarms). BrickMon names each alarm from its trigger condition. Export '
            'the HMI alarm list (HMI alarms → Discrete alarms → Export, .xlsx) and send it to get the operator texts.')

    # ------------------------------------------------------------ operating groups: 6 cycle zones (FC101 called 6x by FC1)
    groups = []
    for j, c in enumerate([c for c in m['calls'] if c['callee_id'] == 'FC101'], 1):
        p = c['params']
        auto = res(p.get('BIT_AUTOMATICO'))
        mz = re.search(r'AUT(\d+)', p.get('BIT_AUTOMATICO') or '')
        i = int(mz.group(1)) if mz else j
        man = res(p.get('BIT_MAN'))
        cyc = res(p.get('CICLO_ZONA'))
        lamp = next((x['target'] for x in m['assigns'] if x['block'] == 'FC1' and x['net'] == c['net']
                     and x['target'].startswith('Q')), None)
        groups.append({'n': i, 'title': ZONES.get(i, f'Zone {i}'), 'area': ZONES.get(i, f'Zone {i}'), 'auto_run': auto,
                       'manual_run': man, 'aux_auto': cyc, 'aux_man': None, 'lamp': lamp, 'start_horn': res(p.get('AVVISO_AUTOMATICO')),
                       'timer': '', 'block': 'FC1', 'line': c['line'], 'status_byte': None,
                       'alarm_groups': sorted({al['group'] for al in alarms if al['zone'] == i}),
                       'problem_bits': [], 'local_bit': None, 'prod_key': 'cars' if i <= 4 else 'packs', 'standby': res(p.get('STANDBY')),
                       'note': f'FC101 MAN-AUT instance {i}: AUTO {auto}, MAN {man}, cycle {cyc}'})

    # ------------------------------------------------------------ drives: Siemens inverters via FC181 / FC182
    drives = []
    for c in m['calls']:
        if c['callee_id'] not in ('FC181', 'FC182') or c['caller'] in nc:
            continue
        p = c['params']
        try:
            addr = int(p.get('ADDRESS'))
        except (TypeError, ValueError):
            continue
        fwd = res(p.get('CL_FWD'))
        nm, raw = drive_name(c)
        tag = f'Z{BLOCK_ZONE.get(c["caller"], 0)} {raw}'.strip() if raw else f'INV@{addr}'
        speed_out = res(p.get('SPEED_HZ'))
        drives.append({'tag': tag, 'title': nm, 'name': nm, 'fc': c['callee_id'], 'kind': 'siemens',
                       'pi': addr, 'pq': addr, 'cmd_byte': None, 'run_bit': None, 'fault_bit': res(p.get('ALLARME')),
                       'ready_bit': None, 'warn_bit': res(p.get('ALLARME_PRONTO')), 'dp_address': None, 'dp_missing_bit': None,
                       'dp_error_bit': None, 'caller': c['caller'], 'line': c['line'], 'maybe_disabled': False,
                       'cmd': {k: v for k, v in (('fwd', fwd), ('rev', res(p.get('CL_REV'))), ('slow', res(p.get('CL_VEL1'))))
                               if v and v not in ('M1.2', 'M1.3')},
                       'actual_word': speed_out, 'speed_ref': None,
                       'sw_bits': {'ready': 1, 'running': 2, 'fault': 3, 'warning': 7, 'currlim_n': 11, 'overtemp_n': 13},
                       'speed_scale': 16384, 'zone': BLOCK_ZONE.get(c['caller'], 0)})
    drives.sort(key=lambda d: d['tag'])
    dup = [t for t, n in Counter(d['tag'] for d in drives).items() if n > 1]
    for d in drives:
        if d['tag'] in dup:
            d['tag'] = f'{d["tag"]}@{d["pi"]}'
    if drives:
        finding('info', f'{len(drives)} Siemens inverters read by I/O address',
                'FC181 / FC182 read each drive with "L IW[AR1]" at the address given in ADDRESS (status word ZSW1, actual '
                'speed, current) and write control word, set-point and ramps. The drive current (output CORRENTE) is written '
                'to a temporary variable and lost; BrickMon reads the three words itself at IW[ADDRESS]…IW[ADDRESS+4] '
                '(running, fault, warning, speed, current) for every drive: ' +
                ', '.join(f'{d["tag"]}@{d["pi"]}' for d in drives[:60]) + '.')

    # ------------------------------------------------------------ encoders
    encoders = []
    for c in m['calls']:
        if c['caller'] in nc or c['callee_id'] not in ('FB20', 'FB21'):
            continue
        inst = c.get('instance') or ''
        dbn = None
        if inst:
            dbn = next((k for k, v in m['dbs'].items() if v['name'] == inst or f'DB{k}' == inst), None)
        if not dbn:
            continue
        d = m['dbs'][dbn]
        f = {x['name']: x for x in d['fields'] if x.get('offset')}
        if c['callee_id'] == 'FB20':
            val = f.get('Encoder')
            encoders.append({'name': f'{d["name"]} (Lika, {c["params"].get("PIW")})', 'value': f'DB{dbn}.DBW{val["offset"].split(".")[0]}' if val else None,
                             'piw': c['params'].get('PIW'), 'max': c['params'].get('ENC_max'), 'min': c['params'].get('ENC_min'),
                             'alarm_stop': f'DB{dbn}.DBX16.0', 'alarm_max': f'DB{dbn}.DBX16.1', 'alarm_min': f'DB{dbn}.DBX16.2',
                             'alarm_jump': None, 'alarm_pos': None, 'block': c['caller'], 'kind': 'FB20 Lika'})
        else:
            val = f.get('ENC_RELATICO_INT_mm') or f.get('ENC_Relativo_INT')
            encoders.append({'name': f'{d["name"]} (Kübler, address {c["params"].get("IND_ENC")})',
                             'value': f'DB{dbn}.DBW{val["offset"].split(".")[0]}' if val else None, 'piw': None,
                             'max': c['params'].get('VAL_ENC_MAX'), 'min': c['params'].get('VAL_ENC_MIN'),
                             'alarm_stop': f'DB{dbn}.DBX22.0', 'alarm_jump': f'DB{dbn}.DBX22.1', 'alarm_max': f'DB{dbn}.DBX22.3',
                             'alarm_min': None, 'alarm_pos': f'DB{dbn}.DBX22.2', 'block': c['caller'], 'kind': 'FB21 Kübler'})
    encoders = [e for e in encoders if e.get('value')]

    # ------------------------------------------------------------ production: FB190 history, two instances
    # FC10 net 28: DB197 "PROD.CARRI"  – pulse = zone 1 end of cycle with layer 3/4 memory (M150.1, M137.2/.3),
    #              NR_INCR 1, NR_IMP_x_INC 3 → Attuale_* = kiln cars × 10 + unloadings already done on the car in progress
    # FC50 net 13: DB190 "PROD.PACCHI" – pulse = end of cycle of the pack gripper L1 (M546.7) or L2 (M596.7) with
    #              layer 3/4 memory, NR_INCR 2, NR_IMP_x_INC 1 → Attuale_* = packs (2 per pulse)
    # FB190 (network 11): adds NR_PILE_PER_SPINTA (= 1 here) per pulse; when the remainder of value / INCREMENTO
    # (NR_INCR × 10, or NR_INCR when NR_IMP_x_INC = 1) reaches NR_IMP_x_INC it subtracts NR_IMP_x_INC and adds INCREMENTO.
    counters, plc_c = [], []
    inst = {c.get('instance'): c for c in m['calls'] if c['callee_id'] == 'FB190' and c['caller'] not in nc}

    def fields(dbn):
        return {x['name']: x for x in m['dbs'].get(dbn, {}).get('fields', []) if x.get('offset')}
    for dbn, what in (('197', 'Kiln cars'), ('190', 'Packs')):
        f = fields(dbn)
        for k_, lab in (('Attuale_turno_1', 'current shift 1'), ('Attuale_turno_2', 'current shift 2'),
                        ('Attuale_turno_3', 'current shift 3'), ('Attuale_giorno', 'today'),
                        ('Precedente_turno_1', 'previous shift 1'), ('Precedente_turno_2', 'previous shift 2'),
                        ('Precedente_turno_3', 'previous shift 3'), ('Precedente_giorno', 'yesterday')):
            if k_ in f:
                plc_c.append({'label': f'{what} {lab} (DB{dbn}.{k_}' + (': cars×10 + unloadings on the car)' if dbn == '197' else ')'),
                              'addr': f'DB{dbn}.DBW{f[k_]["offset"].split(".")[0]}', **({'coded': 10} if dbn == '197' else {})})
    cars_day = next((p['addr'] for p in plc_c if p['label'].startswith('Kiln cars today')), 'DB197.DBW30')
    packs_day = next((p['addr'] for p in plc_c if p['label'].startswith('Packs today')), 'DB190.DBW30')
    c197 = inst.get('DB197') or {}
    try:
        per_car = int(str((c197.get('params') or {}).get('NR_IMP_x_INC', '3')).strip())
    except ValueError:
        per_car = 3
    counters.append({'key': 'cars', 'label': 'Kiln cars unloaded (FB190 → DB197)', 'kind': 'coded', 'part': 'wagons',
                     'addr': cars_day, 'base': 10, 'per_wagon': per_car, 'line': 'car', 'unit': 'cars',
                     'thirds_of': 'car_stacks',
                     'note': f'DB197.Attuale_giorno = cars × 10 + unloading cycles already done on the car in progress '
                             f'({per_car} zone-1 cycles per car; FB190 in FC10 network 28)'})
    # every count of DB197 = one stack (pile) of the kiln car fully unloaded by zone 1: the FB190 pulse is the end of
    # cycle of zone 1 (M150.1 = edge of M100.0 "1MEM_fine ciclo", set when the layer counter DB10.DBW220 reaches its
    # maximum) and only when the gripper took layer 3 or 4 of that stack (M137.2 / M137.3) – 3 stacks = 1 car
    counters.append({'key': 'car_stacks', 'label': 'Kiln-car stacks unloaded (zone 1, FB190 → DB197)', 'kind': 'coded',
                     'part': 'pillars', 'addr': cars_day, 'base': 10, 'per_wagon': per_car, 'line': 'car', 'unit': 'stacks',
                     'hidden': True, 'cycle_chart': 'Stacks unloaded from the kiln cars (zone 1)', 'per_group': per_car,
                     'note': 'units digit of DB197 = stacks already unloaded from the car in progress; the time between two '
                             'counts is the unloading time of a stack'})
    counters.append({'key': 'packs', 'label': 'Packs (FB190 → DB190)', 'cycle_chart': 'Pack gripper cycles (2 packs each)', 'kind': 'counter', 'addr': packs_day, 'unit': 'packs',
                     'note': 'DB190.Attuale_giorno: +2 per end of cycle of a pack gripper (zone 5 L1 / zone 11 L2), '
                             'reset by the PLC at the start of shift 1'})
    lay = [c for c in m['calls'] if c['callee_id'] == 'FC130' and c['caller'] not in nc]
    for c in lay:
        cs = c['params'].get('CONT_STRATI')
        if cs and 'OFF' not in str(c['params'].get('IMP_CONTEGGIO')):
            plc_c.append({'label': f'Layer counter {c["caller"]} net {c["net"]} ({cs})', 'addr': res(cs) or cs})
    production = {'db': 190, 'counters': counters, 'primary': ['cars', 'packs'], 'kpi_label': 'Kiln cars unloaded',
                  'recipe_addr': 'DB8.DBW1192', 'formats': {}, 'plc_counters': [p for p in plc_c if p['addr']],
                  'recipe_note': 'active material DB8.DBW1192 (FB8 "CAMBIO MATERIALE")'}
    finding('info', 'Shift production is counted in the PLC (FB190 → DB197 cars, DB190 packs)',
            'FB190 keeps the count per shift (current / previous shift 1-3, today, yesterday) with shift start hours '
            'Ora_inizio_turno1..3 = 5, 13, 21 (DB190.DBW18/20/22, copied to DB197 by FC10). Kiln cars (DB197) are coded: '
            f'every zone-1 end of cycle with layer 3 or 4 adds 1, after {per_car} the PLC subtracts {per_car} and adds 10, so '
            'Attuale_giorno = cars × 10 + cycles done on the car in progress (e.g. 72 = 7 cars + 2/3). Packs (DB190) add 2 per '
            'end of cycle of the pack grippers (zone 5 line 1 or zone 11 line 2). The count pulses last one PLC scan, so '
            'BrickMon counts the increments of the PLC day counters, which cannot be missed.')

    # ------------------------------------------------------------ movements (valve → end sensor), timed by BrickMon
    cylinders = build_cylinders(name_pairs(m['symbols']), plc_timeout_movements(m))
    zone_names = {str(g['n']): g['area'] for g in groups}
    for c in cylinders:
        z = c['area'].replace('Zone ', '')
        if z in zone_names:
            c['area'] = c['bench'] = zone_names[z]
    off = [c for c in cylinders if c['plc_timeout_disabled']]
    if off:
        finding('warning', f'{len(off)} PLC movement time-outs are switched off',
                'The time-out checks of these movements (FC176 "TSE ALLARMI") have an "OFF" contact (M1.3) in their SET '
                'input, so the PLC never raises them: ' + '; '.join(f'{c["name"]} ({c.get("plc_alarm") or "?"}, '
                                                                     f'{c["timeout_s"]:g} s)' for c in off[:30]) +
                '. BrickMon times these movements itself and warns when one gets slow or does not finish.')
    conf = [c for c in cylinders if c.get('conflict')]
    if conf:
        finding('warning', f'{len(conf)} movements: the names and the PLC program disagree on the end sensor',
                'The PLC time-out logic checks a different sensor than the one with the matching name: ' +
                ' '.join(f'{c["name"]}: {c["conflict"]}' for c in conf[:10]) + ' Either the symbol names are swapped or '
                'the PLC check uses the wrong sensors (which may be why it is switched off). BrickMon times these '
                'movements without alarms until the real data shows which sensor follows the valve (Insights › '
                'Movements found in the data) and an engineer confirms it.')
    finding('info', f'{len(cylinders)} movements timed by BrickMon',
            f'{sum(c["source"] == "name" for c in cylinders)} found from the valve / sensor names (L… / K…), '
            f'{sum(c["source"] == "plc_timeout" for c in cylinders)} from the PLC time-out blocks; '
            f'{sum(c["timeout_src"].startswith("PLC") for c in cylinders)} use the PLC time limit. More are proposed on '
            'the Insights page once real data has been logged.')

    # ------------------------------------------------------------ timers, io
    timers = []
    for t, lst in W.items():
        if re.match(r'^T\d+$', t):
            for x in lst:
                if x['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                    timers.append({'timer': t, 'type': x['kind'], 'preset': x.get('preset'), 'block': x['block'],
                                   'net': x['net'], 'title': x.get('title', ''), 'name': sym(t), 'comment': ''})
    timers.sort(key=lambda r: int(r['timer'][1:]))
    io = sorted([{'addr': ad, 'name': r['name'], 'comment': r.get('comment', ''), 'spare': False}
                 for ad, r in S.items() if re.match(r'^[IQ]\d+\.\d$', ad)], key=lambda r: (r['addr'][0], float(r['addr'][1:])))

    # ------------------------------------------------------------ bypasses / special bits
    on_by = defaultdict(list)
    for x in m['assigns']:
        if x.get('dead'):
            continue
        e = x.get('expr')
        if isinstance(e, dict) and e.get('t') == 'or' and {'t': 'bit', 'a': 'M1.2'} in e.get('c', []) and x['kind'] in ('=', 'S'):
            on_by[x['block']].append(x['target'])
    if on_by:
        finding('info', 'Conditions bypassed with "OR ON" (M1.2)',
                '; '.join(f'{b} {blocks.get(b, {}).get("name", "")}: ' + ', '.join(f'{t} "{sym(t)}"' for t in ts[:6])
                          for b, ts in list(on_by.items())[:12]) + '.')
    unk = [x for x in m['assigns'] if 'unk' in json.dumps(x.get('expr')) and not x.get('dead')]
    finding('info', 'How this program was read',
            f'TIA Portal printout (PDF) + tag table: {len(m["blocks"])} blocks, '
            f'{sum(len(b["networks"]) for b in m["blocks"])} networks. Ladder networks were rebuilt from the drawing '
            f'(contacts, NC contacts, coils, boxes and wires), STL networks with the STEP 7 parser. {len(unk)} of '
            f'{len(m["assigns"])} assignments contain a part that cannot be evaluated live (edge pulses, IEC timers, '
            'local temporaries); the "why is it OFF" tracer shows those parts as "?".')
    finding('warning', 'No hardware configuration in the files received',
            'The program printout and the PLC tag table (4200 tags, no comments) were sent. The I/O goes up to I192 / Q190 on '
            'PROFINET stations (ST.5 … ST.19) and the drives are on PROFINET too. Send a screenshot of the device / network '
            'view (or Tools → Export CAx data, .aml) to get the CPU type and the device list.')
    finding('critical', 'Before connecting: PUT/GET',
            f'CPU IP {a.ip or "(not set)"}; the CPU type is not in the files received. On an S7-1500 (rack 0, slot 1) or S7-1200 enable "Permit '
            'access with PUT/GET communication from remote partner" (CPU properties → Protection & Security → Connection '
            'mechanisms) and download. DB190, DB193, DB197 and the zone DBs must have "Optimized block access" off to be '
            'read (they show offsets in the printout, so they are standard).')
    if nc:
        finding('info', 'Uncalled blocks', ', '.join(f'{b} "{blocks[b]["name"]}"' for b in sorted(nc) if b in blocks))

    machine = {
        'machine': {'id': 'COSMEC', 'name': 'COSMEC', 'group': 'COSMEC', 'type': 'unloading_packing_tia',
                    'description': 'Cosmec kiln-car unloading and packing line: 6-head unloading gripper (zone 1), infeed '
                                   'rollers and layer laying (2), two lines with chains, layer turners, tippers and paddles '
                                   '(3, 4), pack grippers (5, 11), pack conveyors (6, 7), overlap gripper (8), slat conveyor '
                                   '(9) and fork gantry loading trucks (10); Siemens inverters, Kübler / virtual encoders.'},
        'plc': {'cpu': 'not in the printout (TIA Portal project)', 'ip': a.ip, 'rack': 0, 'slot': 1,
                'mpi': None, 'watchdog_ms': None, 'step7': 'TIA Portal', 'profibus_baud': None},
        'shifts': {'source': 'PLC FB190: shift start hours DB190.DBW18/20/22 (5, 13, 21)', 'starts': ['05:00', '13:00', '21:00']},
        'production': production,
        'clock': {'plc_dt': 'RD_SYS_T (FB201 Time Tp-Plc → DB201)'},
        'clock_bytes': [0],
        'log_dbs': ['190', '193', '197'],
        'ob_faults': [],
        'scan_time': {},
        'energy': None,
        'power_safety': [x for x in [
            {'addr': by_name.get('BATTERIA'), 'what': 'Battery / UPS OK'},
            {'addr': by_name.get('MANCA_FASE'), 'what': 'Mains phase missing (relay)'},
            {'addr': by_name.get('24V_ELETTROV.'), 'what': '24 V DC electrovalves'},
            {'addr': by_name.get('24V_COMANDI'), 'what': '24 V DC controls'},
            {'addr': by_name.get('24V_PT1'), 'what': '24 V DC panel PT1'},
            {'addr': by_name.get('24V_PT2'), 'what': '24 V DC panel PT2'},
            {'addr': by_name.get('EMERG_GENERALE'), 'what': 'General emergency stop circuit'},
        ] + [{'addr': by_name.get(f'EMER_Z{z}'), 'what': f'Emergency stop circuit zone {z}'} for z in range(1, 12)]
          + [{'addr': by_name.get(f'MAGN_Z{z}'), 'what': f'Motor protection / contactors zone {z}'} for z in range(1, 12)]
          if x['addr']],
        'extra_alarms': [],
        'cycle_counters': {},
        'reset': {'pb': [by_name.get('PRESET_PT1'), by_name.get('PRESET_PT2')], 'bit': by_name.get('PRESET_GEN')},
        'alarm_groups': alarm_groups,
        'alarms': alarms,
        'groups': sorted(groups, key=lambda g: g['n']),
        'drives': drives,
        'cylinders': cylinders,
        'encoders': encoders,
        'robots': [],
        'timers': timers,
        'network': {'profibus': [], 'profibus_symbol_only': [], 'profinet': [], 'baud': None, 'mpi_partners': []},
        'io': io,
        'not_called_blocks': sorted(nc),
        'findings': sorted(findings, key=lambda f: {'critical': 0, 'warning': 1}.get(f['sev'], 2)),
        'sequence_bits': [],
    }
    machine['counts'] = {'alarms': len(alarms), 'drives': len(drives), 'cylinders': len(cylinders), 'timers': len(timers), 'io': len(io)}
    Path(a.out).write_text(json.dumps(machine, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(machine['counts']), 'groups', len(groups), 'encoders', len(encoders), 'findings', len(findings))


if __name__ == '__main__':
    main()
