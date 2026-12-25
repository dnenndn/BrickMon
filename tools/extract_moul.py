"""
Domain extraction for B2 › MOULEUSE – vacuum extruder (degasser / "malaxeur" + extruder / "mouleuse" + vacuum
pump), CPU 314C-2 DP "MOULESE B2 Q6", two Danfoss FC300 on PROFIBUS (PPO5), OP77B panel.

Alarms: OP77B alarm words DB100.DBW72..78 (latched S/R in FC1/FC11/FC12/FC13, reset by RESET M2.5) and the
message words DB100.DBW122..127 (=, warnings). The uploaded program has no network titles: texts are built
from the conditions (symbol comments are Italian//French) and curated below.

Usage: python extract_moul.py --model ../app/machines/B2/mouleuse/model_base.json
                              --out ../app/machines/B2/mouleuse/machine.json --cfg moulese_b2_q6.cfg
"""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

OFF = {'t': 'bit', 'a': 'M0.0'}

TEXTS = {   # addr -> (English, French)
    'DB100.DBX73.0': ('24 V DC SITOP select supply missing (GD2 I124.1)', '24Vdc Sitop Select'),
    'DB100.DBX73.1': ('24 V DC cabinet internal supply missing (I124.2)', '24Vdc interne armoire'),
    'DB100.DBX73.2': ('24 V DC extruder supply missing (13A I124.3)', '24Vdc mouleuse'),
    'DB100.DBX73.3': ('24 V DC desk / push-button boxes missing (13P I124.4)', '24Vdc pupitre'),
    'DB100.DBX73.4': ('24 V DC consents supply missing (13CON I124.5)', '24Vdc consentement'),
    'DB100.DBX73.5': ('Cabinet temperature alarm (KST1 I124.6)', 'Alarme température armoire'),
    'DB100.DBX73.6': ('General controls not switched on (K1 I124.7)', 'Commandes générales non enclenchées'),
    'DB100.DBX72.0': ('Clay preparation line in alarm / not ready while extruder in AUTO (E2.4/E2.5)', 'Travaux préparation en alarme'),
    'DB100.DBX72.1': ('Extruder supply contactors pos.47 not closed (E1.5)', 'Contacteurs alim. mouleuse pos.47'),
    'DB100.DBX72.2': ('Emergency stop – main cabinet (SBE100 I125.2)', 'Sécurité générale armoire'),
    'DB100.DBX72.3': ('Emergency stop – operator desk (SBE101 I125.3)', 'Sécurité générale pupitre'),
    'DB100.DBX72.4': ('Emergency stop – JP20 box (SBE01 I125.4)', 'Sécurité générale JP20'),
    'DB100.DBX72.5': ('Emergency stop SBE20 (I0.0)', 'Sécurité générale'),
    'DB100.DBX72.6': ('Emergency stop SBE21 (I0.1)', 'Sécurité générale'),
    'DB100.DBX72.7': ('Emergency stop SBE22 (I0.2)', 'Sécurité générale'),
    'DB100.DBX75.0': ('Degasser inverter G02 not present on PROFIBUS (DP20)', 'Variateur malaxeur absent'),
    'DB100.DBX75.1': ('Degasser inverter G02 fault / not ready', 'Défaut variateur malaxeur'),
    'DB100.DBX75.2': ('Degasser motor PTC over-temperature (E126.0)', 'PTC malaxeur'),
    'DB100.DBX75.3': ('Degasser start mode mismatch (direct selected, panel switch on inverter)', 'Démarrage malaxeur incohérent'),
    'DB100.DBX75.4': ('Degasser motor thermal trip – direct start (E126.3)', 'Thermique malaxeur'),
    'DB100.DBX75.5': ('Degasser clutch pressure missing (SP02 I4.0)', 'Pression embrayage malaxeur'),
    'DB100.DBX75.6': ('Degasser fan thermal trip (QM02A I3.4)', 'Thermique ventilateur malaxeur'),
    'DB100.DBX75.7': ('Vacuum chamber door open (SC10 I2.3)', 'Porte chambre à vide ouverte'),
    'DB100.DBX74.0': ('Vacuum chamber door safety BYPASSED (SA10 I2.2)', 'By-pass sécurité chambre vide'),
    'DB100.DBX74.1': ('Degasser oil pressure (SP03 – prepared, not installed)', 'Pression huile malaxeur'),
    'DB100.DBX74.2': ('Degasser motor did not start (inverter, T13)', 'Moteur malaxeur non démarré'),
    'DB100.DBX74.3': ('Degasser direct start not confirmed (E126.4, T13)', 'Démarrage direct malaxeur non confirmé'),
    'DB100.DBX77.6': ('Extruder fan thermal trip (QM01A I4.3)', 'Thermique ventilateur mouleuse'),
    'DB100.DBX77.7': ('Extruder inverter G01 not present on PROFIBUS (DP21)', 'Variateur mouleuse absent'),
    'DB100.DBX77.0': ('Extruder motor did not start (inverter, T37)', 'Moteur mouleuse non démarré'),
    'DB100.DBX76.5': ('Extruder direct start not confirmed (E126.7, T37)', 'Démarrage direct mouleuse non confirmé'),
    'DB100.DBX77.1': ('Extruder inverter G01 fault / not ready', 'Défaut variateur mouleuse'),
    'DB100.DBX77.2': ('Extruder motor PTC over-temperature (E126.1)', 'PTC mouleuse'),
    'DB100.DBX77.3': ('Extruder start mode mismatch (direct selected, panel switch on inverter)', 'Démarrage mouleuse incohérent'),
    'DB100.DBX77.4': ('Extruder motor thermal trip – direct start (E126.6)', 'Thermique mouleuse'),
    'DB100.DBX77.5': ('Extruder clutch pressure missing (SP01 I4.7)', 'Pression embrayage mouleuse'),
    'DB100.DBX76.3': ('Extruder gearbox oil level low (SL02 I5.7, T27)', 'Niveau huile mouleuse'),
    'DB100.DBX76.0': ('Right piocheur (aspi) thermal trip (QM03 I5.2)', 'Thermique piocheur droit'),
    'DB100.DBX79.7': ('Degasser overload – G02 value DB21.DBD132 > 210 for 10 s and > 230 for 6 s', 'Surcharge malaxeur'),
    'DB100.DBX78.0': ('Degasser overload – G02 value DB21.DBD132 > 230 for 6 s (stops AUTO)', 'Surcharge malaxeur'),
    'DB100.DBX79.3': ('Wetting: input I8.0 (spare in the symbol table) missing', 'Entrée I8.0 absente (mouillage)'),
    'DB100.DBX79.2': ('Left piocheur (aspi) thermal trip (QM04 I5.3)', 'Thermique piocheur gauche'),
    'DB100.DBX76.2': ('Extrusion pressure MAXIMUM (SP11B I5.6, T25)', 'Pression maxi mouleuse'),
    'DB100.DBX76.4': ('Hardness meter (durometer) not working (T39)', 'Duromètre hors service'),
    'DB100.DBX79.0': ('Vacuum pump thermal trip (FR07/QM08/QM09 I6.4)', 'Thermique pompe à vide'),
    'DB100.DBX79.1': ('Vacuum pump alarm (K10 I6.6)', 'Alarme pompe à vide'),
    # messages (warnings)
    'DB100.DBX123.6': ('Contactor opening check failed when switching controls on (RIP I125.0)', 'Contrôle ouverture contacteurs'),
    'DB100.DBX125.0': ('AUTO start: vacuum pump not started', 'Pompe à vide non démarrée'),
    'DB100.DBX125.3': ('AUTO start: degasser motor not started', 'Moteur malaxeur non démarré'),
    'DB100.DBX125.4': ('AUTO start: extruder motor not started', 'Moteur mouleuse non démarré'),
    'DB100.DBX123.2': ('JP20 box in LOCAL', 'JP20 en local'),
    'DB100.DBX127.4': ('Clay preparation line not ready (T48)', 'Travaux préparation pas prêts'),
    'DB100.DBX124.0': ('Extruder running with clutch in and pressure ≥ max set-point (DB22.DBD196 ≥ DBD188)', 'Pression ≥ consigne maxi'),
    'DB100.DBX124.1': ('Extrusion pressure MINIMUM (SP11A I5.5, T26)', 'Pression mini mouleuse'),
    'DB100.DBX124.2': ('Piocheur current above maximum zone (T52)', 'Courant piocheurs au-dessus du maxi'),
    'DB100.DBX124.3': ('Automatic speed regulation (R.A.V.) alarm – AUTO 2 (T71)', 'Alarme R.A.V. automatique 2'),
    'DB100.DBX123.4': ('No clay on the feed belt (E2.6)', 'Pas d\'argile sur tapis'),
    'DB100.DBX124.5': ('Die emptying (svuotamento trafilatura) selected (SA16 I3.0)', 'Vidange tréfilage'),
    'DB100.DBX127.0': ('AUTO conditions OK but no start consent from the cutter (E7.3)', 'Pas de consentement coupeur'),
}


def clean(t):
    t = re.sub(r'�+', '…', t or '')
    return re.sub(r'\s+', ' ', t).strip()


def fr(c):
    """Italian//French comments: keep the French part."""
    c = clean(c)
    if '//' in c:
        return c.split('//', 1)[1].strip()
    if '/' in c:
        return c.split('/', 1)[1].strip()
    return c


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--cfg')
    a = ap.parse_args()
    m = json.loads(Path(a.model).read_text(encoding='utf-8'))
    S = m['symbols']
    W = defaultdict(list)
    for x in m['assigns']:
        W[x['target']].append(x)
    nc = set(m.get('not_called', []))
    reach = set(m.get('reachable', []))
    # program version: FC12 (extruder with inverter G01) or its replacement FC1222 (no inverter, outputs Q9.x)
    v2 = 'FC12' in nc and 'FC1222' in reach
    ext_fc = 'FC1222' if v2 else 'FC12'

    def sym(ad):
        return S.get(ad, {}).get('name', '')

    def cmt(ad):
        return S.get(ad, {}).get('comment', '')
    findings = []

    def finding(sev, title, detail):
        findings.append({'sev': sev, 'title': title, 'detail': detail})

    # ------------------------------------------------------------ alarms + messages (OP77B words, byte-swapped)
    def number(ad, base_byte, first):
        mm = re.match(r'DB100\.DBX(\d+)\.(\d)', ad)
        b, bit = int(mm.group(1)), int(mm.group(2))
        rel = b - base_byte
        word, hi = rel // 2, rel % 2
        return first + word * 16 + (0 if hi else 8) + bit
    alarms = []
    for ad, lst in W.items():
        mm = re.match(r'DB100\.DBX(\d+)\.(\d)$', ad)
        if not mm:
            continue
        b = int(mm.group(1))
        if 72 <= b <= 79:
            no, sev, grp = number(ad, 72, 1), 'critical', (b - 72) // 4
        elif 122 <= b <= 127:
            no, sev, grp = number(ad, 122, 101), 'warning', 2
        else:
            continue
        w = next((x for x in lst if x['kind'] in ('S', '=') and not x.get('dead') and x['block'] not in nc), None)
        if not w:
            continue
        if ad == 'DB100.DBX73.6':
            sev = 'warning'   # simply "general controls off" – true whenever the machine is switched off
        e = w['expr']
        dis = e == OFF or (e.get('t') == 'and' and OFF in e.get('c', []))
        en, frt = TEXTS.get(ad, (None, None))
        if v2 and ad == 'DB100.DBX77.1' and 'E7.3' in json.dumps(e):
            en, frt = 'Extruder started (T29) but cutter not in AUTO (E7.3) – FC1222', 'Coupeur pas en automatique'
        if not en:
            leaves = re.findall(r'"a": "([IQM][^"]*)"', json.dumps(e))
            en = next((fr(cmt(l_)) for l_ in leaves if cmt(l_) and l_ not in ('M2.0',)), f'Alarm {no}')
        alarms.append({'no': no, 'group': grp, 'addr': ad, 'fc': w['block'], 'net': w['net'], 'line': w['line'],
                       'text': en, 'text2': frt or '', 'latched': w['kind'] == 'S', 'possibly_disabled': dis,
                       'severity': sev, 'expr': e})
    alarms.sort(key=lambda r: r['no'])
    dis = [a_['no'] for a_ in alarms if a_['possibly_disabled']]
    if dis:
        finding('info', f'Alarm {", ".join(map(str, dis))} disabled with "OFF" (M0.0)',
                'Degasser oil-pressure switch SP03 is marked "predisposizione" (prepared, not installed); its alarm is ANDed '
                'with OFF. Nothing to monitor until the switch is fitted.')
    alarm_groups = [
        {'index': 0, 'first': 1, 'last': 32, 'fc': 'FC1/FC11', 'title': '', 'prefix': 'DB100.DBX', 'byte0': 72,
         'dword': 'DB100.DBD72', 'problem_bit': None, 'new_bit': None, 'area': 'General / degasser'},
        {'index': 1, 'first': 33, 'last': 64, 'fc': 'FC12/FC13', 'title': '', 'prefix': 'DB100.DBX', 'byte0': 76,
         'dword': 'DB100.DBD76', 'problem_bit': None, 'new_bit': None, 'area': 'Extruder / vacuum pump'},
        {'index': 2, 'first': 101, 'last': 148, 'fc': 'FC1/FC12/FC30/FC60', 'title': 'messages', 'prefix': 'DB100.DBX',
         'byte0': 122, 'dword': 'DB100.DBD122', 'problem_bit': None, 'new_bit': None, 'area': 'Messages'},
    ]
    for al in alarms:
        mm = re.match(r'DB100\.DBX(\d+)', al['addr'])
        b = int(mm.group(1))
        al['area'] = ('Degasser' if b in (74, 75) else 'Extruder' if b in (76, 77) else
                      'Vacuum pump / extruder' if b in (78, 79) else 'General' if b in (72, 73) else 'Messages')

    # ------------------------------------------------------------ groups (machine modes + the 3 machines)
    groups = [
        {'n': 1, 'title': 'Extrusion line (AUTO cycle)', 'area': 'Extrusion line – AUTO cycle', 'auto_run': 'M2.2',
         'manual_run': 'M2.1', 'aux_auto': 'M2.4', 'aux_man': None, 'lamp': 'Q12.0', 'start_horn': 'M2.3',
         'timer': 'T1', 'block': 'FC1', 'line': None, 'status_byte': 'MB2', 'alarm_groups': [0, 1],
         'problem_bits': ['M2.6'], 'prod_key': 'extrusion', 'start_pb': 'I1.2', 'stop_pb': 'I1.3',
         'auto_sel': 'I1.1', 'note': 'COM M2.0 = controls on; M2.4 ready/auto requested; M2.3 pre-warning horn; M2.2 AUTO'},
        {'n': 2, 'title': 'Degasser (malaxeur)', 'area': 'Degasser (malaxeur)', 'auto_run': 'M8.0', 'manual_run': None,
         'aux_auto': 'Q12.7', 'aux_man': None, 'lamp': 'Q12.5', 'block': 'FC11', 'alarm_groups': [0],
         'problem_bits': ['M6.0'], 'prod_key': 'extrusion', 'no_stall': True,
         'note': 'RUN = clutch engaged M8.0 (YV02 Q12.7 + pressure SP02)'},
        {'n': 3, 'title': 'Extruder (mouleuse)', 'area': 'Extruder (mouleuse)', 'auto_run': 'Q9.2' if v2 else 'Q13.2',
         'manual_run': None, 'aux_auto': None, 'aux_man': None, 'lamp': None if v2 else 'Q13.0', 'block': ext_fc,
         'alarm_groups': [1], 'problem_bits': ['M6.1'], 'prod_key': 'extrusion', 'no_stall': True,
         'note': ('RUN = extruder clutch command Q9.2 computed by FC1222 (no output module at Q9 – logical state only)'
                  if v2 else 'RUN = extruder clutch YV01 Q13.2 engaged')},
        {'n': 4, 'title': 'Vacuum pump', 'area': 'Vacuum pump', 'auto_run': 'I6.3', 'manual_run': None,
         'aux_auto': 'Q13.7', 'aux_man': None, 'block': 'FC13', 'alarm_groups': [1], 'problem_bits': ['M6.2'],
         'prod_key': 'extrusion', 'no_stall': True, 'note': 'RUN = contactor feedback KM07 I6.3'},
    ]

    # ------------------------------------------------------------ drives (FB215 Danfoss FC300 PPO5 via SFC14/15)
    HW = m['hardware']
    dp_by_pi = {}
    for sl in HW['dp_slaves']:
        for mod in sl['modules']:
            if mod['io'].get('in'):
                dp_by_pi[mod['io']['in'][0]] = sl['dp_address']
    drives = []
    seen_tags = set()
    for c in sorted(m['calls'], key=lambda c: c['caller'] in nc):
        if c['callee'] != 'FC300Danfoss_DP_v1':
            continue
        p = c['params']
        if (c['instance'] == 'InvG02Deg' and 'G02' in seen_tags) or (c['instance'] != 'InvG02Deg' and 'G01' in seen_tags):
            continue
        seen_tags.add('G02' if c['instance'] == 'InvG02Deg' else 'G01')
        dead_call = c['caller'] in nc
        db = 21 if c['instance'] == 'InvG02Deg' else 22
        tag = 'G02' if db == 21 else 'G01'
        nm = 'Degasser (malaxeur) motor' if db == 21 else 'Extruder (mouleuse) motor'
        ppo = int(p['IN11'])
        dp = dp_by_pi.get(ppo)
        drives.append({'tag': tag, 'title': nm, 'name': f'{tag} {nm}', 'fc': 'FB215 FC300Danfoss_DP_v1', 'kind': 'danfoss',
                       'instance': c['instance'], 'pi': ppo, 'pq': ppo, 'pcd': int(p['IN9']), 'cmd_byte': None,
                       'run_bit': f'DB{db}.DBX0.0', 'fault_bit': f'DB{db}.DBX0.1', 'fault_neg': True,
                       'ready_bit': f'DB{db}.DBX0.2', 'dp_address': dp,
                       'dp_missing_bit': 'DB400.DBX133.0' if db == 21 else 'DB400.DBX133.1', 'dp_error_bit': None,
                       'caller': c['caller'], 'line': c['line'], 'maybe_disabled': dead_call or dp is None, 'cmd': {},
                       'reason': (f'FB215 only called from {c["caller"]}, which is not called from OB1' if dead_call else '') +
                                 ('; PI ' + str(ppo) + ' not in the hardware config' if dp is None else ''),
                       'speed_ref': f'DB{db}.DBW8', 'actual_word': None,
                       'analog': {'pcd_dint': [f'DB{db}.DBD124', 'dint'], 'pcd_x0_1': [f'DB{db}.DBD128', 'real'],
                                  'pcd_x0_01': [f'DB{db}.DBD132', 'real'], 'pcd_b_x0_1': [f'DB{db}.DBD136', 'real'],
                                  'pcd_x1e7': [f'DB{db}.DBD140', 'real'], 'pcd_c_x1': [f'DB{db}.DBD144', 'real'],
                                  'speed_ref_raw': [f'DB{db}.DBW8', 'int']},
                       'direct_start_bit': 'M10.0' if db == 21 else 'M20.0',
                       'reset_timer': 'T60' if db == 21 else 'T61'})
    finding('info', 'Inverter process data are read with SFC14 into FB215 instances',
            ('G02 degasser (DP20, PPO5 at 256/264) is read with DPRD_DAT – ' if v2 else
             'G02 degasser (DP20, PPO5 at 256/264) and G01 extruder (DP21, PPO5 at 284/292) are read with DPRD_DAT – ') +
            'outside the 128-byte process image. FB215 publishes run (DBX0.0), no-fault (DBX0.1), ready (DBX0.2) and six '
            'scaled PCD values (DBD124…144) in DB21 / DB22; BrickMon trends them. Their meaning depends on Danfoss '
            'parameter 9-16 (PCD read configuration) – check it on the drives to label current / power / torque.')
    finding('info', 'Each motor can run direct-on-line instead of via its inverter',
            'E126.2 / E126.5 select "direct start" for the degasser / extruder (M10.0 / M20.0); outputs A124.5 / A124.6 '
            'then start them through contactors pos.47. In that mode the inverter values are meaningless and BrickMon '
            'uses the contactor feedback E126.4 / E126.7.')

    # ------------------------------------------------------------ "cylinders": clutches + vacuum pump contactor
    def sig(ad, neg=False):
        return {'addr': ad, 'alt': [], 'neg': neg, 'name': clean(sym(ad))}
    cylinders = [
        {'index': 0, 'title': 'Degasser clutch (YV02 → pressure switch SP02)', 'area': 'Degasser', 'Q_UP': sig('Q12.7'),
         'I_UP': sig('I4.0'), 'Q_DN': None, 'I_DN': None, 'timeout_s': 4.0},
        {'index': 1, 'title': 'Extruder clutch (YV01 → pressure switch SP01)', 'area': 'Extruder', 'Q_UP': sig('Q9.2' if v2 else 'Q13.2'),
         'I_UP': sig('I4.7'), 'Q_DN': None, 'I_DN': None, 'timeout_s': 4.0},
        {'index': 2, 'title': 'Vacuum pump contactor (KM07 → feedback)', 'area': 'Vacuum pump', 'Q_UP': sig('Q13.7'),
         'I_UP': sig('I6.3'), 'Q_DN': None, 'I_DN': None, 'timeout_s': 3.0},
    ]
    for c in cylinders:
        c.update({'name': c['title'], 'bench': c['area'], 'err_up': None, 'err_dn': None, 'sp_word': None,
                  'cnt_word': None, 'timeout_src': 'monitor default'})

    # ------------------------------------------------------------ timers / io / network
    timers = []
    for t, lst in W.items():
        if re.match(r'^T\d+$', t):
            for x in lst:
                if x['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                    timers.append({'timer': t, 'type': x['kind'], 'preset': x.get('preset'), 'block': x['block'],
                                   'net': x['net'], 'title': '', 'name': sym(t), 'comment': clean(cmt(t))})
    timers.sort(key=lambda r: int(r['timer'][1:]))
    io = []
    for ad, r in S.items():
        if re.match(r'^(I|Q)\d+\.\d$', ad):
            io.append({'addr': ad, 'name': clean(r['name']), 'comment': clean(r['comment']),
                       'spare': 'SCORTA' in r['comment'].upper() or 'RESERVE' in r['comment'].upper()})
    io.sort(key=lambda r: (r['addr'][0], float(r['addr'][1:])))
    dp_slaves = []
    for sl in HW['dp_slaves']:
        n = sl['dp_address']
        tag = next((d['tag'] for d in drives if d['dp_address'] == n), '')
        nm_ = f'{tag} Danfoss FC300 (PPO5)' if tag else clean(sl['name'])
        if sl['order_no'].upper().startswith('ACDP01'):
            nm_ = ('ACDP01 device (status IB20 / control QB20, parameter channels PQW552–574 / PIW552–564) – '
                   'only read by the uncalled FC22')
        dp_slaves.append({'dp': n, 'name': nm_,
                          'order_no': sl['order_no'], 'missing_bit': {20: 'DB400.DBX133.0', 21: 'DB400.DBX133.1',
                                                                       22: 'DB400.DBX133.2'}.get(n),
                          'error_bit': None, 'symbol_comment': '', 'source': 'hardware config',
                          'io': ', '.join(f'IB{mo["io"]["in"][0]}..{mo["io"]["in"][0] + mo["io"]["in"][1] - 1}'
                                          for mo in sl['modules'] if mo['io'].get('in'))})

    # ------------------------------------------------------------ production / energy / hour meters
    production = {
        'db': 8,
        'counters': [
            {'key': 'extrusion', 'label': 'Extrusion time (min)', 'kind': 'time', 'addr': 'Q9.2' if v2 else 'Q13.2',
             'line': 'extruder', 'unit': 'min',
             'note': 'Extruder clutch command Q9.2 (FC1222, logical)' if v2 else 'Extruder clutch YV01 engaged'},
            {'key': 'auto', 'label': 'AUTO cycle time (min)', 'kind': 'time', 'addr': 'M2.2', 'line': 'line', 'unit': 'min'},
        ],
        'primary': ['extrusion'],
        'kpi_label': 'Extrusion minutes',
        'recipe_addr': None,
        'formats': {},
        'plc_counters': [
            {'label': 'Energy total kWh (DB8.DBD22)', 'addr': 'DB8.DBD22', 'real': True},
            {'label': 'Energy partial kWh (DB8.DBD18)', 'addr': 'DB8.DBD18', 'real': True},
            {'label': 'Degasser hours – customer (DB96.DBD12)', 'addr': 'DB96.DBD12'},
            {'label': 'Degasser hours – BM (DB97.DBD12)', 'addr': 'DB97.DBD12'},
            {'label': 'Extruder hours – customer (DB98.DBD12)', 'addr': 'DB98.DBD12'},
            {'label': 'Extruder hours – BM (DB99.DBD12)', 'addr': 'DB99.DBD12'},
            *([] if v2 else [{'label': 'Extrusion pressure bar (DB22.DBD196)', 'addr': 'DB22.DBD196', 'real': True}]),
            {'label': 'Pressure max set-point (DB22.DBD188)', 'addr': 'DB22.DBD188', 'real': True},
            {'label': 'Piocheur current (DB30.DBD0)', 'addr': 'DB30.DBD0', 'real': True},
        ],
    }
    energy = {'kwh_total': 'DB8.DBD22', 'pulses_total': 'DB8.DBD6', 'kwh_per_pulse': 'DB8.DBD14',
              'note': 'Energy meter pulses P1 (I124.0, 1 pulse = 100 Wh) counted by FC8/FC308 into DB8; '
                      'BrickMon integrates DB8.DBD22 (kWh) – power = kWh per minute × 60.'}
    finding('info', 'Energy is counted from meter pulses in the PLC',
            'FC8 counts the P1 pulses (100 Wh each) on a rising edge every scan. If the scan ever exceeds the pulse width '
            'pulses are lost; at 100 Wh per pulse and a few hundred kW the pulse rate is ~1 Hz, fine for this CPU.')
    finding('warning', 'CPU has no Ethernet port',
            'CPU 314C-2 DP: MPI (address 2, 187.5 kbit/s) + PROFIBUS DP master (1.5 Mbit/s). Use an Ethernet→MPI '
            'gateway (S7/RFC1006). If the déchargeur (MPI 12) and the mouleuse (MPI 2) are on the same MPI cable, ONE gateway '
            'serves both: same IP, slot/target 12 for the déchargeur and 2 for the mouleuse.')
    finding('info', 'No production counter in this PLC',
            'The extruder does not count bricks (the cutter does). BrickMon measures extrusion time (clutch engaged), '
            'AUTO time, stops with their cause, energy and kWh per extrusion hour; the hour meters DB96–DB99 are shown as is.')
    finding('info', 'Pressure and current analogs',
            'Extrusion pressure PEW754 is scaled 0–85 into DB22.DBD196 (compared with the max set-point DB22.DBD188); '
            'piocheur (aspi) current PEW752 is scaled into DB30.DBD0 and drives the automatic speed regulation '
            'REG_MAT (FC30). Both are trended every poll.')

    station = 'MOULESE B2 Q6'
    if a.cfg and Path(a.cfg).exists():
        ms = re.search(r'STATION S7300 , "([^"]+)"', Path(a.cfg).read_text(encoding='utf-8', errors='replace'))
        station = ms.group(1) if ms else station
    if v2:
        acdp = [sl for sl in HW['dp_slaves'] if sl['order_no'].upper().startswith('ACDP01')]
        finding('critical', 'Extruder control removed from this PLC: FC12 is no longer called',
                'OB1 no longer calls FC12 "estrusore"; the new FC1222 replaces it but without the inverter call (FB215 '
                'InvG01Estr, now only in the uncalled FC15) and it writes the extruder commands to Q9.0 (motor started), '
                'Q9.1 (fan), Q9.2 (clutch) and Q9.6 – addresses with NO output module in this hardware (DO only at '
                'Q12–15 and Q124–125). The real outputs SH60_L Q13.0 (lamp), KM01A Q13.1 (extruder fan), YV01 Q13.2 '
                '(extruder clutch), HL80 Q13.6 (max-pressure lamp) and A124.6 Q124.6 (direct start) are written by nobody '
                'any more. Either the extruder is now driven from somewhere else, or this is an intermediate version. '
                'BrickMon follows the logical clutch state Q9.2 for extrusion time and the extruder group.')
        finding('warning', 'Hardware: extruder inverter G01 (DP21) removed, new ACDP01 slave DP22',
                'PROFIBUS now has DP20 (G02 degasser, Danfoss) and DP22 "ACDP01" (status byte IB20, control byte QB20, '
                '4 write channels PQW552–566 and 4 read channels PIW552–565). DP22 is read only by FC22, which is not '
                'called – the PLC does not use this device yet. ' + ('' if acdp else 'No ACDP01 found. ') +
                'Extruder speed, current and pressure values (DB22.DBD124–144, DBD196) are no longer written.')
        finding('warning', 'Extruder protections switched off in FC1222',
                'Alarms "inverter G01 absent" (77.7), "PTC over-temperature" (77.2), "thermal trip direct start" (77.4), '
                '"direct start" (77.3), "clutch pressure SP01" (77.5) and "hardness meter" (76.4) are ANDed with "OFF". '
                'The extruder motor PTC / thermal inputs (E126.1, E126.6) are therefore no longer alarmed – BrickMon '
                'evaluates them as shadow alarms where the signal is still wired.')
        finding('warning', 'Extrusion pressure no longer measured',
                'DB22.DBD196 (pressure, scaled from PEW754 by the old FC12) is not written any more but FC1222 still uses it '
                'for the max/min pressure alarms (76.2 / 124.0 / 124.1 with SP11A/SP11B). The pressure trend was removed '
                'from BrickMon.')
        finding('warning', 'Manual "stop selected manoeuvre" push-button disabled',
                'FC7: "UN SB302; UN ON = #TEMP0" – the stop button of the selected manual manoeuvre (SB302, I2.0) is ignored; '
                'only the general stop SB303 still works.')
        finding('info', 'New degasser overload supervision',
                'FC11 compares the G02 value DB21.DBD132 with 210 (10 s, M50.0) and 230 (6 s, M50.1) → alarms 79.7 and 78.0; '
                '78.0 also removes the AUTO conditions (M3.2 now also needs no alarm 78.0 / 78.2 / 77.2). BrickMon trends '
                'DB21.DBD132.')
        finding('info', 'Other changes in this version',
                'REG_MAT (FC30): automatic speed regulation is forced on in AUTO ("M30.0 OR ON"); the aspi max-current alarm '
                'timer T52 is now 7 s fixed and T71 1 s fixed. FC1: the "supply contactors pos.47 not closed" alarm (72.1) is '
                'disabled; a RESET now also re-arms the contactor-opening check. FC40 wetting: new timer T17 (9 s) and a second '
                'water output Q14.5 driven with spare input I8.0 (alarm 79.3 when missing). FC98: hour meters copied to the '
                'new DB1 on three fixed dates (DB500.DBW13 = 4697 / 8281 / 1113). Uncalled: FC12, FC15, FC22, FC80, FC140.')

    machine = {
        'machine': {'id': 'B2_MOUL', 'name': 'Mouleuse', 'group': 'B2', 'type': 'extrusion',
                    'description': 'Vacuum extruder: degasser (malaxeur, inverter G02) → vacuum chamber + pump → extruder '
                                   '(mouleuse, inverter G01) with piocheurs (aspi, digger shafts) and automatic speed regulation; '
                                   'consents to/from clay preparation and the cutter.'},
        'plc': {'cpu': 'CPU 314C-2 DP 6ES7 314-6CG03-0AB0 FW V2.6 ("' + station + '")', 'ip': '', 'rack': 0, 'slot': 2,
                'mpi': '2', 'mpi_baud': '187.5_KBPS', 'watchdog_ms': '150', 'step7': 'V5.6 + HF1', 'profibus_baud': '1.5_MBPS'},
        'shifts': {'source': 'no shift logic in the PLC – monitor configuration', 'starts': ['05:00', '13:00', '21:00']},
        'production': production,
        'clock': {'plc_dt': 'DB500 (HMI time sync)'},
        'clock_bytes': [1, 4, 5],
        'ob_faults': [],
        'log_dbs': ['100', '21', '22', '900'],
        'scan_time': {},
        'energy': energy,
        'power_safety': [
            {'addr': 'I124.1', 'what': '24 V DC SITOP select'}, {'addr': 'I124.2', 'what': '24 V DC cabinet internal'},
            {'addr': 'I124.3', 'what': '24 V DC extruder'}, {'addr': 'I124.4', 'what': '24 V DC desk / push-buttons'},
            {'addr': 'I124.5', 'what': '24 V DC consents'},
        ],
        'extra_alarms': [
            {'key': 'TEMPCAB', 'addr': 'I124.6', 'neg': True, 'text': 'Cabinet temperature alarm (KST1)', 'area': 'General', 'severity': 'warning'},
            {'key': 'BYPASS', 'addr': 'I2.2', 'text': 'Vacuum chamber door safety bypass switch ON (SA10)', 'area': 'Safety', 'severity': 'critical'},
            *([] if v2 else []), {'key': 'PMAX', 'addr': 'Q13.6', 'text': 'Extrusion pressure maximum lamp (HL80)', 'area': 'Extruder', 'severity': 'warning', 'debounce': 2},
        ],
        'cycle_counters': {'degasser_clutch': 'Q12.7', 'extruder_clutch': 'Q9.2' if v2 else 'Q13.2', 'vacuum_pump_starts': 'Q13.7',
                           'wetting_valve': 'Q13.5', 'aspi_right': 'Q13.3', 'aspi_left': 'Q13.4',
                           'clay_prep_alarm_reset': 'Q124.2'},   # SH18_A reset of the clay preparation alarms (~5000/day)
        'trend_points': ({'aspi.current': ['DB30.DBD0', 'real'], 'degasser.g02_pcd_x0_01': ['DB21.DBD132', 'real'],
                          'extruder.g01_load': ['DB22.DBD132', 'real'], 'aspi.current_avg': ['DB30.DBD40', 'real'],
                          'aspi.limit_low': ['DB30.DBD16', 'real'], 'aspi.limit_high': ['DB30.DBD20', 'real'], 'aspi.limit_max': ['DB30.DBD24', 'real']} if v2 else
                         {'extrusion.pressure_bar': ['DB22.DBD196', 'real'], 'extrusion.pressure_max': ['DB22.DBD188', 'real'],
                          'aspi.current': ['DB30.DBD0', 'real']}),
        # Overview card 'Motor loads and currents'
        'key_values': [{'key': 'degasser.g02_pcd_x0_01', 'addr': 'DB21.DBD132', 'label': 'Degasser (malaxeur) – drive G02 load', 'note': 'FC11 alarms: > 210 for 10 s, > 230 for 6 s (stops AUTO)'}, {'key': 'extruder.g01_load', 'addr': 'DB22.DBD132', 'label': 'Extruder (mouleuse) – drive G01 load', 'note': 'Danfoss FC300 G01 value (FB215 output), FC12'}, {'key': 'aspi.current', 'addr': 'DB30.DBD0', 'label': 'Piocheur current', 'note': 'PEW752 scaled (FC30), 0 when the right piocheur KM03 is off'}, {'key': 'aspi.current_avg', 'addr': 'DB30.DBD40', 'label': 'Piocheur current – average of 10', 'note': 'FC30 REG_MAT: mean of the last 10 samples; under the low limit (DB30.DBD16) → M32.0, over the high limit (DB30.DBD20) → M32.1, over the maximum (DB30.DBD24) → alarm', 'refs': [{'key': 'aspi.limit_low', 'label': 'Low limit'}, {'key': 'aspi.limit_high', 'label': 'High limit'}, {'key': 'aspi.limit_max', 'label': 'Maximum'}]}] if v2 else [],
        'alarm_groups': alarm_groups,
        'alarms': alarms,
        'groups': groups,
        'drives': drives,
        'cylinders': cylinders,
        'encoders': [],
        'robots': [],
        'timers': timers,
        'network': {'profibus': dp_slaves, 'profibus_symbol_only': [], 'profinet': [], 'baud': '1.5_MBPS',
                    'mpi_partners': []},
        'io': io,
        'not_called_blocks': m.get('not_called', []),
        'findings': sorted(findings, key=lambda f: {'critical': 0, 'warning': 1}.get(f['sev'], 2)),
    }
    seq = defaultdict(lambda: {'set': 0, 'reset': 0, 'blocks': set()})
    for x in m['assigns']:
        if x['kind'] in ('S', 'R') and re.match(r'^M\d+\.\d$', x['target']):
            seq[x['target']]['set' if x['kind'] == 'S' else 'reset'] += 1
            seq[x['target']]['blocks'].add(x['block'])
    machine['sequence_bits'] = sorted([{'addr': k, 'name': sym(k), 'comment': clean(cmt(k)), 'blocks': sorted(v['blocks'])}
                                       for k, v in seq.items() if v['set'] and v['reset']], key=lambda r: r['addr'])
    machine['counts'] = {'alarms': len(alarms), 'drives': len(drives), 'cylinders': len(cylinders),
                         'timers': len(timers), 'io': len(io)}
    Path(a.out).write_text(json.dumps(machine, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(machine['counts']), 'findings', len(findings))


if __name__ == '__main__':
    main()
