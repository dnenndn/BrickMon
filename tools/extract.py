"""
Domain extraction: turns model_base.json (generic logic model) into machine.json,
the brick-packing-line specific monitoring model:
  alarms (416 PLC alarms with conditions), operating groups, drives, cylinders,
  encoders, robots, production counters, timers, DP/PN network, energy meter,
  safety/power supervision, I/O list and the curated tag list for logging.

Usage: python extract.py --model ../app/data/model_base.json --out ../app/data/machine.json
"""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--legacy-machine', help='machine.json from an offline export: alarm texts and names')
    a = ap.parse_args()
    legacy_m = json.loads(Path(a.legacy_machine).read_text(encoding='utf-8')) if a.legacy_machine else None
    legacy_alarm = {x['no']: x for x in (legacy_m or {}).get('alarms', [])}
    m = json.loads(Path(a.model).read_text(encoding='utf-8'))
    src = (Path(a.model).parent / 'source.awl.txt').read_text(encoding='utf-8').splitlines()
    S = m['symbols']

    def sym(addr):
        return S.get(addr, {}).get('name', '')

    def cmt(addr):
        return S.get(addr, {}).get('comment', '')

    def clean(t):
        """Readable text: drop runs of lost characters."""
        t = re.sub(r'�+', '…', t or '')
        t = re.sub(r'(…\s*)+', '… ', t).strip()
        return t

    blocks = {b['id']: b for b in m['blocks']}
    assigns_by_target = defaultdict(list)
    for x in m['assigns']:
        assigns_by_target[x['target']].append(x)

    # ------------------------------------------------------------ alarms
    alarm_groups = []
    alarms = []
    for bid, locs in m['alarm_locals'].items():
        b = blocks[bid]
        if not b['name'].startswith('ALR '):
            continue
        mm = re.match(r'ALR (\d+)-(\d+)', b['name'])
        lo, hi = int(mm.group(1)), int(mm.group(2))
        dbd = None
        for ln in src[b['start'] - 1:b['end']]:
            m2 = re.search(r'L\s+DB7\.DBD\s+(\d+)', ln)
            if m2:
                dbd = int(m2.group(1)); break
        if lo == 65:  # FC1003 is named "ALR 64-96" but handles 65-96
            pass
        gi = (dbd - 80) // 4
        title = clean(src[b['start']].replace('TITLE =', '').strip()) if src[b['start']].strip().startswith('TITLE') else ''
        alarm_groups.append({'index': gi, 'first': gi * 32 + 1, 'last': gi * 32 + 32, 'fc': bid, 'title': title,
                             'dbd': dbd, 'problem_bit': f'M{100 + gi}.7', 'new_bit': f'M{100 + gi}.5'})
        seen = set()
        # uploaded programs name the alarm struct TEMPn with fields TEMPn+1..TEMPn+32
        sbase = None
        for ln in src[b['start'] - 1:b['end']]:
            m3 = re.match(r'^\s*TEMP(\d+)\s*:\s*STRUCT', ln)
            if m3:
                sbase = int(m3.group(1)) + 1
                break
        for x in locs:
            tg = x['target']
            mm2 = re.match(r'#ALR\.No(\d+)$', tg)
            if mm2:
                no = int(mm2.group(1))
                idx = no - (gi * 32 + 1)
                if idx < 0 or idx > 31:
                    continue
                byte = dbd + {0: 1, 1: 0, 2: 3, 3: 2}[idx // 8]
                bit = idx % 8
            else:
                mm3 = re.match(r'#TEMP\d+\.TEMP(\d+)$', tg)
                if not mm3 or sbase is None:
                    continue
                pos = int(mm3.group(1)) - sbase
                if pos < 0 or pos > 31:
                    continue
                no = gi * 32 + 1 + {0: 8, 1: 0, 2: 24, 3: 16}[pos // 8] + pos % 8
                byte, bit = dbd + pos // 8, pos % 8
            if no in seen and x['kind'] == '=':
                continue
            seen.add(no)
            expr = x['expr']
            disabled = 'M0.0' in json.dumps(expr) and ('"a": "M0.0"' in json.dumps(expr))
            net = next((n for n in b['networks'] if n['n'] == x['net']), {})
            text = clean(net.get('title') or '')
            text2 = clean(net.get('comment') or '')
            if not text and no in legacy_alarm:
                text, text2 = legacy_alarm[no]['text'], legacy_alarm[no].get('text2', '')
            alarms.append({'no': no, 'group': gi, 'addr': f'DB7.DBX{byte}.{bit}', 'fc': bid, 'net': x['net'],
                           'line': x['line'], 'text': text, 'text2': text2, 'latched': x['kind'] == 'S',
                           'possibly_disabled': disabled, 'expr': expr})
    alarms.sort(key=lambda r: r['no'])

    # ------------------------------------------------------------ operating groups (Auto/Manual FC calls)
    groups = []
    for c in m['calls']:
        if c['callee'] != 'Auto/Manual':
            continue
        p = c['params']
        def res(v):
            r = [x for x in m['assigns'] if x['kind'] == 'CALL_OUT' and x['line'] == c['line'] and x['param'] == v]
            return r[0]['target'] if r else None
        auto = res('Auto_start')
        gnum = len(groups) + 1
        groups.append({'n': gnum, 'title': clean(c['title']), 'auto_run': auto, 'manual_run': res('Manual_start'),
                       'aux_auto': res('Aux_auto'), 'aux_man': res('Aux_man'), 'lamp': res('AutoLamp'),
                       'start_horn': res('Sount_Start'), 'timer': p.get('Xroniko', '').replace(' ', ''),
                       'block': c['caller'], 'line': c['line']})
    # fix ambiguous duplicates using the known byte pattern (101,103,105,107,109,110,111)
    pattern = [101, 103, 105, 107, 109, 110, 111]
    for g, base in zip(groups, pattern):
        for k, bit in (('auto_run', 2), ('manual_run', 3), ('aux_auto', 0), ('aux_man', 1)):
            g[k] = f'M{base}.{bit}'
        g['status_byte'] = f'MB{base}'
    # areas (from symbol comments, French) and alarm group mapping
    area_names = {1: 'Bench 1 – infeed up to magazine', 2: 'Bench 1 – magazine and after',
                  3: 'Bench 2 – infeed up to magazine', 4: 'Bench 2 – magazine and after',
                  5: 'Roller shutter (taparella) bench 1', 6: 'Roller shutter (taparella) bench 2',
                  7: 'Doubling gripper / pallet / shutter'}
    group_alarm_idx = {1: [1, 2], 2: [3, 4], 3: [5, 6], 4: [7, 8], 5: [9], 6: [10], 7: [11, 12]}
    for g in groups[:7]:
        g['area'] = area_names.get(g['n'], g['title'])
        g['alarm_groups'] = group_alarm_idx.get(g['n'], [])
        g['line'] = 1 if g['n'] in (1, 2, 5) else 2 if g['n'] in (3, 4, 6) else 0
    for ag in alarm_groups:
        ag['area'] = 'General / power / robots / network' if ag['index'] == 0 else next(
            (g['area'] for g in groups if ag['index'] in g.get('alarm_groups', [])), '')

    # ------------------------------------------------------------ drives
    drives = []
    dp_by_in = {}
    for s in m['hardware']['dp_slaves']:
        for mod in s['modules']:
            if mod['io'].get('in'):
                dp_by_in[mod['io']['in'][0]] = s['dp_address']
    for c in m['calls']:
        if not (c['callee'].startswith('Danfoss') or c['callee'].startswith('PPO6') or c['callee'].startswith('DANF')
                or c['callee'] in ('DP', 'FC 80')):
            continue
        p = c['params']
        addr = p.get('Address')
        try:
            addr = int(addr)
        except (TypeError, ValueError):
            continue
        onoff = p.get('ON_OFF', '')
        mb = re.search(r'M\s*(\d+)\.\d', onoff)
        cmd_byte = int(mb.group(1)) if mb else None
        def out_addr(param):
            r = [x for x in m['assigns'] if x['kind'] == 'CALL_OUT' and x['line'] == c['line'] and x['param'] == param]
            return r[0]['target'] if r else None
        title = clean(c['title'])
        tag = re.match(r'(\d?U\d+)', title) or re.match(r'(\d?U\d+)', sym(out_addr('Drive_runing') or ''))
        dp = dp_by_in.get(addr)
        disabled = False
        gj = json.dumps(c['guard']) if c['guard'] else ''
        if '"v": 0' in gj or (gj.startswith('{"t": "bit", "a": "M0.0"')):
            disabled = True
        if c['callee'] == 'FC 80' and not tag:
            title = title or f'ACDP01 drive (status byte IB{p.get("Address_STATUS")})'
        vals = {}
        if c['callee'] in ('FC 80', 'DP'):
            for x in m['assigns']:
                if x['kind'] == 'CALL_OUT' and x['line'] == c['line']:
                    vals[x['param']] = x['target']
        drives.append({'tag': tag.group(1) if tag else f'DRV@{addr}', 'title': title, 'fc': c['callee'],
                       'kind': 'acdp' if c['callee'] in ('FC 80', 'DP') else 'danfoss', 'values': vals,
                       'pi': addr, 'pq': addr, 'cmd_byte': cmd_byte, 'run_bit': out_addr('Drive_runing'),
                       'fault_bit': out_addr('Fault_active'), 'dp_address': dp,
                       'dp_missing_bit': f'M{700 + (dp - 1) // 8}.{(dp - 1) % 8}' if dp else None,
                       'dp_error_bit': f'M{710 + (dp - 1) // 8}.{(dp - 1) % 8}' if dp else None,
                       'caller': c['caller'], 'line': c['line'], 'maybe_disabled': disabled,
                       'cmd': {'fwd': f'M{cmd_byte}.1', 'rev': f'M{cmd_byte}.2', 'sp2': f'M{cmd_byte}.4',
                               'sp3': f'M{cmd_byte}.5', 'sp4': f'M{cmd_byte}.6'} if cmd_byte else {}})
    # dedupe by PI address (some drives are called from 2 places)
    seen = {}
    for d in drives:
        if d['pi'] in seen:
            seen[d['pi']].setdefault('also_called_from', []).append(d['caller'])
        else:
            seen[d['pi']] = d
    drives = sorted(seen.values(), key=lambda d: d['pi'])
    # inputs that exist in the hardware configuration (rack, DP, PN)
    hw_in = []
    for mod in m['hardware']['rack']:
        if mod['io'].get('in'):
            hw_in.append(tuple(mod['io']['in']))
    for sl in m['hardware']['dp_slaves']:
        for mod in sl['modules']:
            if mod['io'].get('in'):
                hw_in.append(tuple(mod['io']['in']))
    for dev in m['hardware']['profinet']:
        for mod in dev['modules']:
            if mod['io'].get('in') and mod['io']['in'][1]:
                hw_in.append(tuple(mod['io']['in']))

    def in_hw(byte):
        return any(s0 <= byte < s0 + n for s0, n in hw_in)
    for d in drives:
        if d['dp_address'] is None or not in_hw(d['pi']):
            d['not_in_hw'] = True
            d['maybe_disabled'] = True
            d['reason'] = f'PIW{d["pi"]} is not in the current hardware configuration'
    for d in drives:
        d['name'] = clean(cmt(d['run_bit'] or '') or d['title'])

    # ------------------------------------------------------------ cylinders (reed-switch feedback supervision)
    fb = next((b for b in m['blocks'] if b['name'] == 'FeedBack Reed switch'), None)
    cylinders = []
    if fb:
        locs = []
        # re-parse that FC's local assignments from model (they are not in assigns -> rebuild from source)
        cur_title = ''
        rows = {}
        for i in range(fb['start'], fb['end']):
            ln = src[i - 1]
            t = re.match(r'^TITLE =(.*)', ln.strip())
            if t:
                cur_title = clean(t.group(1))
            mm = re.match(r'^\s*(U|UN)\s+(.*?);\s*$', ln.split('//')[0] + ';') if False else None
        # straightforward: pair (instruction line, '= #X[i]') sequentially
        prev = None
        cur_title = ''
        for i in range(fb['start'], fb['end']):
            raw = src[i - 1]
            s = raw.split('//')[0].strip().rstrip(';').strip()
            t = re.match(r'^TITLE =(.*)', raw.strip())
            if t:
                cur_title = clean(t.group(1)); continue
            mu = re.match(r'^(UN|U)\s+(".*")$', s)
            if mu:
                prev = (mu.group(1) == 'UN', mu.group(2).strip('"'))
                continue
            ma = re.match(r'^=\s+#(Q_UP|I_UP|Q_DN|I_DN|TEMP[0-3])\[(\d+)\]$', s)
            if ma and prev:
                k, idx = ma.group(1), int(ma.group(2))
                k = {'TEMP0': 'Q_UP', 'TEMP1': 'I_UP', 'TEMP2': 'Q_DN', 'TEMP3': 'I_DN'}.get(k, k)
                addr_list = m['symbols']
                name = prev[1]
                cands = [ad for ad, r in addr_list.items() if r['name'] == name]
                rows.setdefault(idx, {'index': idx, 'title': cur_title})[k] = {'addr': cands[0] if cands else None,
                                                                              'alt': cands[1:], 'neg': prev[0],
                                                                              'name': clean(name)}
                prev = None
        for idx in sorted(rows):
            r = rows[idx]
            r['err_up'] = f'M{500 + idx // 8}.{idx % 8}'
            r['err_dn'] = f'M{510 + idx // 8}.{idx % 8}'
            r['sp_word'] = f'DB77.DBW{2 * idx}'
            r['cnt_word'] = f'DB77.DBW{128 + 2 * idx}'
            init = next((f['init'] for f in m['dbs']['77']['fields'] if f['path'] == f'SP_{idx}'), None)
            r['timeout_s'] = (int(init) / 10.0) if init and init.lstrip('-').isdigit() else None
            if idx == 2:
                r['timeout_s'] = 5.0  # forced to 50 every scan at end of FC77
            q = r.get('Q_UP', {}).get('addr')
            r['name'] = clean(cmt(r.get('Q_UP', {}).get('addr') or '') or r.get('Q_UP', {}).get('name', '')) or r['title']
            r['bench'] = 1 if idx < 19 else 2
            cylinders.append(r)

    # ------------------------------------------------------------ encoders
    encoders = []
    for c in m['calls']:
        if c['callee'] != 'Encoder_Profibus':
            continue
        p = c['params']
        def rs(v):
            v = (v or '').strip()
            if v.startswith('"'):
                n = v.strip('"')
                cands = [ad for ad, r in S.items() if r['name'] == n]
                return cands[0] if cands else v
            return v.replace(' ', '')
        encoders.append({'name': clean(p.get('Encoder', '').strip('"')), 'value': rs(p.get('Encoder')),
                         'piw': rs(p.get('PIW')), 'pulses': p.get('Pulses'), 'max': p.get('Enc_max'),
                         'min': p.get('Enc_min'), 'alarm_stop': rs(p.get('Alarm_enc_stop')),
                         'alarm_max': rs(p.get('Alarm_enc_max')), 'alarm_min': rs(p.get('Alarm_enc_min')),
                         'block': c['caller'], 'line': c['line']})
    for e in encoders:
        mm = re.search(r'(\d+)$', e.get('piw') or '')
        if mm and not in_hw(int(mm.group(1))):
            e['not_in_hw'] = True
    # value words without call (symbol table)
    for ad in ('MW200', 'MW202', 'MW204', 'MW206', 'MW208', 'MW210', 'MW212', 'MW214', 'MW216'):
        if not any(e['value'] == ad for e in encoders):
            encoders.append({'name': clean(sym(ad)), 'value': ad, 'piw': None})

    # ------------------------------------------------------------ robots
    robots = []
    for i, (title, base_cw, base_sw, dp, kind) in enumerate([
            ('R1 wagon-unloading robot bench 1', 804, 800, 60, 'wagon'),
            ('R2 wagon-unloading robot bench 2', 814, 810, 61, 'wagon'),
            ('R3 pallet robot bench 1', 824, 820, 62, 'pallet'),
            ('R4 pallet robot bench 2', 834, 830, 63, 'pallet')], 1):
        sig = {}
        for ad, r in S.items():
            if r['name'].startswith(f'R{i} '):
                sig[ad] = clean(r['name']) + (' – ' + clean(r['comment']) if r['comment'] else '')
        hw_dp = {sl['dp_address'] for sl in m['hardware']['dp_slaves']}
        robots.append({'n': i, 'name': title, 'kind': kind, 'active': dp in hw_dp,
                       'note': '' if dp in hw_dp else f'DP slave {dp} is not in the hardware config and its FC is not called '
                                                      '(wagon unloading now done by the 6-head gripper) – not monitored',
                       'fault': f'M{base_sw}.5', 'running': f'M{base_sw}.2',
                       'paused': f'M{base_sw}.3', 'held': f'M{base_sw}.4', 'ready': f'M{base_sw}.1',
                       'cmd_enabled': f'M{base_sw}.0', 'in_main': f'M{base_sw + 1}.6',
                       'dp_address': dp, 'dp_missing_bit': f'M{700 + (dp - 1) // 8}.{(dp - 1) % 8}',
                       'dp_error_bit': f'M{710 + (dp - 1) // 8}.{(dp - 1) % 8}',
                       'data_db': 29 + i, 'signals': sig})

    # ------------------------------------------------------------ timers
    timers = []
    for t, lst in assigns_by_target.items():
        if not re.match(r'^T\d+$', t):
            continue
        for x in lst:
            if x['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                timers.append({'timer': t, 'type': x['kind'], 'preset': x.get('preset'), 'block': x['block'],
                               'net': x['net'], 'title': clean(x.get('title', '')), 'name': clean(sym(t)),
                               'comment': clean(cmt(t))})
    timers.sort(key=lambda r: int(r['timer'][1:]))

    # ------------------------------------------------------------ DP / PN network
    dp_slaves = []
    for s in m['hardware']['dp_slaves']:
        n = s['dp_address']
        dp_slaves.append({'dp': n, 'name': clean(s['name']), 'order_no': s['order_no'],
                          'missing_bit': f'M{700 + (n - 1) // 8}.{(n - 1) % 8}',
                          'error_bit': f'M{710 + (n - 1) // 8}.{(n - 1) % 8}',
                          'symbol_comment': clean(cmt(f'M{700 + (n - 1) // 8}.{(n - 1) % 8}'))})
    sym_only = []
    hw_set = {s['dp'] for s in dp_slaves}
    for n in range(1, 65):
        c_ = cmt(f'M{700 + (n - 1) // 8}.{(n - 1) % 8}')
        if n not in hw_set and c_ and clean(c_) not in ('…',):
            sym_only.append({'dp': n, 'symbol_comment': clean(c_)})

    # ------------------------------------------------------------ I/O list
    io = []
    for ad, r in S.items():
        if re.match(r'^(I|Q)\d+\.\d$', ad):
            io.append({'addr': ad, 'name': clean(r['name']), 'comment': clean(r['comment']),
                       'spare': 'LIBRE' in r['comment'].upper()})
    io.sort(key=lambda r: (r['addr'][0], float(r['addr'][1:])))

    # ------------------------------------------------------------ fixed facts from the program
    machine = {
        'plc': {'cpu': 'CPU 315-2 PN/DP 6ES7 315-2EH14-0AB0 FW V3.2', 'ip': m['hardware']['header'].get('cpu_ip'),
                'rack': 0, 'slot': 2, 'step7': m['hardware']['header'].get('STEP7_VERSION')},
        'shifts': {'source': 'FC110 "Paragogoi": counters roll over when DB7.DBB147 (hour, BCD) = 05h, 13h, 21h',
                   'starts': ['05:00', '13:00', '21:00']},
        'production': {
            'db': 8,
            'wagons_total': 'DB8.DBD2', 'pallets_l1_total': 'DB8.DBD6', 'pallets_l2_total': 'DB8.DBD10',
            'wagon_edge': 'M17.0',
            'wagon_note': 'DB8.DBD2 is only incremented from FC2/FC12 (wagon robots) which are no longer called: the '
                          'monitor counts wagons on the rising edge of M17.0 "VAGON IN POSITION" (FC37) instead.',
            'wagon_third': 'DB8.DBW0',
            'wagon_pulse': {'expr': 'M23.0 AND M23.1 rising edge (both wagon robots report wagon empty)',
                            'bits': ['M23.0', 'M23.1']},
            'pallet_l1_pulse': {'bit': 'M23.5', 'expr': 'pallet robot R3 DO_23 Palet_ready rising edge'},
            'pallet_l2_pulse': {'bit': 'M23.7', 'expr': 'pallet robot R4 DO_23 Palet_ready rising edge'},
            'reset_wagons': 'M320.4', 'reset_pallets_l1': 'M320.5', 'reset_pallets_l2': 'M320.6',
            'shift_counters': {
                'wagon_actual': 'DB8.DBW108', 'wagon_shift': ['DB8.DBW110', 'DB8.DBW112', 'DB8.DBW114'],
                'l1_actual': 'DB8.DBW116', 'l1_shift': ['DB8.DBW118', 'DB8.DBW120', 'DB8.DBW122'],
                'l2_actual': 'DB8.DBW124', 'l2_shift': ['DB8.DBW126', 'DB8.DBW128', 'DB8.DBW130']},
            'ok_wagon': 'DB8.DBX106.1', 'ok_pack_l1': 'DB8.DBX106.2', 'ok_pack_l2': 'DB8.DBX106.3',
            'recipe_db_common': 'MW256', 'recipe_db_l1': 'MW400', 'recipe_db_l2': 'MW402',
            'material_diff_l1_l2': 'M273.1',
            'formats': {str(n): clean(m['dbs'][str(n)]['name']) for n in range(101, 113) if str(n) in m['dbs']},
        },
        'clock': {'plc_dt': 'DB7.DBX144.0 (DATE_AND_TIME, BCD)', 'hour_byte': 'DB7.DBB147'},
        'scan_time': {'last': 'DB7.DBW172', 'min': 'DB7.DBW174', 'max': 'DB7.DBW176',
                      'note': 'OB1 writes beyond the declared length of DB7 (162 bytes) – verify online length'},
        'energy': {'db': 1, 'fields': {'U12': 'DB1.DBD2', 'U23': 'DB1.DBD6', 'U31': 'DB1.DBD10', 'I1': 'DB1.DBD14',
                                        'I2': 'DB1.DBD18', 'I3': 'DB1.DBD22', 'P': 'DB1.DBD26'},
                   'note': 'Copied every scan from ID552..ID579 in FC100. In this HW config those addresses belong '
                           'to DP slave 23 (ACDP01) – values are validated before use.'},
        'power_safety': [
            {'addr': 'I1.3', 'what': '24 V DC PLC + field supply OK (5F13)'},
            {'addr': 'I1.4', 'what': '24 V DC output cards supply OK'},
            {'addr': 'I1.5', 'what': '24 V DC valve supply OK'},
            {'addr': 'I1.6', 'what': '24 V DC encoder supply OK (4F13)'},
            {'addr': 'I1.7', 'what': '220 V AC relay supply OK (1F12)'},
            {'addr': 'I2.0', 'what': '220 V AC field supply OK (2F12)'},
            {'addr': 'I2.1', 'what': 'Phase sequence / asymmetry relay OK'},
            {'addr': 'M10.3', 'what': 'Power OK summary (all supplies + DP slave 4)'},
            {'addr': 'I0.0', 'what': 'Safety curtain full-wagon side'}, {'addr': 'I0.1', 'what': 'Safety curtain empty-wagon side'},
            {'addr': 'I0.2', 'what': 'Safety module 1 – wagon unloading robot area'},
            {'addr': 'I0.3', 'what': 'Safety module 2 – bench 1 region'}, {'addr': 'I0.4', 'what': 'Safety module 3 – bench 1 region'},
            {'addr': 'I0.5', 'what': 'Safety module 4 – bench 2 region'}, {'addr': 'I0.6', 'what': 'Safety module 5 – bench 2 region'},
            {'addr': 'I0.7', 'what': 'Safety module 6 – pallet robot + shutter bench 1'},
            {'addr': 'I1.0', 'what': 'Safety module 7 – pallet robot + shutter bench 2'},
            {'addr': 'I1.1', 'what': 'Safety module 8 – doubling gripper + shutter'},
            {'addr': 'I1.2', 'what': 'Safety module 9 – pallet robot'},
        ],
        'gripper6t': {'fc': 'FC190', 'aut_man_sel': ['I6.2', 'I6.3'], 'stop': 'I6.1', 'start': 'I6.0',
                      'lamp_auto': 'Q21.5', 'lamp_alarm': 'Q21.6',
                      'alarms': [ad for ad in S if re.match(r'^M61[012]\.\d$', ad)],
                      'encoders': {'lift': 'DB15 (FB3 instance) from IB105', 'travel': 'DB16 (FB3 instance)'}},
        'alarm_groups': sorted(alarm_groups, key=lambda g: g['index']),
        'alarms': alarms,
        'groups': groups,
        'drives': drives,
        'cylinders': cylinders,
        'encoders': encoders,
        'robots': robots,
        'timers': timers,
        'network': {'profibus': dp_slaves, 'profibus_symbol_only': sym_only, 'profinet': m['hardware']['profinet'],
                    'baud': m['hardware']['header'].get('profibus_baud')},
        'io': io,
        'not_called_blocks': m.get('not_called', []),
        'counts': {'alarms': len(alarms), 'drives': len(drives), 'cylinders': len(cylinders),
                   'timers': len(timers), 'io': len(io)},
    }
    # ---------------------------------------------------------- generic keys (multi-machine engine)
    machine['machine'] = {'id': 'SABO', 'name': 'SABO – packing line', 'group': 'SABO', 'type': 'packing',
                          'description': 'Kiln wagon unloading (6-head gripper) → 2 benches → magazines → '
                                         'roller shutters → 2 pallet robots → pallets L1 / L2.'}
    machine['clock_bytes'] = [50, 51, 52, 230]
    machine['log_dbs'] = ['7', '8', '900']
    machine['ob_faults'] = [['OB82 I/O point', 'M255.0'], ['OB86 rack', 'M255.1'], ['OB87 comm', 'M255.2'], ['DP fault (any)', 'M255.7']]
    for ag in machine['alarm_groups']:
        ag['prefix'] = 'DB7.DBX'
        ag['byte0'] = ag['dbd']
    for g in machine['groups']:
        g['problem_bits'] = [f'M{100 + i}.7' for i in g.get('alarm_groups', [])]
        g['prod_key'] = {1: 'pallets_l1', 2: 'pallets_l2'}.get(g.get('line'), 'wagons')
    P = machine['production']
    P_FC = 'FC110'
    P['counters'] = [
        {'key': 'wagons', 'label': 'Kiln wagons', 'kind': 'edge', 'addr': 'M17.0', 'line': 'wagon',
         'recipe': 'MW256', 'alt_total': 'DB8.DBD2'},
        {'key': 'pallets_l1', 'label': 'Pallets line 1', 'kind': 'total', 'addr': 'DB8.DBD6', 'line': 'L1', 'recipe': 'MW400'},
        {'key': 'pallets_l2', 'label': 'Pallets line 2', 'kind': 'total', 'addr': 'DB8.DBD10', 'line': 'L2', 'recipe': 'MW402'},
    ]
    P['primary'] = ['pallets_l1', 'pallets_l2']
    P['kpi_label'] = 'Pallets'
    P['recipe_addr'] = 'MW256'
    # PLC shift counters (FC110): the words incremented by '+1' (other than DBW0 = wagon third), in network order
    inc = sorted({(x['net'], x['target']) for x in m['assigns'] if x['block'] == P_FC and x['kind'] == 'T'
                  and re.match(r'^DB8\.DBW\d+$', x['target']) and x['target'] != 'DB8.DBW0'
                  and str(x.get('src', '')).startswith('(' + x['target'] + '+1')})
    acts = [t for _, t in inc]
    if len(acts) == 3:
        def sh(t):
            b = int(t.split('DBW')[1])
            return [f'DB8.DBW{b + 2 * k}' for k in (1, 2, 3)]
        P['shift_counters'] = {'wagon_actual': acts[0], 'wagon_shift': sh(acts[0]), 'l1_actual': acts[1],
                               'l1_shift': sh(acts[1]), 'l2_actual': acts[2], 'l2_shift': sh(acts[2])}
        for k in ('ok_wagon', 'ok_pack_l1', 'ok_pack_l2'):
            okb = P.get(k)
            if okb and any(okb.startswith(f'DB8.DBX{int(a.split("DBW")[1]) + d}.') for a in acts for d in (0, 1, 2, 3, 4, 5, 6, 7)):
                P.pop(k)   # legacy bit address now overlaps a counter word
    sc = P['shift_counters']
    P['plc_counters'] = [{'label': f'Wagons this shift ({sc["wagon_actual"]})', 'addr': sc['wagon_actual']},
                         {'label': f'Pallets L1 this shift ({sc["l1_actual"]})', 'addr': sc['l1_actual']},
                         {'label': f'Pallets L2 this shift ({sc["l2_actual"]})', 'addr': sc['l2_actual']},
                         {'label': 'Pallets L1 total (DB8.DBD6)', 'addr': 'DB8.DBD6'},
                         {'label': 'Pallets L2 total (DB8.DBD10)', 'addr': 'DB8.DBD10'},
                         {'label': 'Format common (MW256)', 'addr': 'MW256', 'format': True},
                         {'label': 'Format line 1 (MW400)', 'addr': 'MW400', 'format': True},
                         {'label': 'Format line 2 (MW402)', 'addr': 'MW402', 'format': True}]
    machine['extra_alarms'] = [{'key': f'G6T{ad}', 'addr': ad, 'text': '6-head gripper: ' + (clean(cmt(ad)) or clean(sym(ad))),
                                'area': 'Doubling gripper', 'severity': 'critical'} for ad in machine['gripper6t']['alarms']]
    machine['cycle_counters'] = {'gripper6t_to_wagon': 'M660.2', 'gripper6t_to_bench1': 'M660.0', 'gripper6t_to_bench2': 'M660.1'}
    for r, cb in zip(machine['robots'], ('M802.0', 'M812.0', 'M822.4', 'M832.4')):
        r['cycle_bit'] = cb
    for c in machine['cylinders']:
        c['area'] = f'Bench {c["bench"]}'
    machine['findings'] = [
        {'sev': 'warning', 'title': 'Wagon counter DB8.DBD2 is dead',
         'detail': 'Only incremented from FC2/FC12 (wagon robots R1/R2) which are no longer called; BrickMon counts '
                   'wagons on the rising edge of M17.0 "wagon in position".'},
        {'sev': 'info', 'title': f'{len(machine["not_called_blocks"])} blocks not called',
         'detail': ', '.join(machine['not_called_blocks'])},
        {'sev': 'warning', 'title': 'Energy meter address conflict', 'detail': machine['energy']['note']},
        {'sev': 'warning', 'title': 'Scan-time words beyond DB7 length', 'detail': machine['scan_time']['note']},
        {'sev': 'warning', 'title': 'PLC shift counters moved in DB8',
         'detail': 'In the program running in the CPU, FC110 keeps the shift counters in DB8.DBW96..DBW118 '
                   '(wagons 96/98/100/102, line 1 104..110, line 2 112..118). The offline export used DBW108..DBW130, '
                   'which no longer exist (DB8 is 120 bytes). BrickMon uses the new addresses.'},
        {'sev': 'info', 'title': 'Empty error OBs', 'detail': 'OB121/OB122 are empty: programming / access errors are '
                                                               'swallowed without any indication.'},
        {'sev': 'info', 'title': 'Disabled alarms',
         'detail': 'Alarms ANDed with M0.0: ' + ', '.join(str(a_['no']) for a_ in machine['alarms'] if a_['possibly_disabled'])},
    ]
    # step/sequence memory bits: M bytes written by S/R in sequence FCs (useful for "where is the sequence stuck")
    seq = defaultdict(lambda: {'set': 0, 'reset': 0, 'blocks': set()})
    for x in m['assigns']:
        if x.get('dead'):
            continue
        if x['kind'] in ('S', 'R') and re.match(r'^M\d+\.\d$', x['target']):
            k = x['target']
            seq[k]['set' if x['kind'] == 'S' else 'reset'] += 1
            seq[k]['blocks'].add(x['block'])
    machine['sequence_bits'] = sorted([{'addr': k, 'name': clean(sym(k)), 'comment': clean(cmt(k)),
                                        'blocks': sorted(v['blocks'])} for k, v in seq.items()
                                       if v['set'] and v['reset']], key=lambda r: (int(r['addr'][1:].split('.')[0]), r['addr']))
    Path(a.out).write_text(json.dumps(machine, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(machine['counts']), 'groups', len(groups), 'robots', len(robots), 'encoders', len(encoders),
          'seq_bits', len(machine['sequence_bits']), 'alarm_groups', len(alarm_groups))


if __name__ == '__main__':
    main()
