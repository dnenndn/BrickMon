"""
Domain extraction for machine B2 – brick SETTING line (entrance rollers -> long / short
programming benches -> 2 loading robots -> full wagon -> hydraulic pusher -> kiln).

Input: model_base.json built by build_model.py from the CPU-uploaded AWL + symbol table
(no hardware .cfg was supplied: I/O and PROFIBUS topology come from the symbol table).

Output: machine.json with the same schema as machine B1 (+ the generic keys used by the
multi-machine engine: clock_bytes, alarm_groups[].prefix/byte0, production.counters,
groups[].problem_bits, extra_alarms, cycle_counters, findings).

Usage: python extract_b2.py --model ../app/machines/B2/model_base.json --out ../app/machines/B2/machine.json
"""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path


def clean(t):
    t = re.sub(r'�+', '…', t or '')
    t = re.sub(r'(…\s*)+', '… ', t).strip()
    return t


def readable(t):
    """True when a lost-character text still carries information."""
    c = clean(t)
    return bool(c) and len(re.sub(r'[…\s\d\W]', '', c)) >= 4


def bypasses(m, src):
    """'O "ON"' forcing in reachable code: returns [(block id, block name, network, bypassed operand)]."""
    byname = {}
    for a_, r in m['symbols'].items():
        byname.setdefault(r['name'], a_)
    nc = set(m.get('not_called', []))
    out = []
    for b in m['blocks']:
        if b['id'] in nc or b['kind'] == 'DATA_BLOCK':
            continue
        for i in range(b['start'] - 1, min(b['end'], len(src))):
            if not re.match(r'^\s*O\s+"ON"', src[i]):
                continue
            for j in range(i - 1, max(i - 4, b['start'] - 1), -1):
                mm = re.match(r'^\s*(U|UN|O|ON)\s+("([^"]+)"|([EAM])\s+(\d+\.\d))', src[j])
                if mm:
                    ad = byname.get(mm.group(3)) if mm.group(3) else \
                        {'E': 'I', 'A': 'Q', 'M': 'M'}[mm.group(4)] + mm.group(5)
                    net = max([n['n'] for n in b['networks'] if n['line'] <= i + 1] or [0])
                    if ad:
                        out.append((b['id'], b['name'], net, ad))
                    break
    return out


def timer_presets(m):
    return {(x['target'], x['block']): x.get('preset') for x in m['assigns']
            if re.match(r'^T\d+$', x['target']) and x['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS') and not x.get('dead')}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--ip', default='')
    ap.add_argument('--cfg', help='the hardware config export (.cfg) – CPU parameters (MPI address, watchdog ...)')
    ap.add_argument('--prev', help='model_base.json of the previous program version: report what changed')
    a = ap.parse_args()
    m = json.loads(Path(a.model).read_text(encoding='utf-8'))
    S = m['symbols']
    src = (Path(a.model).parent / 'source.awl.txt').read_text(encoding='utf-8').splitlines()
    by_name = defaultdict(list)
    for ad, r in S.items():
        by_name[r['name']].append(ad)

    def sym(ad):
        return S.get(ad, {}).get('name', '')

    def cmt(ad):
        return S.get(ad, {}).get('comment', '')

    def label(ad):
        c, n = cmt(ad), sym(ad)
        if readable(c):
            return clean(c)
        if readable(n):
            return clean(n)
        return ad

    W = defaultdict(list)
    for x in m['assigns']:
        W[x['target']].append(x)
    blocks = {b['id']: b for b in m['blocks']}
    nc_all = set(m.get('not_called', []))
    findings = []

    def finding(sev, title, detail):
        findings.append({'sev': sev, 'title': title, 'detail': detail})

    # ------------------------------------------------------------ alarm groups (MD400.. 16 x 32 bits)
    group_area = {0: 'General / power / safety / network', 1: 'Entrance rollers', 2: 'Long bench (A)',
                  3: 'Long bench (B)', 4: 'Short bench (A)', 5: 'Short bench (B)', 6: 'Free (193-224)',
                  7: 'Robot long bench', 8: 'Robot short bench'}
    alarm_fc = {}
    for b in m['blocks']:
        mm = re.match(r'^(\d+)\s*-+\s*(\d+)', b['name'])
        if mm and b['id'].startswith('FC10'):
            lo, hi = int(mm.group(1)), int(mm.group(2))
            for gi in range((lo - 1) // 32, (hi - 1) // 32 + 1):
                alarm_fc[gi] = b['id']
    alarm_groups = []
    for gi in range(9):
        pb = f'M{492 + gi // 8}.{gi % 8}'
        nb = f'M{490 + gi // 8}.{gi % 8}'
        alarm_groups.append({'index': gi, 'first': gi * 32 + 1, 'last': gi * 32 + 32, 'fc': alarm_fc.get(gi, ''),
                             'title': '', 'prefix': 'M', 'byte0': 400 + 4 * gi, 'dword': f'MD{400 + 4 * gi}',
                             'problem_bit': pb if W.get(pb) else None, 'new_bit': nb if W.get(nb) else None,
                             'area': group_area.get(gi, '')})
    if not W.get('M492.0'):
        finding('warning', 'Group 1-32 alarm summary not computed',
                'FC1 "ALARMS": the network that compares 1\'DW_ALARM (MD400) with DB17.DBD50 and sets '
                '"PRESENCE_ALARM_1_32" (M492.0) / "new alarm 1-32" (M490.0) is commented out. General alarms '
                '(power supplies, safety modules, PROFIBUS stations) therefore never drive the MW490/MW492 '
                'summary – the horn / alarm lamp logic in FC1 ignores them. The monitor evaluates the bits directly.')
    rst = [x for x in m['assigns'] if x['target'] == 'MD412' and x['kind'] == 'T']
    if not rst:
        finding('info', 'RESET does not clear 4\'DW_ALARM (alarms 97-128)',
                'FC1 last network: the transfer of 0 to "4\'DW_ALARM" (MD412) is commented out. All alarms '
                '97-127 are non-latched (=) so this has no effect today, but any future latched alarm in '
                'that range could never be reset.')

    # ------------------------------------------------------------ alarms (ALARM_n symbols)
    alarms = []
    disabled = []
    for ad, r in S.items():
        mm = re.match(r'^ALARM_(\d+)$', r['name'])
        if not mm:
            continue
        no = int(mm.group(1))
        ws = [x for x in W.get(ad, []) if x['kind'] in ('S', '=') and not x.get('dead')]
        if not ws:
            continue
        x = ws[0]
        ej = json.dumps(x['expr'])
        # "OFF" (M1.1) is always 0 – an AND with it disables the alarm
        e = x['expr']
        dis = (e.get('t') == 'bit' and e.get('a') == 'M1.1') or \
              (e.get('t') == 'and' and any(c == {'t': 'bit', 'a': 'M1.1'} for c in e.get('c', [])))
        gi = (no - 1) // 32
        text = clean(r['comment']) if readable(r['comment']) else ''
        if not text:
            # derive from the condition operand comments
            lf = re.findall(r'"a": "([^"]+)"', ej)
            for l_ in lf:
                if l_ not in ('M1.1', 'M1.2') and readable(cmt(l_)):
                    text = clean(cmt(l_))
                    break
        if dis:
            disabled.append(no)
        alarms.append({'no': no, 'group': gi, 'addr': ad, 'fc': x['block'], 'net': x['net'], 'line': x['line'],
                       'text': text or f'Alarm {no}', 'text2': clean(r['comment']) if text != clean(r['comment']) else '',
                       'latched': x['kind'] == 'S', 'possibly_disabled': dis, 'expr': e})
    alarms.sort(key=lambda r: r['no'])
    # texts whose Greek part was lost: rebuilt from the condition and the neighbouring alarms
    fix = {2: 'Check 24 V DC supply PLC output cards (I2.1)', 3: 'Check 24 V DC supply electrovalves (I2.2)',
           13: 'Safety photo-sensor module robot loading INPUT area in alarm (I0.4)',
           14: 'Safety photo-sensor module robot loading OUTPUT area in alarm (I0.6)',
           16: 'Central safety module loading robots not OK (I1.0)',
           17: "Key isolation 1' area entrance rollers open (I20.0)", 18: "Key isolation 2' area long bench open (I20.1)",
           19: "Key isolation 3' area short bench open (I20.2)", 20: "Key isolation 4' area loading robots open (I20.4)",
           21: 'Communication with kiln PLC lost (MPI life bit M204.0, T232)', 22: 'Alarm 22 (T233 AND NOT T233 – can never be true)',
           33: 'Absence inverter 1U101 1st entrance rollers', 34: 'Absence inverter 1U102 2nd entrance rollers',
           35: 'Absence inverter 1U103 entrance rollers short bench', 36: 'Absence inverter 1U104 middle rollers',
           37: 'Absence inverter 1U105 entrance rollers long bench',
           82: 'Fault inverter servo-pusher long bench (M290.0)', 83: 'Servo pusher long bench – limit forward (M290.2)',
           84: 'Servo pusher long bench – limit backward (M290.3)', 85: 'Fault servo conveyor long bench (M292.0)',
           86: 'Minimum value encoder servo conveyor long bench', 87: 'Maximum value encoder servo conveyor long bench',
           88: 'Encoder rotation ribaltina long bench (M113.0)', 89: 'Thermal cooling fan ribaltina long bench (I3.1)',
           90: 'Thermal cooling fan pusher long bench (I3.2)', 91: 'Thermal cooling fan conveyor long bench (I3.3)',
           259: 'Line gripper lift encoder fault – jump / out of range / position (FB1 DB4011, M890.1-3)',
           260: 'Line gripper travel encoder fault – stuck / jump / range / position (FB1 DB4410, M891.0-3)'}
    # alarms whose condition was rewired to another signal: name them after what they really watch
    for al in alarms:
        ej_ = json.dumps(al['expr'])
        if '"a": "I1.3"' in ej_ and re.search(r'1U10[1-5]', al['text'].upper()):
            fix.setdefault(al['no'], f'Thermal hydraulic pusher under robots (I1.3) – PLC text still says "{al["text"]}"')
    for al in alarms:
        if al['no'] in fix:
            al['text2'] = al['text'] if al['text'] != fix[al['no']] else ''
            al['text'] = fix[al['no']]
    if any(al['no'] == 22 for al in alarms):
        finding('info', 'Alarm 22 can never be true', 'FC1000: "U T233; UN T233; = ALARM_22" – contradictory condition.')
    OFFB = {'t': 'bit', 'a': 'M1.1'}
    live_bytes = set()
    for tgt, ws_ in W.items():
        mt = re.match(r'^M([BWD])(\d+)$', tgt)
        if mt and any(not w.get('dead') and w['kind'] == 'T' for w in ws_):
            n0 = int(mt.group(2))
            live_bytes.update(range(n0, n0 + {'B': 1, 'W': 2, 'D': 4}[mt.group(1)]))

    def live_byte(bit_addr):
        mb = re.match(r'^M(\d+)\.\d$', bit_addr)
        return bool(mb) and int(mb.group(1)) in live_bytes
    for al in alarms:
        e = al['expr']
        if al['possibly_disabled'] and e.get('t') == 'and':
            rest = [c for c in e['c'] if c != OFFB]
            if rest:
                sx = rest[0] if len(rest) == 1 else {'t': 'and', 'c': rest}
                dead_src = []
                for l_ in set(re.findall(r'"a": "([^"]+)"', json.dumps(sx))):
                    if l_.startswith('I') or l_ in ('M1.1', 'M1.2'):
                        continue
                    ws_ = W.get(l_, [])
                    if not any(not w.get('dead') for w in ws_) and not live_byte(l_):
                        dead_src.append(f'{l_} (' + (', '.join(sorted({w["block"] for w in ws_})) + ' not called' if ws_ else 'never written') + ')')
                ins_ = set(re.findall(r'"a": "(I[^"]+)"', json.dumps(sx)))
                sup = [o_['no'] for o_ in alarms if o_ is not al and not o_['possibly_disabled'] and ins_ and
                       ins_ <= set(re.findall(r'"a": "(I[^"]+)"', json.dumps(o_['expr'])))]
                if dead_src:
                    al['shadow_skip'] = 'condition uses ' + '; '.join(dead_src)
                elif sup:
                    al['shadow_skip'] = (f'signal {", ".join(sorted(ins_))} is now watched by alarm(s) '
                                         f'{", ".join(map(str, sup))} (the disabled one had the wrong polarity)')
                    al['superseded_by'] = sup
                else:
                    al['shadow_expr'] = sx
    real_disabled = [n for n in disabled if n % 32 != 0]
    for al in alarms:
        if al.get('superseded_by'):
            finding('info', f'Alarm {al["no"]} replaced by alarms {", ".join(map(str, al["superseded_by"]))}',
                    f'Alarm {al["no"]} "{al["text"]}" fired on {", ".join(sorted(set(re.findall(r"\"a\": \"(I[^\"]+)\"", json.dumps(al["expr"])))))} = 1 '
                    f'and is now ANDed with "OFF"; the same input is watched with the opposite polarity by alarms '
                    f'{", ".join(map(str, al["superseded_by"]))}, whose texts still name the entrance-roller inverters. '
                    'The thermal trip therefore shows up five times on the OP under wrong texts. BrickMon shows it as '
                    '"Thermal hydraulic pusher under robots (I1.3)" and does not evaluate the disabled alarm.')
    obsolete = [f"{al['no']}: {al['shadow_skip']}" for al in alarms if al.get('shadow_skip') and not al.get('superseded_by')]
    if obsolete:
        finding('info', f'{len(obsolete)} disabled alarm(s) refer to removed equipment',
                'Not monitored because their signals come from blocks that are no longer called – '
                + ' · '.join(obsolete))
    safety = [al['no'] for al in alarms if al.get('shadow_expr') and
              re.search(r'SAFETY|KEY|THERM|ISOLAT|ENCODER', (al['text'] + ' ' + al['text2']).upper())]
    if safety:
        finding('critical', f'Safety / protection alarms switched off in the PLC: {", ".join(map(str, safety))}',
                'These alarms are ANDed with "OFF" so the PLC never raises them although their signals are live: '
                'end-of-travel SAFETY limit switches of the leaning-conveyor input/output pushers, the area '
                'key-isolation switches and the cooling-fan thermal switches. '
                'BrickMon evaluates the original conditions itself ("shadow" alarms, prefix S) so the events are still '
                'logged and notified – but the machine does NOT stop on them. Review with the safety officer.')
    if any(al['no'] == 21 and al.get('shadow_expr') for al in alarms):
        finding('warning', 'Kiln communication alarm 21 disabled',
                'Alarm 21 = T232 (kiln MPI life-bit watchdog) AND "OFF": a lost link to the kiln PLC is never '
                'reported. BrickMon raises shadow alarm S021 when the condition is true.')
    if real_disabled:
        finding('info', f'{len(real_disabled)} alarm(s) disabled with the "OFF" bit',
                'Alarm(s) ' + ', '.join(map(str, sorted(real_disabled))) + ' are ANDed with "OFF" (M1.1, always 0) and can '
                'never trigger. The last bit of every 32-bit group (32, 64, … 288) is a dummy "U OFF / S ALARM_n".')

    # ------------------------------------------------------------ operating groups ("progr aut/man" FC2 called 3x in FC3)
    gdefs = [(1, 'Entrance rollers', [1], ['PRESENCE_ALARM_33-64']),
             (2, 'Long programming bench', [2, 3], ['PRESENCE_ALARM_65--96', 'PRESENCE_ALARM_97--128']),
             (3, 'Short programming bench', [4, 5], ['PRESENCE_ALARM_129--160', 'PRESENCE_ALARM_161--192'])]
    calls_g = [c for c in m['calls'] if c['callee'] == 'progr aut/man']
    groups = []
    for (n, area, ag, pbn), c in zip(gdefs, calls_g):
        o = {x['param']: x['target'] for x in m['assigns'] if x['kind'] == 'CALL_OUT' and x['line'] == c['line']}
        lamp = o.get('OUT11')
        if not lamp:  # group 1 routes OUT11 through #TEMP3 to the lamp in the next network
            lamp = 'Q20.0'
        groups.append({'n': n, 'title': area, 'area': area, 'auto_run': o.get('OUT9'), 'manual_run': o.get('OUT8'),
                       'aux_auto': o.get('OUT10'), 'aux_man': None, 'lamp': lamp, 'start_horn': o.get('OUT10'),
                       'timer': c['params'].get('IN7', '').strip('"'), 'block': c['caller'], 'line': c['line'],
                       'status_byte': f'MB{100 + n - 1}', 'alarm_groups': ag,
                       'problem_bits': [by_name[x][0] for x in pbn if by_name.get(x)],
                       'local_bit': 'M88.0' if n == 1 else None, 'prod_key': 'wagons',
                       'start_pb': {1: 'I20.6', 2: 'I21.1', 3: 'I21.4'}[n], 'stop_pb': {1: 'I20.7', 2: 'I21.2', 3: 'I21.5'}[n],
                       'auto_sel': {1: 'I20.5', 2: 'I21.0', 3: 'I21.3'}[n], 'key_isolation': {1: 'I20.0', 2: 'I20.1', 3: 'I20.2'}[n]})
    # 4th group: the 6-head line gripper ("Pince Ligne", FC430) has its own aut/man FB ("Gestion:aut/manu")
    cg = next((c for c in m['calls'] if c['caller'] == 'FC430' and 'aut/manu' in c['callee']), None)
    if cg:
        o = {x['param']: x['target'] for x in m['assigns'] if x['kind'] == 'CALL_OUT' and x['line'] == cg['line']}
        groups.append({'n': 4, 'title': 'Line gripper (Pince)', 'area': 'Line gripper', 'auto_run': o.get('OUT7'),
                       'manual_run': o.get('OUT6'), 'aux_auto': None, 'aux_man': None, 'lamp': None, 'start_horn': None,
                       'timer': '', 'block': 'FC430', 'line': cg['line'], 'status_byte': None, 'alarm_groups': [],
                       'problem_bits': ['M980.7'] if W.get('M980.7') else [], 'local_bit': None, 'prod_key': 'wagons',
                       'start_pb': 'I108.3', 'stop_pb': 'I108.4', 'auto_sel': 'I108.2', 'key_isolation': None})
    # auto permissives: IN0/IN1 of "progr aut/man" (alarm-free conditions) per group
    perm = []
    for g, c in zip(groups, calls_g):
        srcl = src[max(0, c['line'] - 40):c['line']]
        txt_ = '\n'.join(srcl)
        mm0 = re.findall(r'U\s+("ON"|#TEMP\d)\s*;?\s*\n\s*=\s+L\s+1\.0', txt_)
        mm1 = re.findall(r'U\s+("ON"|#TEMP\d)\s*;?\s*\n\s*=\s+L\s+1\.1', txt_)
        g['permissive'] = {'IN0': mm0[-1] if mm0 else None, 'IN1': mm1[-1] if mm1 else None}
        if '"ON"' in (g['permissive']['IN0'], g['permissive']['IN1']):
            perm.append(f'{g["title"]}: IN0/IN1 = "ON"')
        elif g['permissive']['IN0'] == g['permissive']['IN1'] == '#TEMP1' and g['n'] == 1:
            perm.append(f'{g["title"]}: IN0 = #TEMP1 (only alarms 33-64) instead of #TEMP0 (general alarms 1/2/3/5, '
                        f'key isolation 10/17/24)')
    no_rio = not any(x['block'] == 'FC3' for x in m['xref_read'].get('M247.7', []))
    if perm:
        finding('critical', 'Auto-mode permissives of the operating groups removed',
                'FC3 "AUT/MAN" feeds the alarm-free conditions into "progr aut/man" (IN0 = may start, IN1 = may keep running). '
                'In this program: ' + '; '.join(perm) + '. ' +
                ('"REMOTE I/O OK" (M247.7) is no longer part of the general permissive. ' if no_rio else '') +
                'The benches therefore start and stay in AUTO with 24 V-supply, key-isolation and bench alarms active – '
                'the PLC alarm only lights the lamp. BrickMon flags every group that runs in AUTO while one of its '
                'alarm groups is active (group state "running with fault").')
    for ag in alarm_groups:
        g = next((g for g in groups if ag['index'] in g['alarm_groups']), None)
        if g:
            ag['area'] = g['area'] + (' (A)' if ag['index'] in (2, 4) else ' (B)' if ag['index'] in (3, 5) else '')

    # ------------------------------------------------------------ drives (Danfoss FC300 PPO6 via FC112)
    dp_of_tag = {}
    for n in range(1, 65):
        ad = f'M{700 + (n - 1) // 8}.{(n - 1) % 8}'
        mm = re.search(r'(1U\d{3})', cmt(ad))
        if mm:
            dp_of_tag[mm.group(1)] = n
    drives = []
    for c in m['calls']:
        if c['callee'] != 'DANF_FC300_PPO6':
            continue
        o = {x['param']: x['target'] for x in m['assigns'] if x['kind'] == 'CALL_OUT' and x['line'] == c['line']}
        try:
            pi = int(c['params']['IN0'])
        except (ValueError, KeyError):
            continue
        run, flt = o.get('OUT10'), o.get('OUT8')
        mt = re.match(r'(1U\d+)', sym(run or '') or sym(flt or ''))
        tag = mt.group(1) if mt else f'DRV@{pi}'
        dp = dp_of_tag.get(tag)
        g = c.get('guard')
        dis = bool(g) and json.dumps(g) == '{"t": "bit", "a": "M1.1"}'

        lmap = {}
        prev_op = None
        for ln in src[max(0, c['line'] - 30):c['line']]:
            st = ln.split('//')[0].strip().rstrip(';').strip()
            mu = re.match(r'^(U|UN)\s+"([^"]+)"$', st)
            if mu:
                prev_op = None if mu.group(1) == 'UN' else (by_name.get(mu.group(2)) or [None])[0]
                continue
            ml = re.match(r'^=\s+L\s+(\d+\.\d)$', st)
            if ml:
                lmap[ml.group(1)] = prev_op
                prev_op = None

        def pbit(p):
            v = re.sub(r'\s+', ' ', c['params'].get(p, '')).strip()
            ml = re.match(r'^L (\d+\.\d)$', v)
            return lmap.get(ml.group(1)) if ml else None
        nm = clean(cmt(run)) if readable(cmt(run)) else ''
        if not nm and dp:
            nm = clean(re.sub(r'^ABSENSE INVERTER\s+1U\d+\s*', '', cmt(f'M{700 + (dp - 1) // 8}.{(dp - 1) % 8}')))
        d = {'tag': tag, 'title': nm, 'fc': 'DANF_FC300_PPO6', 'kind': 'danfoss', 'values': {'actual': o.get('OUT9')},
             'pi': pi, 'pq': pi, 'cmd_byte': None, 'run_bit': run, 'fault_bit': flt, 'dp_address': dp,
             'dp_missing_bit': f'M{700 + (dp - 1) // 8}.{(dp - 1) % 8}' if dp else None, 'dp_error_bit': None,
             'caller': c['caller'], 'line': c['line'], 'maybe_disabled': dis, 'name': f'{tag} {nm}'.strip(),
             'cmd': {k: v for k, v in (('enable', pbit('IN1')), ('fwd', pbit('IN2')), ('rev', pbit('IN3')),
                                       ('reset', pbit('IN4'))) if v and v not in ('M1.1', 'M1.2')},
             'actual_word': o.get('OUT9'), 'speed_ref': c['params'].get('IN5', '').strip()}
        if dis:
            d['reason'] = f'call skipped: "U OFF / SPBNB" in {c["caller"]} – drive is never commanded'
        drives.append(d)
    drives.sort(key=lambda d: d['tag'])
    # hard-wired drive control: '= "1U1xx_Frw"' immediately followed by '= A b.b' (direct output to the VFD terminals)
    hw_out = {}
    for i_, ln in enumerate(src[:-1]):
        m1 = re.match(r'^\s*=\s+"([^"]+)"\s*;?\s*$', ln)
        if not m1:
            continue
        m2 = re.match(r'^\s*=\s+A\s+(\d+)\.(\d)\s*;?\s*$', src[i_ + 1])
        if m2:
            hw_out[m1.group(1)] = f'Q{m2.group(1)}.{m2.group(2)}'
    # separate network "U "1U1xx_Rvs" … = A b.b" (direct output re-built from the drive command)
    for i_, ln in enumerate(src):
        m2 = re.match(r'^\s*=\s+A\s+(\d+)\.(\d)\s*;?\s*$', ln)
        if not m2:
            continue
        j_ = i_
        while j_ > 0 and not src[j_].startswith('NETWORK'):
            j_ -= 1
        first = next((x for x in src[j_ + 1:i_] if re.match(r'^\s*(U|O)\s+"', x)), '')
        mf = re.match(r'^\s*(?:U|O)\s+"(1U\d{3}_(?:Frw|Rvs))"', first)
        if mf and mf.group(1) not in hw_out:
            hw_out[mf.group(1)] = f'Q{m2.group(1)}.{m2.group(2)}'
    # hard-wired fault inputs: an alarm that ORs the drive _Fault bit with a plain input
    hw_flt = {}
    for al in alarms:
        e = al['expr']
        for sub in ([e] + (e.get('c') or [])):
            if sub.get('t') == 'or':
                bits = [c.get('a') for c in sub['c'] if c.get('t') == 'bit']
                ins = [b for b in bits if b and b.startswith('I')]
                for b in bits:
                    mt = re.match(r'(1U\d{3})', sym(b or ''))
                    if mt and ins:
                        hw_flt[mt.group(1)] = (ins[0], al['no'])
    hardwired, dual, removed = [], [], []
    for d in drives:
        t = d['tag']
        q = {k: hw_out.get(f'{t}_{k}') for k in ('Frw', 'Rvs', 'Sp2')}
        q = {k: v for k, v in q.items() if v}
        fi = hw_flt.get(t)
        if not q:
            if d['maybe_disabled']:
                removed.append(t)
            continue
        d['hw'] = {'fwd': q.get('Frw'), 'rev': q.get('Rvs'), 'sp2': q.get('Sp2'),
                   'fault_in': fi[0] if fi else None, 'fault_alarm': fi[1] if fi else None}
        if d['maybe_disabled']:
            # PROFIBUS call skipped, drive now driven by digital outputs
            d.update({'kind': 'hardwired', 'fc': 'digital outputs', 'maybe_disabled': False, 'dp_address': None,
                      'dp_missing_bit': None, 'fault_bit': fi[0] if fi else None, 'fault_neg': False,
                      'run_bit': None, 'actual_word': None, 'speed_ref': None, 'values': {},
                      'reason': 'DANF_FC300_PPO6 call skipped – controlled by hard-wired outputs ' +
                                ', '.join(f'{k} {v}' for k, v in q.items()) +
                                (f', fault input {fi[0]}' if fi else ', NO fault feedback')})
            hardwired.append(d)
        else:
            dual.append(d)
    if hardwired:
        nf = [d['tag'] for d in hardwired if not d['hw']['fault_in']]
        finding('warning', f'{len(hardwired)} drives moved from PROFIBUS to hard-wired control',
                'The DANF_FC300_PPO6 calls are skipped with "U OFF; SPBNB" and the drives are now run through digital '
                'outputs: ' + '; '.join(f'{d["tag"]} → ' + ', '.join(f'{k} {v}' for k, v in (('fwd', d['hw']['fwd']),
                                    ('rev', d['hw']['rev']), ('speed 2', d['hw']['sp2'])) if v) +
                                    (f', fault {d["hw"]["fault_in"]}' if d['hw']['fault_in'] else '')
                                    for d in hardwired) + '. '
                'There is no speed, current or status word any more (no wear trend), only run commands. ' +
                (f'{", ".join(nf)} have NO fault feedback at all: their old fault alarms 38–42 were rewired to '
                 '"NOT I1.3" (hydraulic-pusher thermal) – a tripped entrance-roller inverter is invisible to the PLC. '
                 'Wire the VFD relay outputs to spare inputs (I12.4…I15.7 are free). ' if nf else '') +
                'BrickMon counts run hours and starts from the output commands and alarms on the fault inputs.')
    if dual:
        finding('warning', 'Drive controlled both over PROFIBUS and hard-wired: ' + ', '.join(d['tag'] for d in dual),
                '; '.join(f'{d["tag"]} still has its DANF_FC300_PPO6 call (PI {d["pi"]}) and also outputs ' +
                          ', '.join(v for v in (d['hw']['fwd'], d['hw']['sp2']) if v) +
                          (f' + fault input {d["hw"]["fault_in"]} (alarm {d["hw"]["fault_alarm"]})' if d['hw']['fault_in'] else '')
                          for d in dual) +
                '. Its PROFIBUS absence alarm is switched off – a migration in progress. Decide one control path, '
                'otherwise the VFD gets two run sources (control word + terminals).')
    if removed:
        finding('info', f'Drives no longer used: {", ".join(removed)}',
                'Call skipped with "U OFF; SPBNB", no hard-wired output and not in the hardware config. '
                'Excluded from monitoring.')
    acts = defaultdict(list)
    for d in drives:
        if d.get('actual_word') and not d['maybe_disabled']:
            acts[d['actual_word']].append(d['tag'])
    dup = {k: v for k, v in acts.items() if len(v) > 1}
    if dup:
        finding('warning', 'Same actual-speed word written by two active drive calls',
                '; '.join(f'{k} ← {", ".join(v)}' for k, v in dup.items()) + ' – the second call overwrites the first.')
    # drive actual-speed words written into M memory that also holds bit flags still read by live logic
    nc = set(m.get('not_called', []))
    for d in drives:
        aw = d.get('actual_word') or ''
        if d['maybe_disabled']:
            continue
        mw = re.match(r'^M([WD])(\d+)$', aw)
        if not mw:
            continue
        b0 = int(mw.group(2))
        hits = []
        for bb in range(b0, b0 + (2 if mw.group(1) == 'W' else 4)):
            for bit in range(8):
                ad = f'M{bb}.{bit}'
                rd = {x['block'] for x in m['xref_read'].get(ad, []) if x['block'] not in nc}
                if rd:
                    hits.append(f'{ad} "{label(ad)}" read in {", ".join(sorted(rd))}')
        if hits:
            only_alarm_fcs = all(re.search(r'read in (FC100\d(, )?)+$', h) for h in hits)
            finding('info' if only_alarm_fcs else 'warning', f'{d["tag"]} actual speed written over flag memory ({aw})',
                    f'{d["caller"]} writes the actual speed of {d["tag"]} (FC112 OUT9) to {aw}. The same bytes hold flags that '
                    f'live logic still reads: ' + '; '.join(hits) + '. Those flags now follow bits of the speed value '
                    '(they used to be written by the uncalled FC10 "RIBALTINA 1&2"). Move the speed word to a free area.')
    # hardware config: the real PROFIBUS address of every drive (by its PIW address)
    HW = m['hardware']
    hw_dp_by_pi = {}
    for sl in HW['dp_slaves']:
        for mod in sl['modules']:
            if mod['io'].get('in') and mod['io']['in'][1] == 8:
                hw_dp_by_pi[mod['io']['in'][0]] = sl['dp_address']
    has_hw = bool(HW['dp_slaves'])
    if has_hw:
        renamed = []
        for d in drives:
            if d.get('kind') == 'hardwired':
                continue
            dp_hw = hw_dp_by_pi.get(d['pi'])
            if dp_hw is None:
                d['not_in_hw'] = True
                d['maybe_disabled'] = True
                d['reason'] = (d.get('reason', '') + '; ' if d.get('reason') else '') + f'PIW{d["pi"]} not in the hardware config'
            elif dp_hw != d['dp_address']:
                sym_c = clean(cmt(f'M{700 + (dp_hw - 1) // 8}.{(dp_hw - 1) % 8}'))
                renamed.append(f'{d["tag"]} (PI {d["pi"]}) is DP slave {dp_hw}' +
                               (f' – whose presence symbol says "{sym_c}"' if readable(sym_c) else ' – no presence symbol'))
                d['dp_symbol_says'] = d['dp_address']
                d['dp_address'] = dp_hw
                d['dp_missing_bit'] = f'M{700 + (dp_hw - 1) // 8}.{(dp_hw - 1) % 8}' if dp_hw <= 64 else None
        if renamed:
            finding('warning', 'Drive tags in the program do not match the PROFIBUS stations',
                    '; '.join(renamed) + '. The presence alarms and symbols still use the old addresses' +
                    (' (the two ribaltina inverters 1U114/1U128 were re-used for 1U119/1U139)' if any('1U119' in r or '1U139' in r for r in renamed) else '') +
                    '. BrickMon names each drive by its program tag and shows its real DP address.')
    else:
        finding('info', 'Drive naming crossed between benches',
                'PI 356 (1U118) and PI 324 (1U119) are commanded from FC115 "Inverter LONG BENCH", PI 476/484 '
                '(1U138/1U139) from FC114 "Inverter SHORT BENCH". Supply the hardware .cfg to map them.')

    # ------------------------------------------------------------ cylinders (no PLC supervision FC: monitored by BrickMon)
    cyl_tab = [
        ('Entrance rollers lift – short bench', 'Short bench', 'Q30.0', 'I30.5', 'Q30.1', 'I30.6'),
        ('Entrance rollers lift – long bench', 'Long bench', 'Q30.2', 'I30.7', 'Q30.3', 'I31.0'),
        ('Barrier at rollers – short bench', 'Short bench', 'Q30.4', 'I31.3', 'Q30.5', 'I31.4'),
        ('Barrier end of 2nd entrance rollers', 'Entrance rollers', 'Q30.6', 'I31.6', 'Q30.7', 'I31.7'),
        ('Input pusher – short bench', 'Short bench', 'Q31.0', 'I32.3', 'Q31.1', 'I32.4'),
        ('Input pusher – long bench', 'Long bench', 'Q31.2', 'I33.3', 'Q31.3', 'I33.4'),
        ('Gripper entrance rollers (open)', 'Entrance rollers', 'Q31.5', 'I34.1', 'Q31.4', None),
        ('Hold-material barrier on rakes – short bench', 'Short bench', 'Q40.0', 'I40.3', 'Q40.1', 'I40.4'),
        ('Rakes – short bench', 'Short bench', '!Q40.2', 'I40.2', 'Q40.2', 'I40.1'),
        ('1st stop after rakes – short bench', 'Short bench', 'Q40.3', 'I40.6', '!Q40.3', 'I40.5'),
        ('Output pusher – short bench', 'Short bench', 'Q40.4', 'I39.1', 'Q40.5', 'I39.2'),
        ('Servo pusher lift – short bench', 'Short bench', 'Q41.4', 'I42.4', 'Q41.5', 'I42.5'),
        ('Rakes – long bench', 'Long bench', '!Q50.2', 'I50.2', 'Q50.2', 'I50.1'),
        ('1st stop after rakes – long bench', 'Long bench', 'Q50.3', 'I50.6', '!Q50.3', 'I50.5'),
        ('Output pusher – long bench', 'Long bench', 'Q50.4', 'I49.1', 'Q50.5', 'I49.2'),
        ('Ribaltina (tilting) – long bench', 'Long bench', 'Q51.2', 'I51.7', 'Q51.3', 'I52.0'),
        ('Servo pusher lift – long bench', 'Long bench', 'Q51.4', 'I52.4', 'Q51.5', 'I52.5'),
        ('Hydraulic wagon pusher under robots', 'Wagon / kiln', 'Q2.1', 'I1.5', 'Q2.2', 'I1.4'),
    ]

    if 'I103.6' in S and 'Q103.2' in S:
        heads = [(1, 'Q103.2', 'I104.0', 'Q103.3', 'I103.6'), (2, 'Q103.5', 'I104.6', 'Q103.6', 'I104.4'),
                 (3, 'Q104.0', 'I105.4', 'Q104.1', 'I105.2'), (4, 'Q104.3', 'I106.2', 'Q104.4', 'I106.0'),
                 (5, 'Q104.6', 'I107.0', 'Q104.7', 'I106.6'), (6, 'Q105.1', 'I107.6', 'Q105.2', 'I107.4')]
        for h, qu, iu, qd, idn in heads:
            cyl_tab.append((f'Gripper head {h} rotation 90° / 0°', 'Line gripper', qu, iu, qd, idn))
        cyl_tab.append(('Gripper heads approach / move apart', 'Line gripper', 'Q101.6', 'I103.4', 'Q101.7', 'I103.5'))

    def sig(s):
        if not s:
            return None
        neg = s.startswith('!')
        ad = s.lstrip('!')
        return {'addr': ad, 'alt': [], 'neg': neg, 'name': clean(sym(ad))} if ad in S else None
    cylinders = []
    for i, (nm, area, qu, iu, qd, idn) in enumerate(cyl_tab):
        cylinders.append({'index': i, 'title': nm, 'name': nm, 'area': area, 'bench': area,
                          'Q_UP': sig(qu), 'I_UP': sig(iu), 'Q_DN': sig(qd), 'I_DN': sig(idn),
                          'err_up': None, 'err_dn': None, 'sp_word': None, 'cnt_word': None,
                          'timeout_s': {17: 25.0}.get(i, 5.0), 'timeout_src': 'monitor default'})
        if area == 'Line gripper' and 'rotation' in nm:
            h = int(nm.split()[2])
            cylinders[-1]['plc_timer'] = 'T98' if h % 2 else 'T99'
            cylinders[-1]['timeout_src'] = f'monitor default (PLC FC431 drive limit {"DB10.DBW196" if h % 2 else "DB10.DBW198"})'
    finding('info', 'No cylinder feedback supervision in the PLC',
            'Unlike SABO (FC77), B2 has no reed-switch timeout logic for its pneumatic cylinders (rollers lift, '
            'barriers, rakes, pushers, ribaltina long bench). BrickMon pairs each valve output with its reed '
            f'switch ({len(cylinders)} axes) and measures every travel time, raising a warning when an axis gets slower than its '
            'learnt baseline. The short-bench ribaltina (Q41.2/Q41.3) has no reed switches in the symbol table.')
    if any(c['area'] == 'Line gripper' for c in cylinders) and 'FC431' in blocks:
        finding('warning', 'Gripper head rotation: double coil and weak supervision (FC431)',
                'FC430 "Pince Ligne" writes the head valve outputs Q103.4/Q104.2/Q105.0 (heads 1/3/5) and Q103.7/Q104.5/Q105.3 '
                '(heads 2/4/6) as "90° OR 0° command"; the new FC431, called last in OB1, writes the same six outputs again '
                'with a time limit T98/T99 (presets DB10.DBW196/198) – FC431 wins, the FC430 networks are dead code. '
                'T98/T99 only run while ALL three heads of a group are between their end switches, and their expiry only '
                'drops the valve: no alarm, no lamp. One head stuck while the two others arrived is never detected. '
                'BrickMon supervises each head separately (6 rotation axes + approach/apart) and raises "rotation not '
                'reached" alarms on T98/T99.')

    # ------------------------------------------------------------ encoders
    enc_def = [('4404', 'Gripper lift encoder (ENCO SLV PINCE, EB111)', 'FC440'),
               ('4406', 'Gripper travel encoder (ENCO TRAN PINCE, EB112)', 'FC450'),
               ('4407', 'Belt 1 encoder (Encodeur Tapis 1, EB110)', 'FC454'),
               ('4409', 'Belt 2 encoder (Encodeur Tapis 2, EB109)', 'FC455')]
    encoders = []
    for db, nm, fc in enc_def:
        c = next((c for c in m['calls'] if (c.get('instance') or '').replace(' ', '') == f'DB{db}'), None)
        p = c['params'] if c else {}
        encoders.append({'name': nm, 'value': f'DB{db}.DBW12', 'piw': p.get('IN0', '').replace(' ', '').replace('EB', 'IB'),
                         'pulses': None, 'max': p.get('IN9'), 'min': p.get('IN10'),
                         'alarm_stop': f'DB{db}.DBX14.0', 'alarm_jump': f'DB{db}.DBX14.1',
                         'alarm_max': f'DB{db}.DBX14.2', 'alarm_min': None, 'alarm_pos': f'DB{db}.DBX14.3',
                         'block': fc, 'line': c['line'] if c else None, 'kind': 'FB2 8-bit absolute'})
    fb1 = {}
    for c in m['calls']:
        if c.get('callee_id') == 'FB1' and c['caller'] not in nc_all:
            o = {x['param']: x['target'] for x in m['assigns'] if x['kind'] == 'CALL_OUT' and x['line'] == c['line']}
            fb1[c['params'].get('IN0', '').replace(' ', '')] = {
                'instance': (c.get('instance') or '').replace(' ', ''), 'block': c['caller'],
                'stuck': o.get('OUT16'), 'jump': o.get('OUT17'), 'range': o.get('OUT18'), 'pos': o.get('OUT19'),
                'max': c['params'].get('IN13'), 'min': c['params'].get('IN14'),
                'jump_check': (c['params'].get('IN4') or '').strip() not in ('L      236.3', 'L     26.3') }
    for e in encoders:
        sup = fb1.get((e.get('piw') or '').replace('IB', 'EB'))
        if sup and sup['block'] == e['block']:
            e['supervision'] = sup
    if fb1:
        lift = next((e for e in encoders if e['block'] == 'FC440'), None)
        finding('info', 'New encoder supervision FB1 "ENCODER" (Alpina) on the gripper encoders',
                'FC440/FC450/FC454 now call FB1 in parallel with FB2 on the same input byte: stuck (OUT16), jump > 50 '
                '(OUT17), out of range (OUT18) and position (OUT19). Alarm 259 = lift M890.1..3 – the "stuck" bit M890.0 is '
                'NOT included; alarm 260 = travel M891.0..3. Jump monitoring is fed with "OFF" (IN4) on both, so OUT17 '
                'never sets. ' + (f'The FB2 lift range was reduced to {lift["max"]} (was 20000). ' if lift else '') +
                'BrickMon adds "gripper lift encoder stuck" on M890.0.')
    encoders.append({'name': 'Virtual encoder long-bench belt (FB28, ENC_TAPIS_BL)', 'value': 'MW482', 'piw': None,
                     'block': 'FC115', 'kind': 'virtual (time x speed)'})
    for ad, nm in (('MD504', 'Short pusher distance from full forward'), ('MD524', 'Long pusher distance from full forward')):
        encoders.append({'name': nm, 'value': ad, 'piw': None, 'kind': 'servo position (DINT)', 'dint': True})

    # ------------------------------------------------------------ robots (FANUC via DPRD_DAT/DPWR_DAT)
    def sigs(prefixes):
        out = {}
        for ad, r in S.items():
            if any(r['name'].startswith(p) for p in prefixes) and re.match(r'^[MQI]\d+\.\d$', ad):
                out[ad] = label(ad) if readable(cmt(ad)) else clean(r['name'])
        return out
    robots = [
        {'n': 1, 'name': 'R1 loading robot – short bench', 'kind': 'loading', 'active': True, 'note': '',
         'fault': 'M901.4', 'running': 'Q20.5', 'paused': None, 'held': None, 'ready': None, 'not_ready': 'M248.3',
         'cmd_enabled': None, 'in_main': None, 'dp_address': 15, 'dp_missing_bit': 'M701.6', 'dp_error_bit': None,
         'laddr': 800, 'fc': 'FC52', 'data_db': 40, 'cycle_bit': 'M551.2', 'wagon_full': 'M551.2',
         'wagon_free': 'M551.1', 'take_material': 'M550.0', 'wagon_in_pos': 'M550.1', 'siren': 'M9.2',
         'start_pb': 'I22.5', 'stop_pb': 'I22.6',
         'signals': sigs(['R1 ', 'S/ROBOT', 'S/ROMPOT', 'OP R1', 'STAY AWAY', 'SEIRHNA START R1'])},
        {'n': 2, 'name': 'R2 loading robot – long bench', 'kind': 'loading', 'active': True, 'note': '',
         'fault': 'M903.4', 'running': 'Q20.4', 'paused': None, 'held': None, 'ready': None, 'not_ready': 'M248.2',
         'cmd_enabled': None, 'in_main': None, 'dp_address': 16, 'dp_missing_bit': 'M701.7', 'dp_error_bit': None,
         'laddr': 828, 'fc': 'FC51', 'data_db': 41, 'cycle_bit': 'M571.2', 'wagon_full': 'M571.2',
         'wagon_free': 'M571.1', 'take_material': 'M570.0', 'wagon_in_pos': 'M570.1', 'siren': 'M9.3',
         'start_pb': 'I22.3', 'stop_pb': 'I22.4',
         'signals': sigs(['R2 ', 'L/ROBOT', 'L/Robot', 'L/ROMPOT', 'OP R2', 'SEIRHNA START R2'])},
    ]
    finding('info', 'Robot I/O is read with SFC14/SFC15 into temporary data',
            'FC52 (short) and FC51 (long) read the FANUC robots with DPRD_DAT at LADDR 800 / 828 into L-stack '
            'structures. The raw UOP/DO bits are not in the process image, so BrickMon monitors the derived '
            'memories (fault M901.4/M903.4, wagon full/free, take material, start-button lamps Q20.4/Q20.5).')

    # ------------------------------------------------------------ timers
    timers = []
    for t, lst in W.items():
        if not re.match(r'^T\d+$', t):
            continue
        for x in lst:
            if x['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                timers.append({'timer': t, 'type': x['kind'], 'preset': x.get('preset'), 'block': x['block'],
                               'net': x['net'], 'title': clean(x.get('title', '')), 'name': clean(sym(t)),
                               'comment': clean(cmt(t))})
    timers.sort(key=lambda r: int(r['timer'][1:]))

    # ------------------------------------------------------------ PROFIBUS: hardware config + presence symbols
    dp_slaves = []
    sym_only = []
    hw_set = {sl['dp_address'] for sl in HW['dp_slaves']}
    tag_by_dp = {d['dp_address']: d['tag'] for d in drives if d.get('dp_address')}
    for sl in HW['dp_slaves']:
        n = sl['dp_address']
        ad = f'M{700 + (n - 1) // 8}.{(n - 1) % 8}'
        ios = []
        for mod in sl['modules']:
            for k, lab in (('in', 'I'), ('out', 'Q')):
                v = mod['io'].get(k)
                if v and v[1] and v[0] < 2000:
                    ios.append(f'{lab}B{v[0]}' + (f'..{v[0] + v[1] - 1}' if v[1] > 1 else ''))
        ios = list(dict.fromkeys(ios))
        nm = clean(sl['name'])
        if n in tag_by_dp:
            nm = f'{tag_by_dp[n]} Danfoss FC300 (PPO6)'
        elif n == 4:
            nm = 'ET200S entrance rollers (STJBOX210)'
        elif n == 5:
            nm = 'ET200S line gripper "Pince Ligne"'
        elif n == 7:
            nm = 'ET200M panel + long & short bench'
        if n > 64:
            ad = None   # FC99 only maps slaves 1..64 into MD700/MD704
            nm += ' – outside the 64-slave diagnosis table'
        dp_slaves.append({'dp': n, 'name': nm, 'order_no': sl['order_no'], 'missing_bit': ad, 'error_bit': None,
                          'symbol_comment': clean(cmt(ad)) if ad else '', 'io': ', '.join(ios[:8]), 'source': 'hardware config'})
    for n in range(1, 65):
        ad = f'M{700 + (n - 1) // 8}.{(n - 1) % 8}'
        c_ = cmt(ad)
        if has_hw:
            if n not in hw_set and readable(c_) and not re.match(r'^…\s*\d+$', clean(c_)):
                sym_only.append({'dp': n, 'symbol_comment': clean(c_)})
            continue
        ad = f'M{700 + (n - 1) // 8}.{(n - 1) % 8}'
        c_ = cmt(ad)
        if readable(c_) and not re.match(r'^…\s*\d+$', clean(c_)):
            nm = clean(re.sub(r'^ABSENSE (STATION|INVERTER)\s*', '', c_))
            dp_slaves.append({'dp': n, 'name': nm, 'order_no': '', 'missing_bit': ad, 'error_bit': None,
                              'symbol_comment': clean(c_), 'source': 'symbol table'})
    # PROFINET IO devices (CPU 315-2 PN/DP): the former ET200S/ET200M PROFIBUS stations
    pn_devs = []
    for dv in HW.get('profinet', []):
        ins, outs, mods = [], [], []
        for mod in dv['modules']:
            if mod.get('sub') is not None or mod['slot'] == 0:
                continue
            mods.append(mod['name'])
            for k, lst in (('in', ins), ('out', outs)):
                v = mod['io'].get(k)
                if v and v[1] and v[0] < 2000:
                    lst.append((v[0], v[1]))
        def rng(lst, lab):
            out_, seen = [], set()
            for b0, n_ in sorted(set(lst)):
                if b0 in seen:
                    continue
                seen.update(range(b0, b0 + n_))
                out_.append(f'{lab}B{b0}' + (f'..{b0 + n_ - 1}' if n_ > 1 else ''))
            return out_
        pn_devs.append({'device': dv['device'], 'name': dv['name'], 'ip': dv.get('ip'), 'order_no': dv.get('order_no', ''),
                        'io': ', '.join(rng(ins, 'I') + rng(outs, 'Q')), 'modules': len(mods),
                        'in_bytes': sorted({(b0, n_) for b0, n_ in ins}), 'watch_inputs': bool(ins)})
    pn_replaced = [x for x in sym_only if re.search(r'STJBOX', x['symbol_comment'])] if pn_devs else []
    sym_only = [x for x in sym_only if x not in pn_replaced]
    if pn_devs:
        finding('warning', f'{len(pn_devs)} PROFINET IO devices have no failure alarm in the program',
                'The remote I/O moved from PROFIBUS to PROFINET: ' +
                '; '.join(f'{d["name"]} {d["ip"]} ({d["io"]})' for d in pn_devs) + '. '
                'FC99 DP-Diagnose only covers PROFIBUS, so the old station alarms ' +
                (', '.join(f'DP{x["dp"]}' for x in pn_replaced) + ' ("' + pn_replaced[0]['symbol_comment'] + '" …) '
                 if pn_replaced else '') +
                'can never trigger and "REMOTE I/O OK" (M247.7) is meaningless. A lost device only trips OB86 '
                '(M250.6, no text, no device number) and its inputs fall to 0 – e.g. the IM151-3PN at the entrance rollers '
                'carries the emergency stop and cylinder reed switches. Add a PN diagnosis (OB86 start info / SFB54 RALRM, or '
                'DeviceStates via SFB52/SZL W#16#0x0694) with one alarm per device. BrickMon raises "PROFINET device n: '
                'no input signal" when every input byte of a device stays 0 for 15 s.')
    gone = {d['tag'] for d in drives if d.get('kind') == 'hardwired' or (d['maybe_disabled'] and d.get('not_in_hw'))}
    drv_migr = [x for x in sym_only if any(t in x['symbol_comment'] for t in gone)]
    sym_only = [x for x in sym_only if x not in drv_migr]
    if drv_migr:
        finding('info', f'{len(drv_migr)} drive PROFIBUS stations removed from the hardware',
                ', '.join(f'DP{x["dp"]}' for x in drv_migr) + ' (now hard-wired or no longer used). Their presence symbols '
                'and absence alarms remain in the program but can never trigger.')
    if sym_only:
        robots_missing = [x['dp'] for x in sym_only if x['dp'] in (15, 16)]
        finding('critical' if robots_missing else 'warning',
                f'{len(sym_only)} PROFIBUS stations named in the program are not in this hardware config',
                'Stations ' + ', '.join(f'DP{x["dp"]} ({x["symbol_comment"]})' for x in sym_only) + '. '
                'FC99 DP-Diagnose only reports configured slaves, so their "absence" alarms (6, 9, 15, 225, 257 …) can '
                'never trigger. ' + ('The robots (DP15/16) are read by SFC14/15 at addresses 800/828, which do not '
                                    'exist in this configuration: if this .cfg is really what runs in the CPU, the robot '
                                    'handshake cannot work. Upload the station from the CPU (PLC → Upload to PG) and '
                                    'compare before trusting the robot signals. ' if robots_missing else ''))
    alarm_dp = set()
    for al in alarms:
        for l_ in re.findall(r'"a": "(M70\d\.\d)"', json.dumps(al['expr'])):
            b_, bit_ = l_[1:].split('.')
            alarm_dp.add((int(b_) - 700) * 8 + int(bit_) + 1)
    no_alarm = [n for n in sorted(hw_set) if n not in alarm_dp]
    if has_hw and no_alarm:
        finding('warning', f'Configured stations without any PLC absence alarm: DP {", ".join(map(str, no_alarm))}',
                ('DP7 is the ET200M with the operator panel, key switches and both benches: when it drops out the '
                 'program only sees inputs at 0. ' if 7 in no_alarm else '') +
                (', '.join(f'DP{n} is drive {tag_by_dp.get(n, "?")}' for n in no_alarm if n > 64) +
                 ': address above 64, so FC99 (which maps slaves 1–64 into MD700/MD704) cannot even report it missing – '
                 'give it a free address ≤ 64 (' + ', '.join(str(x) for x in range(20, 64) if x not in hw_set)[:40] + ' …). '
                 if any(n > 64 for n in no_alarm) else '') +
                'BrickMon raises a "PROFIBUS slave n missing" alarm for every configured station.')

    # ------------------------------------------------------------ I/O list
    io = []
    for ad, r in S.items():
        if re.match(r'^(I|Q)\d+\.\d$', ad):
            io.append({'addr': ad, 'name': clean(r['name']), 'comment': clean(r['comment']),
                       'spare': 'FREE' in r['comment'].upper() or 'LIBRE' in r['comment'].upper()})
    io.sort(key=lambda r: (r['addr'][0], float(r['addr'][1:])))

    # ------------------------------------------------------------ production
    formats = {str(n - 100): clean(m['dbs'][str(n)]['name']) for n in range(101, 111) if str(n) in m['dbs']}
    production = {
        'db': 80,
        # one push of the hydraulic pusher = one pillar; a kiln wagon = 3 pillars (pushes_per_wagon in config.toml)
        'pillars_per_push': 1, 'pushes_per_wagon': 3,
        'migrate': [{'id': 'b2_pillars_2026_11', 'items': {'wagons': 'pillars', 'wagons_robot': 'pillars_robot',
                                                           'wagons_gripper': 'pillars_gripper'}}],
        'counters': [
            {'key': 'wagons', 'label': 'Kiln wagons (3 pillars)', 'kind': 'edge', 'addr': 'M6.2', 'line': 'wagon',
             'recipe': 'DB17.DBW16', 'unit': 'wagons', 'div_by': 'pushes_per_wagon',
             'note': 'One wagon every 3 pushes of M6.2 (pushes_per_wagon in config.toml).'},
            {'key': 'pillars', 'label': 'Pillars pushed', 'kind': 'edge', 'addr': 'M6.2', 'line': 'wagon',
             'recipe': 'DB17.DBW16', 'unit': 'pillars', 'scale_by': 'pillars_per_push',
             'note': 'M6.2 "push" memory (FC55): set once per finished pillar – by the line gripper (layer count OK M86.2 '
                     '+ lift at home I103.0) or, when they are in service, by the robots (M6.1 + kiln ready M204.1/M204.2) '
                     '– and reset at the pusher forward stop (I1.5). Every push = 1 pillar.'},
            {'key': 'pillars_robot', 'robot': True, 'label': 'Pillars built by robots', 'kind': 'edge', 'addr': 'M6.1',
             'line': 'wagon', 'unit': 'pillars', 'note': 'M6.1 "MEMORY WAGON IS FULL": both robots report their pillar finished.'},
            {'key': 'kiln', 'robot': True, 'label': 'PLC kiln counter DB80.DBD4 (wagons, robot pillars only)', 'kind': 'total',
             'addr': 'DB80.DBD4', 'line': 'kiln', 'recipe': 'DB17.DBW16', 'unit': 'wagons',
             'note': 'FC501 counts rising edges of M6.1 (robot pillars) in DB80.DBB0 and adds 1 to DB80.DBD4 / DB80.DBW2 / '
                     'the per-material word every 3rd pillar (pulse M897.5). Pillars built by the line gripper (M86.2) '
                     'are NOT counted – with the robots out of service this counter stands still.'},
        ],
        'primary': ['wagons'],
        'kpi_label': 'Kiln wagons',
        'recipe_addr': 'DB17.DBW16',
        'recipe_note': 'DB17.DBW16 = active material 1..10 (DB101..DB110 "MATERIALn" copied by FC0); MW256 = 100 + material',
        'formats': formats,
        'per_material': {str(k): f'DB80.DBW{12 + 2 * k}' for k in range(1, 11)},
        'plc_counters': [{'label': 'Kiln counter total (DB80.DBD4) – robot pillars only, stands still while the robots are out of service', 'addr': 'DB80.DBD4'},
                         {'label': 'Kiln counter resettable (DB80.DBW2)', 'addr': 'DB80.DBW2'},
                         {'label': 'Robot pillars towards next wagon (DB80.DBB0)', 'addr': 'DB80.DBB0'},
                         {'label': 'Active material (DB17.DBW16)', 'addr': 'DB17.DBW16'}] +
                        ([{'label': 'Gripper: layers on current pillar (DB500.DBW108)', 'addr': 'DB500.DBW108'},
                          {'label': 'Gripper: layers per pillar, recipe (DB990.DBW302)', 'addr': 'DB990.DBW302'}]
                         if W.get('M86.2') else []),
        'reset_bits': {'total': 'M897.3', 'partial': 'M897.4'},
        'wagon_pulse': 'M897.6', 'kiln_pulse': 'M897.5',
    }
    finding('info', 'Production counter semantics',
            'Each push of the hydraulic pusher puts ONE pillar; a kiln wagon holds 3 pillars. FC501 "PRODUCTION" '
            'counts finished robot pillars (M6.1) in DB80.DBB0 and advances DB80.DBD4, DB80.DBW2 and '
            'DB80.DBW[12+2·material] once every 3rd pillar = one wagon. BrickMon counts every push itself (' +
            ('M6.2, robots + gripper' if W.get('M86.2') else 'M6.1') + ') as pillars, derives wagons (3 pushes = 1 '
            'wagon, "pushes_per_wagon" in config.toml) and keeps the PLC counter as a cross-check. The '
            '"DB80.DBB0 < 0" test is meaningless on a BYTE. There is no shift counter in this PLC – shifts come from '
            'the monitor configuration.')
    if W.get('M86.2'):
        finding('warning', 'Kiln counter misses the pillars built by the line gripper',
                'FC501 counts M6.1 (robots: pillar finished) only. FC55 also starts the pusher when the gripper '
                'has placed all its layers (M86.2 AND I103.0) – those pillars never reach DB80, so the PLC wagon count '
                'is low whenever the gripper is used – and, now that the robots are out of service, it does not count '
                'at all. BrickMon counts every push (M6.2) itself.')

    # ------------------------------------------------------------ power / safety (inputs that must be 1)
    power_safety = [
        {'addr': 'I2.1', 'what': '24 V DC supply PLC output cards OK'},
        {'addr': 'I2.2', 'what': '24 V DC supply electrovalves OK'},
        {'addr': 'I2.3', 'what': '24 V DC supply encoders OK'},
        {'addr': 'I2.4', 'what': '220 V AC relay supply OK'},
        {'addr': 'I2.5', 'what': 'Phase sequence relay OK'},
        {'addr': 'I0.0', 'what': 'Safety module area entrance rollers'},
        {'addr': 'I0.1', 'what': 'Safety module area long programming bench'},
        {'addr': 'I0.2', 'what': 'Safety module area short programming bench'},
        {'addr': 'I0.3', 'what': 'Safety photo-sensor module robot loading – input area OK'},
        {'addr': 'I0.5', 'what': 'Safety photo-sensor module robot loading – output area OK'},
        {'addr': 'I1.0', 'what': 'Central safety module loading robots'},
        {'addr': 'I1.3', 'what': 'Thermal hydraulic pusher OK'},
        {'addr': 'M247.7', 'what': 'Remote I/O OK (STJBOX 200/210/220/230 present)', 'alarm': True},
    ]
    if 'I100.0' in S and W.get('M970.0'):
        power_safety.append({'addr': 'I100.0', 'what': 'Line gripper phase control OK'})
    if not any(x['block'] not in nc_all for x in m['xref_read'].get('M247.7', [])):
        power_safety = [x for x in power_safety if x['addr'] != 'M247.7']
    extra_alarms = [
        {'key': 'OBF_COMM', 'addr': 'M250.4', 'text': 'Communication fault (OB87)', 'area': 'Network', 'severity': 'warning'},
        {'key': 'OBF_IO', 'addr': 'M250.5', 'text': 'I/O point fault (OB82 diagnostic interrupt)', 'area': 'Network', 'severity': 'warning'},
        {'key': 'OBF_RACK', 'addr': 'M250.6', 'text': 'Loss of rack / DP station (OB86)', 'area': 'Network', 'severity': 'critical'},
        {'key': 'DPFAULT', 'addr': 'M250.7', 'text': 'PROFIBUS diagnostic fault (FC99 DP-Diagnose)', 'area': 'Network', 'severity': 'warning'},
        {'key': 'ROB1NR', 'addr': 'M248.3', 'text': 'Short-bench robot not ready', 'area': 'Robots', 'severity': 'warning', 'debounce': 10},
        {'key': 'ROB2NR', 'addr': 'M248.2', 'text': 'Long-bench robot not ready', 'area': 'Robots', 'severity': 'warning', 'debounce': 10},
        {'key': 'MATCHG', 'addr': 'M248.0', 'text': 'Auto stopped for material change', 'area': 'Production', 'severity': 'info', 'notify': False},
        {'key': 'MATERR', 'addr': 'M248.4', 'text': 'Wrong data source/destination – material change impossible', 'area': 'Production', 'severity': 'warning'},
        {'key': 'SRVSP', 'addr': 'M280.0', 'text': 'Servo pusher short bench fault', 'area': 'Short bench', 'severity': 'critical'},
        {'key': 'SRVSC', 'addr': 'M282.0', 'text': 'Servo conveyor short bench fault', 'area': 'Short bench', 'severity': 'critical'},
        {'key': 'SRVLP', 'addr': 'M290.0', 'text': 'Servo pusher long bench fault', 'area': 'Long bench', 'severity': 'critical'},
        {'key': 'SRVLC', 'addr': 'M292.0', 'text': 'Servo conveyor long bench fault', 'area': 'Long bench', 'severity': 'critical'},
        {'key': 'ESTOP_ER', 'addr': 'I34.3', 'neg': True, 'text': 'Emergency stop at entrance rollers pressed', 'area': 'Entrance rollers', 'severity': 'critical'},
    ]
    extra_alarms = [x for x in extra_alarms if x['addr'] in S or x['addr'].startswith('M')]
    # line gripper (FC430): latched alarms M970.x / M971.x, reset with I108.5 at the gripper panel
    pince_al = [('M970.0', 'Line gripper: phase missing (I100.0)', 'critical'),
                ('M970.1', 'Line gripper: emergency stop (I100.2)', 'critical'),
                ('M970.2', 'Line gripper: thermal belt 2 (I100.4)', 'critical'),
                ('M970.3', 'Line gripper: thermal lift motor (I100.5)', 'critical'),
                ('M970.4', 'Line gripper: thermal translation motor (I100.7)', 'critical'),
                ('M971.0', 'Line gripper: thermal head 1 (I101.2)', 'warning'),
                ('M971.1', 'Line gripper: thermal head 2 (I101.3)', 'warning'),
                ('M971.2', 'Line gripper: thermal head 3 (I101.4)', 'warning'),
                ('M971.3', 'Line gripper: thermal head 4 (I101.5)', 'warning'),
                ('M971.4', 'Line gripper: thermal head 5 (I101.6)', 'warning'),
                ('M971.5', 'Line gripper: thermal head 6 (I101.7)', 'warning'),
                ('M971.6', 'Line gripper: thermal belt L1 (I100.3)', 'critical')]
    if any(not w.get('dead') for w in W.get('M970.0', [])):
        for ad, tx, sev in pince_al:
            if W.get(ad):
                extra_alarms.append({'key': 'PNC' + ad[1:].replace('.', '_'), 'addr': ad, 'text': tx, 'area': 'Line gripper',
                                     'severity': sev})
        extra_alarms.append({'key': 'PNCFLT', 'addr': 'M980.7', 'text': 'Line gripper: fault summary (auto blocked)',
                             'area': 'Line gripper', 'severity': 'warning', 'notify': False})
        if W.get('M890.0'):
            extra_alarms.append({'key': 'ENCSTK', 'addr': 'M890.0', 'text': 'Line gripper lift encoder stuck (FB1 OUT16 – not in PLC alarm 259)',
                                 'area': 'Line gripper', 'severity': 'warning'})
        if 'FC431' in blocks:
            extra_alarms.append({'key': 'ROT135', 'addr': 'T98', 'text': 'Gripper heads 1/3/5 rotation not reached in time (T98, DB10.DBW196)',
                                 'area': 'Line gripper', 'severity': 'warning', 'debounce': 0.5,
                                 'expr': {'t': 'bit', 'a': 'T98'}})
            extra_alarms.append({'key': 'ROT246', 'addr': 'T99', 'expr': {'t': 'bit', 'a': 'T99'}, 'text': 'Gripper heads 2/4/6 rotation not reached in time (T99, DB10.DBW198)',
                                 'area': 'Line gripper', 'severity': 'warning', 'debounce': 0.5})
        summ = next((x for x in W.get('M980.7', []) if not x.get('dead')), None)
        if summ:
            used = set(re.findall(r'"a": "([^"]+)"', json.dumps(summ['expr'])))
            miss = [f'{ad} ({tx.split(": ")[1]})' for ad, tx, _ in pince_al if ad not in used and W.get(ad)]
            hmi_off = [x['target'] for x in m['assigns'] if re.match(r'^DB17\.DBX7\d', x['target']) and not x.get('dead')
                       and '"M1.1"' in json.dumps(x['expr'])]
            if miss or hmi_off:
                finding('warning', 'Line gripper alarms that do not stop the gripper / are hidden from the HMI',
                        (f'The fault summary M980.7 (blocks gripper AUTO) ORs the gripper alarms but omits ' + ', '.join(miss) +
                         ' – a tripped belt motor does not stop the gripper. ' if miss else '') +
                        (f'HMI alarm bit {", ".join(hmi_off)} is ANDed with "OFF" (lift-motor thermal never shown on the OP). '
                         if hmi_off else '') + 'BrickMon alarms on every M970.x/M971.x bit.')
    finding('info', 'Kiln / loading PLC link (MPI) has a watchdog but no alarm',
            'FC5 "MPI_COMM": the kiln PLC must set M204.0 every < 2 s (timer T232). When it stops, T232 clears the '
            'kiln handshake bits M204.1/M204.2 silently – no alarm bit, no lamp. Same for M206.x/M210.x/M214.x. '
            'BrickMon shows MD200..MD214 in the Watch page; add an HMI alarm on T232 in the PLC.')
    finding('info', 'Uncalled / dead blocks', 'Not called from OB1 tree: ' + ', '.join(sorted(m.get('not_called', []))) +
            ' (old servo FCs FC33/FC34/FC43/FC44 replaced by FC133/FC143; FC10 "RIBALTINA 1&2" no longer used' +
            ('; FC700 is an uncalled 1 960-line working copy of "Pince Ligne" + FC431, FC50/FC60 copies of the robot '
             'exchange with FB1 encoders – check which version is meant to run' if 'FC700' in nc_all else '') + ').')
    if not has_hw:
        finding('info', 'No hardware configuration supplied',
                'I/O ranges, PROFIBUS stations and the PLC IP address come from the symbol table. Export the HW '
                'config (.cfg) of B2 and rebuild to get the exact module list, order numbers and DP addresses.')
    finding('info', 'No energy meter',
            'DB1 "Sentron" and alarm 15 refer to a PAC energy meter on DP slave 9, but no block writes DB1 '
            + ('and DP9 is not in the hardware config: B2 has no energy monitoring.' if has_hw else '.'))
    cpu = {'cpu': 'S7-300', 'mpi': None}
    raw = Path(a.cfg).read_text(encoding='utf-8', errors='replace') if a.cfg else ''
    if raw:
        mc = re.search(r'RACK 0, SLOT 2, "([^"]+)" "([^"]+)", "([^"]*)"', raw)
        if mc:
            cpu['cpu'] = f'{mc.group(3)} {mc.group(1)} FW {mc.group(2)}'
        for k, rx in (('mpi', r'\n\s*MPI_ADDRESS, "(\d+)"'), ('mpi_baud', r'TRANSMISSION_RATE, "([^"]+)"'),
                      ('watchdog_ms', r'SCAN_CYCLE_MONITORING_TIME, "(\d+)"'), ('pi_size', r'SIZE_OF_PROCESS_IMAGE, "(\d+)"'),
                      ('clock_byte', r'MEMORY_BYTE, "(\d+)"'), ('connections', r'TOTAL_NUMBER_OF_CONNECTIONS, "(\d+)"')):
            mm_ = re.search(rx, raw)
            if mm_:
                cpu[k] = mm_.group(1)
        cip = m['hardware']['header'].get('cpu_ip')
        if cip:
            cpu['ip'] = cip
            finding('info', f'Direct Ethernet access: {cpu["cpu"]} at {cip}',
                    'The CPU has an integrated PN interface (PROFINET IO controller + S7 communication). BrickMon connects '
                    f'with ISO-on-TCP port 102, rack 0 / slot 2, no gateway needed. The monitoring PC must be on 192.168.10.x '
                    '(or routed to it) – it shares the port/switch with the PROFINET IO devices, keep the poll at ≥ 300 ms. '
                    'S7-300 PUT/GET needs no extra setting.')
        if not cip and 'PN' not in raw.split('RACK 0, SLOT 2,')[1][:200] and 'IP_ADDRESS' not in raw:
            finding('critical', 'B2 CPU has no Ethernet port',
                    f'{cpu["cpu"]}: MPI (address {cpu.get("mpi")}, {cpu.get("mpi_baud")}) + PROFIBUS DP master only. '
                    'The monitoring PC needs an Ethernet-to-MPI/PROFIBUS gateway that speaks S7/RFC1006 '
                    '(e.g. Siemens IE/PB Link, Helmholz NETLink PRO, IBH Link S7++, Softing echolink) plugged on the MPI '
                    'port. Set its IP and the CPU MPI address in config.toml. At 187.5 kbit/s poll B2 every 0.8–1 s.')

    # ------------------------------------------------------------ changes versus the previous program version
    changes = []
    if a.prev and Path(a.prev).exists():
        pm = json.loads(Path(a.prev).read_text(encoding='utf-8'))
        psrc = (Path(a.prev).parent / 'source.awl.txt').read_text(encoding='utf-8').splitlines()
        PW = defaultdict(list)
        for x in pm['assigns']:
            PW[x['target']].append(x)

        def al_state(Wd, ad):
            ws = [x for x in Wd.get(ad, []) if x['kind'] in ('S', '=') and not x.get('dead')]
            if not ws:
                return None
            return '"M1.1"' not in json.dumps(ws[0]['expr']) or '"t": "or"' in json.dumps(ws[0]['expr'])[:30], ws[0]['expr']
        al_now_off, al_now_on, al_rewired = [], [], []
        for al in alarms:
            ps, ns = al_state(PW, al['addr']), al_state(W, al['addr'])
            if not ps or not ns:
                continue
            if ps[0] and not ns[0]:
                al_now_off.append(f'{al["no"]} {al["text"]}')
            elif ns[0] and not ps[0]:
                al_now_on.append(f'{al["no"]} {al["text"]}')
            elif ns[0] and json.dumps(ps[1], sort_keys=True) != json.dumps(ns[1], sort_keys=True):
                pa = set(re.findall(r'"a": "([^"]+)"', json.dumps(ps[1])))
                na = set(re.findall(r'"a": "([^"]+)"', json.dumps(ns[1])))
                if pa != na:
                    al_rewired.append(f'{al["no"]}: +{",".join(sorted(na - pa)) or "–"} −{",".join(sorted(pa - na)) or "–"}')
        pnos = {int(mm.group(1)) for r in pm['symbols'].values() for mm in [re.match(r'^ALARM_(\d+)$', r['name'])] if mm
                and any(not x.get('dead') for x in PW.get(next(k for k, v in pm['symbols'].items() if v is r), []))}
        new_al = [f'{al["no"]} {al["text"]}' for al in alarms if al['no'] not in pnos]
        pb = {(b_[1], b_[3]) for b_ in bypasses(pm, psrc)}
        nb_ = [b_ for b_ in bypasses(m, src) if (b_[1], b_[3]) not in pb]
        pt, nt = timer_presets(pm), timer_presets(m)
        tch = [f'{t} ({blk}) {pt[(t, blk)]} → {nt[(t, blk)]}' for (t, blk) in nt if (t, blk) in pt and pt[(t, blk)] != nt[(t, blk)]]
        pblk = {b_['id']: b_['name'] for b_ in pm['blocks']}
        reach_new = sorted(set(m.get('reachable', [])) - set(pm.get('reachable', [])))
        dead_new = sorted(set(m.get('not_called', [])) - set(pm.get('not_called', [])))
        if al_now_off:
            changes.append({'what': 'Alarms switched off ("AND OFF")', 'items': al_now_off})
        if al_now_on:
            changes.append({'what': 'Alarms re-enabled', 'items': al_now_on})
        if al_rewired:
            changes.append({'what': 'Alarm conditions rewired (operands added + / removed −)', 'items': al_rewired})
        if new_al:
            changes.append({'what': 'New alarms', 'items': new_al})
        if nb_:
            changes.append({'what': 'New "OR ON" bypasses (signal forced true)',
                            'items': [f'{b_[0]} "{clean(b_[1])}" NW{b_[2]}: {b_[3]} "{label(b_[3])}"' for b_ in nb_]})
        if tch:
            changes.append({'what': 'Timer presets changed', 'items': tch})
        if reach_new:
            changes.append({'what': 'Blocks newly called', 'items': [f'{x} "{clean(blocks[x]["name"])}"' for x in reach_new if x in blocks]})
        if dead_new:
            changes.append({'what': 'Blocks present but not called', 'items': [f'{x} "{clean(blocks[x]["name"])}"' for x in dead_new if x in blocks]})
        dk = [f'{d["tag"]}: ' + ('PROFIBUS → hard-wired' if d.get('kind') == 'hardwired' else 'call skipped')
              for d in drives if d['maybe_disabled'] or d.get('kind') == 'hardwired']
        pdis = {mm.group(1) for c in pm['calls'] if c['callee'] == 'DANF_FC300_PPO6' and json.dumps(c.get('guard')) == '{"t": "bit", "a": "M1.1"}'
                for mm in [re.search(r'(1U\d+)', json.dumps(c['params']))] if mm}
        dk = [x for x in dk if x.split(':')[0] not in pdis]
        if dk:
            changes.append({'what': 'Drives', 'items': dk})
        hwc = []
        pdp = {sl['dp_address'] for sl in pm['hardware']['dp_slaves']}
        if pdp - hw_set:
            hwc.append('PROFIBUS stations removed: ' + ', '.join(f'DP{x}' for x in sorted(pdp - hw_set)))
        if hw_set - pdp:
            hwc.append('PROFIBUS stations added: ' + ', '.join(f'DP{x}' for x in sorted(hw_set - pdp)))
        if pn_devs and not pm['hardware'].get('profinet'):
            hwc.append('PROFINET IO system added: ' + ', '.join(f'{d["name"]} {d["ip"]}' for d in pn_devs))
        prack = {r_['slot']: r_['name'] for r_ in pm['hardware']['rack']}
        for r_ in HW['rack']:
            if prack.get(r_['slot']) != r_['name']:
                hwc.append(f'Rack slot {r_["slot"]}: {prack.get(r_["slot"], "empty")} → {r_["name"]}')
        if hwc:
            changes.append({'what': 'Hardware configuration', 'items': hwc})
        finding('info', 'Changes since the previous program version',
                ' · '.join(f'{c_["what"]}: {len(c_["items"])}' for c_ in changes) +
                '. Full list on the System page (section "Program changes").')
        if any(b_[3] in ('M551.1', 'M571.1') or 'ROBOT' in label(b_[3]).upper() for b_ in nb_) or \
                (W.get('M6.2') and W.get('M86.2')):
            finding('critical', 'Hydraulic wagon pusher: robot and kiln interlocks bypassed',
                    'FC55 "HYDRAULIC PUSHER": (1) the forward command now reads "L/ROBOT wagon FREE AND S/ROBOT wagon FREE '
                    'OR ON" – the pusher may push while a robot is still depositing; (2) the new gripper path '
                    '"M86.2 (layers OK) AND I103.0" sets the push memory M6.2 without the kiln-ready handshake M204.1/M204.2 '
                    'and without the robot-free bits; (3) auto/manual of the pusher now follows the line gripper only '
                    '(M988.7 / M990.7) instead of the benches. BrickMon raises "Pusher forward while robot not free" '
                    '(Q2.1 AND NOT M551.1/M571.1) and "Push without kiln ready" (Q2.1 AND NOT M204.1).')
            extra_alarms.append({'key': 'PUSHROB', 'robot': True, 'addr': 'Q2.1', 'text': 'Wagon pusher forward while a robot has not released the wagon',
                                 'area': 'Wagon / kiln', 'severity': 'critical', 'debounce': 0.5,
                                 'expr': {'t': 'and', 'c': [{'t': 'bit', 'a': 'Q2.1'}, {'t': 'or', 'c': [
                                     {'t': 'not', 'e': {'t': 'bit', 'a': 'M551.1'}}, {'t': 'not', 'e': {'t': 'bit', 'a': 'M571.1'}}]}]}})
            extra_alarms.append({'key': 'PUSHKLN', 'addr': 'Q2.1', 'text': 'Wagon pusher forward without kiln ready (M204.1)',
                                 'area': 'Wagon / kiln', 'severity': 'warning', 'debounce': 1,
                                 'expr': {'t': 'and', 'c': [{'t': 'bit', 'a': 'Q2.1'}, {'t': 'not', 'e': {'t': 'bit', 'a': 'M204.1'}}]}})
        sens = [b_ for b_ in nb_ if b_[3].startswith('I') and b_[0] != 'FC55']
        if sens:
            finding('warning', f'{len(sens)} sensor(s) newly bypassed with "OR ON"',
                    '; '.join(f'{b_[3]} "{label(b_[3])}" in {b_[0]} "{clean(b_[1])}" NW{b_[2]}' for b_ in sens) +
                    '. The sequence no longer waits for these switches – typical of commissioning with a faulty/missing '
                    'sensor. BrickMon still times the cylinders that use them (Maintenance page).')
        if al_now_off:
            finding('warning', f'{len(al_now_off)} alarm(s) newly switched off in this version',
                    '; '.join(al_now_off) + '.')

    machine = {
        'machine': {'id': 'B2_DECH', 'name': 'Déchargeur', 'group': 'B2', 'type': 'setting',
                    'description': 'Entrance rollers → long & short programming benches (chains, rakes, ribaltina, '
                                   'servo pushers, servo conveyors) → 2 FANUC loading robots → full wagon → '
                                   'hydraulic pusher → kiln; 6-head line gripper (Pince Ligne).'},
        'plc': {'cpu': cpu['cpu'], 'ip': a.ip or cpu.get('ip', ''), 'rack': 0, 'slot': 2, 'mpi': cpu.get('mpi'),
                'mpi_baud': cpu.get('mpi_baud'), 'watchdog_ms': cpu.get('watchdog_ms'),
                'step7': m['hardware']['header'].get('STEP7_VERSION', ''), 'profibus_baud': m['hardware']['header'].get('profibus_baud')},
        'shifts': {'source': 'no shift logic in the PLC – monitor configuration', 'starts': ['05:00', '13:00', '21:00']},
        'production': production,
        'clock': {'plc_dt': 'DB9.DBX0.0 (READ_CLK in FC0)', 'hour_byte': 'DB9.DBB3'},
        'clock_bytes': [0, 1, 253, 254],
        'log_dbs': ['80', '900'],
        'ob_faults': [['OB87 comm', 'M250.4'], ['OB82 I/O point', 'M250.5'], ['OB86 rack / station', 'M250.6'], ['DP fault (FC99)', 'M250.7']],
        'scan_time': {'last': 'DB17.DBW12', 'min': 'DB17.DBW10', 'max': 'DB17.DBW8',
                      'note': 'OB1 copies OB1_PREV_CYCLE / MIN / MAX to DB17 every scan'},
        'energy': None,
        'power_safety': power_safety,
        'extra_alarms': extra_alarms,
        'cycle_counters': {'hydraulic_pusher_fwd': 'Q2.1', 'robot_short_wagon_full': 'M551.2',
                           'gripper_open_total': 'Q101.2', 'gripper_close_total': 'Q101.4',
                           'gripper_down': 'Q102.6', 'gripper_translation_wagon': 'Q103.1',
                           'robot_long_wagon_full': 'M571.2', 'kiln_pulse': 'M897.5',
                           'gripper_line_close': 'Q101.4', 'gripper_line_up': 'Q102.5',
                           # bench servo pushers (~6500 strokes/day each): counted here, kept out of the event log
                           'servo_pusher_short_bench_up': 'Q41.4', 'servo_pusher_long_bench_up': 'Q51.4'},
        'robot_cycle_counters': ['robot_short_wagon_full', 'robot_long_wagon_full', 'kiln_pulse'],  # dropped while robots are out
        'reset': {'pb': ['I3.7', 'I22.0'] + (['I108.5'] if 'I108.5' in S else []), 'bit': 'RESET_FAULT M247.0',
                  'output': 'Q16.2' if any(not x.get('dead') for x in W.get('Q16.2', [])) else None},
        'alarm_groups': alarm_groups,
        'alarms': alarms,
        'groups': groups,
        'drives': drives,
        'cylinders': cylinders,
        'encoders': encoders,
        'robots': robots,
        # site information (Nov 2026): the loading robots are out of service, the line gripper builds every pillar.
        # Switch back with [machines.robots] in_use = true in config.toml.
        'robots_in_use': False,
        # pillar tracker: gripper layer counter (C6 → DB500.DBW108) against the recipe (DB990.DBW302); M6.2 = pushed
        'pillars': {'layers': 'DB500.DBW108', 'target': 'DB990.DBW302', 'done': 'M6.2', 'per_unit': 1, 'unit': 'pillar',
                    # no wagon position in the PLC: BrickMon counts the pushes 1-2-3 (operator can set the position)
                    'wagon_count': {'per_wagon': 3},
                    # B12 pillar = 10 layers (site); DB990 "DB RECETTE" start value of DBW302 is 10 as well.
                    # Recipes B8 / B12 / H16 are stored in DB991 / DB992 / DB993 (loaded by the HMI).
                    'default_target': 10, 'expected_layers': 10,
                    # car sensors for the wagon sensor study (core/wagon_sensor.py)
                    'wagon_sensors': [{'addr': 'I1.6', 'name': 'Ft_emptyWagon – empty wagon photocell'}, {'addr': 'I1.7', 'name': 'wagon_IN_Position – wagon under setting machine'}, {'addr': 'I1.5', 'name': 'hydraulic_stop_frw – wagon pusher forward end'}, {'addr': 'I1.4', 'name': 'stop backward hydraulic – wagon pusher back end'}, {'addr': 'M204.4', 'name': 'WAGON IN LINE 6 – from the kiln movement PLC (MPI)'}, {'addr': 'M204.3', 'name': 'radio command karelino line 6 – from the kiln movement PLC (MPI)'}, {'addr': 'M204.1', 'name': 'kiln movement ready 1 – pusher permission (MPI)'}, {'addr': 'M204.2', 'name': 'kiln movement ready 2 – pusher permission (MPI)'}, {'addr': 'M207.1', 'name': 'karelino L6 forward, manual – to the kiln movement PLC'}, {'addr': 'M207.2', 'name': 'karelino L6 back, manual – to the kiln movement PLC'}, {'addr': 'M96.2', 'name': 'OP button karelino L6 → to robot'}, {'addr': 'M96.3', 'name': 'OP button karelino L6 → away from robot'}, {'addr': 'I22.2', 'name': 'push button karelino L6 forward'}, {'addr': 'I22.1', 'name': 'push button karelino L6 back'}, {'addr': 'M207.3', 'name': 'karelino L7 forward, manual'}, {'addr': 'M207.4', 'name': 'karelino L7 back, manual'}, {'addr': 'M6.4', 'name': 'wagonPositionVisBut – wagon in position (OP lamp)'}, {'addr': 'I102.3', 'name': 'PN device 3 input I102.3 – releases Q105.5 (FC115)'}, {'addr': 'I102.4', 'name': 'PN device 3 input I102.4 – releases Q105.4 (FC115)'}, {'addr': 'I102.5', 'name': 'PN device 3 input I102.5 – blocks the gripper layer counter reset (FC430)'}, {'addr': 'I102.6', 'name': 'PN device 3 input I102.6 – blocks Q105.5 (FC115)'}, {'addr': 'I102.7', 'name': 'PN device 3 input I102.7 – blocks Q105.4 (FC115)'}, {'addr': 'Q105.4', 'name': 'output Q105.4 (FC115: I102.4 and not I102.7)'}, {'addr': 'Q105.5', 'name': 'output Q105.5 (FC115: I102.3 and not I102.6)'}, {'addr': 'M200.0', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.1', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.2', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.3', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.4', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.5', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.6', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M200.7', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.0', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.1', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.2', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.3', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.4', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.5', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.6', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M201.7', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.0', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.1', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.2', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.3', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.4', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.5', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.6', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M202.7', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.0', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.1', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.2', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.3', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.4', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.5', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.6', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M203.7', 'name': 'unknown bit from the kiln movement PLC (MPI)', 'optional': True}, {'addr': 'M205.0', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.1', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.2', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.3', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.4', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.5', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.6', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}, {'addr': 'M205.7', 'name': 'unknown bit of the kiln movement link (MPI)', 'optional': True}], 'wagon_stroke': {'back': 'I1.4', 'front': 'I1.5'}},
        'timers': timers,
        'network': {'profibus': dp_slaves, 'profibus_symbol_only': sym_only, 'profinet': pn_devs,
                    'profinet_replaced': pn_replaced, 'cpu_ip': m['hardware']['header'].get('cpu_ip'),
                    'baud': m['hardware']['header'].get('profibus_baud'),
                    'mpi_partners': [{'name': 'Kiln PLC', 'rx': 'MD200', 'tx': 'MD204', 'life': 'M204.0', 'watchdog': 'T232'},
                                     {'name': 'Loading / unloading PLC', 'rx': 'MD210', 'tx': 'MD214', 'life': 'M210.0'}]},
        'io': io,
        'not_called_blocks': m.get('not_called', []),
        'changes': changes,
        'findings': sorted(findings, key=lambda f: {'critical': 0, 'warning': 1}.get(f['sev'], 2)),
    }
    seq = defaultdict(lambda: {'set': 0, 'reset': 0, 'blocks': set()})
    for x in m['assigns']:
        if x.get('dead'):
            continue
        if x['kind'] in ('S', 'R') and re.match(r'^M\d+\.\d$', x['target']) and not sym(x['target']).startswith('ALARM_'):
            k = x['target']
            seq[k]['set' if x['kind'] == 'S' else 'reset'] += 1
            seq[k]['blocks'].add(x['block'])
    machine['sequence_bits'] = sorted([{'addr': k, 'name': clean(sym(k)), 'comment': clean(cmt(k)),
                                        'blocks': sorted(v['blocks'])} for k, v in seq.items()
                                       if v['set'] and v['reset']], key=lambda r: (int(r['addr'][1:].split('.')[0]), r['addr']))
    machine['counts'] = {'alarms': len(alarms), 'drives': len(drives), 'cylinders': len(cylinders),
                         'timers': len(timers), 'io': len(io)}
    Path(a.out).write_text(json.dumps(machine, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(machine['counts']), 'groups', len(groups), 'encoders', len(encoders), 'dp', len(dp_slaves),
          'seq', len(machine['sequence_bits']), 'findings', len(findings))


if __name__ == '__main__':
    main()
