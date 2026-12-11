#!/usr/bin/env python3
"""
Machine profile for B3 › Déchargeur (TIA Portal, CPU 1516-3 PN/DP), built from the model produced by
tia_pdf_model.py (program printout + tag table).

  python extract_b3.py --model ../app/machines/B3/dechargeur/model_base.json --out ../app/machines/B3/dechargeur/machine.json
"""
import argparse
import json
import re
from collections import defaultdict, Counter
from pathlib import Path

from movements import build_cylinders, name_pairs, plc_timeout_movements

TYPE_SIZE = {'Bool': 1, 'Byte': 1, 'Char': 1, 'Int': 2, 'Word': 2, 'UInt': 2, 'S5Time': 2, 'Date': 2,
             'DInt': 4, 'DWord': 4, 'Real': 4, 'Time': 4, 'UDInt': 4, 'LInt': 8, 'LReal': 8}
ZONES = {1: 'Zone 1 – rollers & chains (dryer outfeed)', 2: 'Zone 2 – programming belt / paddle L1',
         3: 'Zone 3 – programming belt / paddle L2', 4: 'Zone 4 – gripper (lift, travel, rotation)',
         5: 'Zone 5 – kiln-car movement (rope)', 6: 'Zone 6'}
BLOCK_ZONE = {'FC1': 0, 'FC6': 0, 'FC110': 0, 'FC16': 1, 'FC13': 1, 'FC14': 1, 'FC15': 1, 'FC10': 1, 'FC11': 1, 'FC12': 1,
              'FC17': 1, 'FC20': 2, 'FC22': 2, 'FC23': 2, 'FC24': 2, 'FC25': 2, 'FC30': 3, 'FC32': 3, 'FC33': 3, 'FC34': 3,
              'FC35': 3, 'FC40': 4, 'FC41': 4, 'FC42': 4, 'FC43': 4, 'FC51': 5, 'FC52': 5, 'FB50': 5}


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
                mot = re.search(r'(M\d{3})', sym(res(cal['params'].get('CL_FWD')) or '') or '')
                text = f'Inverter {mot.group(1) if mot else "@" + str(cal["params"].get("ADDRESS"))} fault (FC181, I/O address {cal["params"].get("ADDRESS")})'
            elif cal and cal['callee_id'] in ('FC176', 'FC170', 'FC171'):
                mot = sym(res(cal['params'].get('MOTORE')) or '')
                text = f'Time-out {mot or ""} (set {cal["params"].get("VAL_SET")} – {cal["callee_id"]})'.replace('  ', ' ')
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
    for i, c in enumerate([c for c in m['calls'] if c['callee_id'] == 'FC101'], 1):
        p = c['params']
        auto = res(p.get('BIT_AUTOMATICO'))
        man = res(p.get('BIT_MAN'))
        cyc = res(p.get('CICLO_ZONA'))
        lamp = next((x['target'] for x in m['assigns'] if x['block'] == 'FC1' and x['net'] == c['net']
                     and x['target'].startswith('Q')), None)
        groups.append({'n': i, 'title': ZONES.get(i, f'Zone {i}'), 'area': ZONES.get(i, f'Zone {i}'), 'auto_run': auto,
                       'manual_run': man, 'aux_auto': cyc, 'aux_man': None, 'lamp': lamp, 'start_horn': res(p.get('AVVISO_AUTOMATICO')),
                       'timer': '', 'block': 'FC1', 'line': c['line'], 'status_byte': None,
                       'alarm_groups': sorted({al['group'] for al in alarms if al['zone'] == i}),
                       'problem_bits': [], 'local_bit': None, 'prod_key': 'wagons', 'standby': res(p.get('STANDBY')),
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
        texts = [sym(res(p.get(k)) or '') for k in ('CL_FWD', 'CL_REV', 'CL_VEL1', 'ALLARME')] + \
                [field_name(res(p.get('SPEED_HZ')) or '')] + [str(v) for v in p.values()]
        mot = next((re.search(r'\b(M\d{3})\b(?!\.\d)', t_) for t_ in texts if re.search(r'\b(M\d{3})\b(?!\.\d)', t_ or '')), None)
        tag = mot.group(1) if mot else f'INV@{addr}'
        speed_out = res(p.get('SPEED_HZ'))
        nm = next((t_ for t_ in texts if t_ and mot and mot.group(1) in t_ and not t_.startswith('ALL.')), sym(fwd or '') if fwd else '')
        nm = re.sub(r'^\d?C(AV|IND|VEL)_?', '', nm).replace(tag, '').strip(' _"')
        drives.append({'tag': tag, 'title': nm, 'name': f'{tag} {nm}'.strip(), 'fc': c['callee_id'], 'kind': 'siemens',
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

    # ------------------------------------------------------------ production (FB190 history = wagons per shift)
    prod_calls = [c for c in m['calls'] if c['callee_id'] == 'FB190' and c['caller'] not in nc]
    counters, plc_c = [], []
    push_per_wagon = [3]
    for c in prod_calls:
        inst = c.get('instance') or ''
        dbn = next((k for k, v in m['dbs'].items() if v['name'] == inst or f'DB{k}' == inst.replace(' ', '')), None)
        pulse = None
        # Imp_conteggio is wired (LAD) – take it from the CALL guard / the instance DB input
        if dbn:
            pulse = f'DB{dbn}.DBX0.0'
            for k_, lab in (('Attuale_turno_1', 'current shift 1'), ('Attuale_turno_2', 'current shift 2'),
                            ('Attuale_turno_3', 'current shift 3'), ('Attuale_giorno', 'today'),
                            ('Precedente_turno_1', 'previous shift 1'), ('Precedente_turno_2', 'previous shift 2'),
                            ('Precedente_turno_3', 'previous shift 3'), ('Precedente_giorno', 'yesterday')):
                f = next((x for x in m['dbs'][dbn]['fields'] if x['name'] == k_ and x.get('offset')), None)
                if f:
                    plc_c.append({'label': f'Wagons {lab} (DB{dbn}.{k_}: wagons×10 + pillars on wagon)', 'addr': f'DB{dbn}.DBW{f["offset"].split(".")[0]}', 'coded': 10})
        # Imp_conteggio is a one-scan pulse (M460.7 "IMP_4MEM_FINE CICLO", the layer bits are reset in the same network):
        # far too short to be seen by polling. Count the increments of the PLC's own day counter instead.
        day = next((p['addr'] for p in plc_c if p['label'].startswith('Wagons today')), None)
        try:
            ppw = int(str(c['params'].get('NR_IMP_x_INC', '3')).strip())
        except ValueError:
            ppw = 3
        push_per_wagon[0] = ppw
        # FB190 (network 11): every push adds NR_PILE_PER_SPINTA = 2 to Attuale_*; when the units digit reaches
        # NR_IMP_x_INC (3 = pillars per wagon) it subtracts 3 and adds INCREMENTO (NR_INCR × 10 = 10).
        # So Attuale_giorno = wagons × 10 + pillars already on the wagon in progress (0..2).
        counters.insert(0, {'key': 'wagons', 'label': 'Kiln wagons (FB190)', 'kind': 'coded', 'part': 'wagons',
                            'addr': day or pulse, 'base': 10, 'per_wagon': ppw, 'line': 'wagon', 'unit': 'wagons',
                            'note': f'DB190.Attuale_giorno = wagons × 10 + pillars on the wagon in progress (FB190 in {c["caller"]}, '
                                    f'{ppw} pillars per wagon, 2 pillars per push)'})
        counters.append({'key': 'pillars', 'label': 'Pillars (FB190)', 'kind': 'coded', 'part': 'pillars',
                         'addr': day or pulse, 'base': 10, 'per_wagon': ppw, 'line': 'wagon', 'unit': 'pillars',
                         'note': 'wagons × 3 + pillars on the wagon in progress'})
        break
    lay = [c for c in m['calls'] if c['callee_id'] == 'FC130' and c['caller'] not in nc]
    for i, c in enumerate(lay, 1):
        cs = c['params'].get('CONT_STRATI')
        plc_c.append({'label': f'Layer counter {i} ({c["caller"]}: {cs})', 'addr': res(cs) or cs})
    production = {'db': 190, 'pillars_per_push': 2, 'pillars_per_wagon': 3, 'wagons_per_count': 1,
                  'plc_pulses_per_count': push_per_wagon[0], 'counters': counters, 'primary': ['wagons'] if counters else [], 'kpi_label': 'Kiln wagons',
                  'recipe_addr': 'DB8.DBW1192', 'formats': {}, 'plc_counters': [p for p in plc_c if p['addr']],
                  'recipe_note': 'active material DB8.DBW1192 (FB8 "CAMBIO MATERIALE")'}
    finding('info', 'Shift production is counted in the PLC (FB190 → DB190)',
            'FB190 keeps wagons per shift (current / previous shift 1-3, today, yesterday) in DB190 with shift start hours '
            'Ora_inizio_turno1..3 (DB190.DBW18/20/22); FB191 keeps a day-by-day history (DB191) and DB350 a monthly one. '
            'The values are coded: every push adds 2 pillars; when 3 pillars are on a wagon the PLC subtracts 3 and adds 10, '
            'so Attuale_giorno = wagons × 10 + pillars already on the wagon in progress (e.g. 41 = 4 wagons + 1 pillar). '
            'BrickMon decodes this for the wagon and pillar counts and to show which pillar of the wagon is being filled.')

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
    finding('warning', 'Hardware configuration incomplete',
            'Only the central rack is known (CPU 1516-3 PN/DP, DI32 I0–3, DI32 I4–7, DQ32 Q0–3). The program uses I/O up to '
            'I141 / Q140 and drives at I/O 3170–3300+, i.e. PROFINET devices that are not in the screenshot. Export '
            '"Tools → Export CAx data" (.aml) or print the network view to get device names / IPs; the PROFINET node alarms '
            '(FB35 → DB400) are named by node number until then.')
    finding('critical', 'Before connecting: PUT/GET and the PLC IP address',
            'CPU 1516-3 PN/DP: enable "Permit access with PUT/GET communication from remote partner" (CPU properties → '
            'Protection & Security → Connection mechanisms) and download; access level must allow read. Connection: '
            'rack 0, slot 1 (S7-1500). Enter the IP of interface X1 (or X2) in config.toml – it is not in the files received.')
    if nc:
        finding('info', 'Uncalled blocks', ', '.join(f'{b} "{blocks[b]["name"]}"' for b in sorted(nc) if b in blocks))

    machine = {
        'machine': {'id': 'B3_DECH', 'name': 'Déchargeur', 'group': 'B3', 'type': 'setting_tia',
                    'description': 'Dryer-car unloading and kiln-car setting: rollers and chains (zone 1), programming belts and '
                                   'paddles (zones 2-3), gripper with lift / travel / head rotation (zone 4), kiln-car '
                                   'movement with rope (zone 5); Siemens inverters, Lika / Kübler encoders.'},
        'plc': {'cpu': 'CPU 1516-3 PN/DP 6ES7 516-3AN01-0AB0 FW V1.8 ("SECCO IDEALBRIQUE")', 'ip': a.ip, 'rack': 0, 'slot': 1,
                'mpi': None, 'watchdog_ms': None, 'step7': 'TIA Portal', 'profibus_baud': None},
        'shifts': {'source': 'PLC FB190: shift start hours DB190.DBW18/20/22', 'starts': ['08:00', '15:00', '22:00']},
        'production': production,
        # pillar tracker: zone 4 gripper layer counter CONT_STRATI (DB40.DBW260) against the recipe NR_MAX_STRATI
        # (DB41 "MATRICE PINZA".RIC, DBW140); M410.3 "4MEM_FINE CICLO" = end of cycle (the push of the 2 pillars)
        'pillars': {'layers': 'DB40.DBW260', 'target': 'DB41.DBW140', 'done': 'M410.3', 'per_unit': 2, 'unit': 'pillar pair',
                    # position on the wagon: units digit of DB190.Attuale_giorno = pillars already on the wagon in progress
                    'wagon_code': {'addr': 'DB190.DBW30', 'base': 10, 'per_wagon': 3},
                    # B12 pillar = 10 layers (site); DB41 RIC.NR_MAX_STRATI start value is 10 as well
                    'default_target': 10, 'expected_layers': 10,
                    # car sensors for the wagon sensor study (core/wagon_sensor.py)
                    'wagon_sensors': [{'addr': 'I5.0', 'name': 'car present at end of line (FB50 KPRES_FINE_LINEA, NC)'}, {'addr': 'I6.4', 'name': 'pusher condition, probably car in place (FC51)'}, {'addr': 'I4.4', 'name': 'car present at start of line (FB50 KPRES_INIZIO_LINEA)'}, {'addr': 'I4.7', 'name': 'car approaching end of line (FB50 KAVVIC_FINE_LINEA)'}, {'addr': 'I4.0', 'name': '5KIND_FUNE – rope tug back end'}, {'addr': 'I4.1', 'name': '5KAVP_FUNE – rope tug forward slow'}, {'addr': 'I4.2', 'name': '5KAV_FUNE – rope tug forward end'}, {'addr': 'Q3.1', 'name': '5LAV_FUNE – rope tug forward command'}, {'addr': 'Q3.2', 'name': '5LIND_FUNE – rope tug back command'}, {'addr': 'I6.0', 'name': '5KAV_SPINTORE – pile pusher forward end'}, {'addr': 'I6.1', 'name': '5KIND_SPINTORE – pile pusher back end'}], 'wagon_stroke': {'back': 'I6.1', 'front': 'I6.0'}},
        'clock': {'plc_dt': 'RD_SYS_T (FB201 Time Tp-Plc → DB201)'},
        'clock_bytes': [0],
        'log_dbs': ['190', '193', '900'],
        'ob_faults': [],
        'scan_time': {},
        'energy': None,
        'power_safety': [x for x in [
            {'addr': by_name.get('BATTERIA'), 'what': 'Battery / UPS OK'},
            {'addr': by_name.get('24V_ELETTROV.'), 'what': '24 V DC electrovalves'},
            {'addr': by_name.get('24V_COMANDI'), 'what': '24 V DC controls'},
            {'addr': by_name.get('24V_PT1'), 'what': '24 V DC panel PT1'},
            {'addr': by_name.get('24V_PT2'), 'what': '24 V DC panel PT2'},
            {'addr': by_name.get('EMERG_GENERALE'), 'what': 'General emergency stop circuit'},
        ] if x['addr']],
        'extra_alarms': [],
        'cycle_counters': {},
        'reset': {'pb': [by_name.get('PRESET PT1'), by_name.get('PRESET PT2')], 'bit': None},
        'alarm_groups': alarm_groups,
        'alarms': alarms,
        'groups': groups,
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
