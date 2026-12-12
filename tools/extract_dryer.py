"""Dryers B1 / B2 / B3 (one S7-1500 "Secaderos", TIA Portal) -> one machine.json per dryer for BrickMon.

The dryer PLC runs the three dryers S1, S2, S3 (= B1, B2, B3 lines). Each gets its own BrickMon machine (same IP):
  DRY_B1 in group B1, DRY_B2 in group B2 (with Déchargeur and Mouleuse B2), DRY_B3 in group B3 (with Déchargeur B3).

Sources (tools/sources/DRYERS/):
  model_base.json   tia_pdf_model.py on the printout + PLC tag table
  dryer_text.json   tia_db_text.py on the printout: every DB member with its offset, the SCL source, the FBD "BIT a
                    WORD" networks of FC10 (alarm words DB10 ALR)
  dryer_alarms.json AVEVA Edge alarm history (Alarm/*.alh): text, count, first/last day of S0/S1/S2/S3_ALR_BIT[n]
  fc60.txt          text of FC60 ANALOGICAS (the analog scaling), used to check which probe writes where
                    (the whole printout as text, sechoir.txt, can be given instead)

    python extract_dryer.py --dryer 3 --model ../app/machines/DRY_B3/model_base.json --text sources/DRYERS/dryer_text.json \
        --scada sources/DRYERS/dryer_alarms.json --fc60 sources/DRYERS/fc60.txt --out ../app/machines/DRY_B3/machine.json --ip ...

Layout of one dryer (same for S1, S2, S3 – the PLC alarm words of S3, FC10 networks 14-18, give the numbering):
  alarm n  1- 7  air vein 1 (supply): servo protection, cal 0 %, cal 100 %, travel time, position reading, burner lock-out,
                 high duct temperature;  9-15 air vein 2 (supply);  17-23 air vein 3 (recirculation)
  alarm n 33-44  reading errors: humidity 1-4, temperature 1-4, supply duct, recirculation duct, pressure 1-2
  alarm n 49-60  high/low limit: temperature 1-4, pressure 1-2
  alarm n 65-72  fans (protection)
  common (S0, alarms 101-108): 230 V protection, safety relay, kiln hot-air supply duct temperature / pressure
"""
import argparse
import json
import re
from pathlib import Path

VEIN_LABEL = {1: 'Air vein 1 (supply burner)', 2: 'Air vein 2 (supply burner)', 3: 'Air vein 3 (recirculation burner)'}
VA_ALARMS = [  # (offset in the 8-bit block, BITS_EST member, text, severity)
    (1, 'aQM', 'Gas servo protection tripped – air vein {k} (vein cabinet Q2–Q5, SV1)', 'critical'),
    (2, 'aCAL_0', 'Gas servo 0 % calibration alarm – air vein {k}', 'warning'),
    (3, 'aCAL_100', 'Gas servo 100 % calibration alarm – air vein {k}', 'warning'),
    (4, 'aTMX', 'Gas servo travel time exceeded – air vein {k} (Stop/Start to reset)', 'critical'),
    (5, 'aLEC_POS', 'Gas servo position reading error – air vein {k}', 'warning'),
    (6, 'aBLO', 'Burner locked out – air vein {k}', 'critical'),
    (7, 'aTEMP_DUC', 'High duct temperature – air vein {k} ({duct} duct)', 'critical'),
]
FANS = [  # (DB offset, name, label, confirmation input name)
    (61, 'VT_EXT_1', 'Extraction fan 1', 'iS{n}_CFM_VT_EXT_1'), (62, 'VT_EXT_2', 'Extraction fan 2', 'iS{n}_CFM_VT_EXT_2'),
    (63, 'VT_EXT_3', 'Extraction fan 3', 'iS{n}_CFM_VT_EXT_3'), (21, 'VT_IMP_1', 'Supply fan 1', 'iS{n}_CFM_VT_IMP_1'),
    (22, 'VT_IMP_2', 'Supply fan 2', 'iS{n}_CFM_VT_IMP_2'), (31, 'VT_RCP_IMP', 'Kiln hot-air (recovery) supply fan',
                                                             'iS{n}_CFM_VT_IMP_RCP_H'),
    (50, 'VT_RCL', 'Recirculation fans (controller)', None), (51, 'VT_RCL_1', 'Recirculation fan 1', 'iS{n}_CFM_VT_RCL_1'),
    (52, 'VT_RCL_2', 'Recirculation fan 2', 'iS{n}_CFM_VT_RCL_2'), (60, 'VT_EXT', 'Extraction fans (controller)', None),
]
SCADA_FAN_NO = {'VT_IMP_1': 65, 'VT_IMP_2': 66, 'VT_RCP_IMP': 67, 'VT_RCL': 68, 'VT_RCL_2': 69, 'VT_EXT_1': 70,
                'VT_EXT_2': 71, 'VT_EXT_3': 72}

PHRASES = [
    (r'Fallo de la protecciones del se?r[vc]o de gas de la vena de aire (\d)(?: del secadero \d)?\. Armario el[eé]ctri[cv]o de la vena de aire',
     r'Gas servo protection tripped – air vein \1 (vein cabinet'),
    (r'Alarma de calibrado (\d+)% del servo de gas de la vena de aire (\d)(?: del secadero \d)?', r'Gas servo \1 % calibration alarm – air vein \2'),
    (r'Exceso de tiempo del servo de gas de la vena de aire (\d) \(Paro/Marcha para Reset\)',
     r'Gas servo travel time exceeded – air vein \1 (Stop/Start to reset)'),
    (r'Error de lectura de la posicion del servo de gas de la vena de aire (\d)', r'Gas servo position reading error – air vein \1'),
    (r'La vena de aire (\d)(?: del secadero \d)? esta bloqueada', r'Burner locked out – air vein \1'),
    (r'Temperatura alta en el conducto de impulsi[oó]n de los secaderos', 'High temperature – kiln hot-air supply duct'),
    (r'Temperatura baja en el conducto de impulsi[oó]n de los secaderos', 'Low temperature – kiln hot-air supply duct'),
    (r'Presi[oó]n baja en el conducto de impulsi[oó]n de los secaderos', 'Low pressure – kiln hot-air supply duct'),
    (r'Error de lectura de la temperatura del conducto de impulsi[oó]n de los secaderos', 'Reading error – supply duct temperature (common)'),
    (r'Error de lectura del sensor de presi[oó]n del conducto de impulsi[oó]n de los secaderos', 'Reading error – supply duct pressure (common)'),
    (r'Temperatura alta en el conducto de impulsi[oó]n', 'High temperature – supply duct'),
    (r'Temperatura alta en el conducto de recirculaci[oó]n', 'High temperature – recirculation duct'),
    (r'Error de lectura de la humedad (\d)', r'Reading error – humidity \1'),
    (r'Error de lectura de la Temperatu?a (\d)', r'Reading error – temperature \1'),
    (r'Error de lectura de la temperatura del ducto de impulsi[oó]n', 'Reading error – supply duct temperature'),
    (r'Error de lectura de la temperatura del ducto de recirculaci[oó]n', 'Reading error – recirculation duct temperature'),
    (r'Error de lectura de la presi[oó]n (\d)', r'Reading error – pressure \1'),
    (r'Temperatura (alta|baja) en la sonda (\d)(?: del secadero \d)?', lambda m: f'{"High" if m.group(1) == "alta" else "Low"} temperature – probe {m.group(2)}'),
    (r'Presi[oó]n (alta|baja) en el sensor (\d)(?: del secadero \d)?', lambda m: f'{"High" if m.group(1) == "alta" else "Low"} pressure – sensor {m.group(2)}'),
    (r'Fallo protecci[oó]n del ventilador (\d) de impulsi[oó]n', r'Protection tripped – supply fan \1'),
    (r'Fallo protecci[oó]n del ventilador (\d) de extracci[oó]n', r'Protection tripped – extraction fan \1'),
    (r'Fallo protecci[oó]n 230 Vac de la iluminaci[oó]n y ventilaci[oó]n del armario el[eé]ctrico de control',
     '230 VAC protection tripped – lighting and ventilation of the control cabinet'),
    (r'Fallo del rele de seguridad', 'Safety relay fault'),
]


def translate(es):
    t = re.sub(r'^S[_0-9]_?\d{3}\s*:\s*', '', es or '').strip()
    for pat, rep in PHRASES:
        t = re.sub(pat, rep, t)
    return t.replace('hh', '').strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dryer', type=int, required=True, help='1, 2 or 3 (PLC prefix S1/S2/S3 = line B1/B2/B3)')
    ap.add_argument('--model', required=True)
    ap.add_argument('--text', required=True)
    ap.add_argument('--scada', required=True)
    ap.add_argument('--fc60', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--ip', default='')
    a = ap.parse_args()
    n = a.dryer
    S = f'S{n}'
    m = json.loads(Path(a.model).read_text(encoding='utf-8'))
    K = json.loads(Path(a.text).read_text(encoding='utf-8'))
    H = json.loads(Path(a.scada).read_text(encoding='utf-8'))
    fc60 = Path(a.fc60).read_text(encoding='utf-8')
    i0 = fc60.find('[FC60]')                       # the whole printout as text is fine too: keep FC60 only
    if i0 > 0:
        i0 = fc60.rfind('\n', 0, i0) + 1
        mm = re.search(r'\n[^ \n][^\n]*\[(?:FC|FB|DB|OB)\d+\]\n', fc60[i0 + 10:])
        fc60 = fc60[i0:i0 + 10 + mm.start()] if mm else fc60[i0:]
    dbs = K['dbs']
    sym = {v['name']: ad for ad, v in m['symbols'].items()}     # tag name -> address
    findings, read = [], set()

    def finding(sev, title, detail):
        findings.append({'sev': sev, 'title': title, 'detail': detail})

    def r(*ads):
        for x in ads:
            if x:
                read.add(x)

    def mem(db, path):
        return next((x for x in dbs.get(str(db), {}).get('members', []) if x['path'] == path), None)

    def adr(db, path):
        x = mem(db, path)
        if not x:
            return None
        t = x['type']
        if t == 'Bool':
            return f'DB{db}.DBX{x["byte"]}.{x["bit"]}'
        if t in ('Real', 'DInt', 'UDInt', 'DWord', 'Time'):
            return f'DB{db}.DBD{x["byte"]}'
        return f'DB{db}.DBW{x["byte"]}'

    def has_offsets(db):
        return len(dbs.get(str(db), {}).get('members', [])) > 1

    def offsets(db):
        return {x['byte'] for x in dbs[str(db)]['members']}

    # ------------------------------------------------------------------ probes: TEMP DB101, HUM DB102, PRES DB100
    # struct "SONDAS": LEC.R @0, LEC.I @4, LEC.aERR @6.0, CSG.R @8, CSG.I @12, LIM.INF @14, LIM.SUP @16, aINF @18.0, aSUP @18.1
    def sensor(db, b0, key, label, kind, zone, raw_tag=None, unit='°C', in_profile=False):
        assert b0 in offsets(db), f'DB{db} has no member at {b0}'
        s = {'key': key, 'label': label, 'kind': kind, 'zone': zone, 'unit': unit,
             'pv': f'DB{db}.DBW{b0 + 4}', 'pv_real': f'DB{db}.DBD{b0}', 'sp': f'DB{db}.DBW{b0 + 12}',
             'lo': f'DB{db}.DBW{b0 + 14}', 'hi': f'DB{db}.DBW{b0 + 16}', 'err': f'DB{db}.DBX{b0 + 6}.0',
             'a_lo': f'DB{db}.DBX{b0 + 18}.0', 'a_hi': f'DB{db}.DBX{b0 + 18}.1', 'in_profile': in_profile,
             'raw': sym.get(raw_tag) if raw_tag else None}
        r(s['pv'], s['sp'], s['lo'], s['hi'], s['err'], s['a_lo'], s['a_hi'])
        return s

    tb, hb, pb = 20 + (n - 1) * 120, (n - 1) * 80, 20 + (n - 1) * 40
    temps = [sensor(101, tb + (k - 1) * 20, f'T{k}', f'Temperature {k}', 'temp', 'Dryer', f'iw{S}_LEC_TEMP_{k}', in_profile=True)
             for k in range(1, 5)]
    temps += [sensor(101, tb + 80, 'T_SUP', 'Supply duct (after air veins 1–2)', 'temp', 'Ducts', f'iw{S}_LEC_TEMP_IMP'),
              sensor(101, tb + 100, 'T_RCL', 'Recirculation duct (after air vein 3)', 'temp', 'Ducts', f'iw{S}_LEC_TEMP_RCR')]
    hums = [sensor(102, hb + (k - 1) * 20, f'H{k}', f'Humidity {k}', 'hum', 'Dryer', f'iw{S}_LEC_HUM_{k}', '%', True)
            for k in range(1, 5)]
    pres = [sensor(100, pb + (k - 1) * 20, f'P{k}', f'Pressure {k}', 'pres', 'Dryer', f'iw{S}_LEC_PRES_{k}', 'Pa')
            for k in range(1, 3)]
    common = [sensor(101, 0, 'T_HOT', 'Kiln hot-air supply duct temperature (common)', 'temp', 'Common', 'iwS_LEC_TEMP_IMP'),
              sensor(100, 0, 'P_HOT', 'Kiln hot-air supply duct pressure (common)', 'pres', 'Common', 'iwS_LEC_PRES_IMP', 'Pa')]

    # FC60 ANALOGICAS: which analog input is scaled into which probe (copy/paste errors are real findings)
    nets = re.split(r'\nNetwork (\d+):', fc60)
    scaled, wrong = set(), []
    iw_name = {ad: nm for nm, ad in sym.items() if ad.startswith('IW')}
    for i in range(1, len(nets), 2):
        body = nets[i + 1]
        iws = re.findall(r'%IW(\d+)', body)
        if not iws:
            continue
        nm = iw_name.get(f'IW{iws[0]}', '')
        scaled.add(nm)
        for s in temps + hums + pres:
            if s['raw'] == f'IW{iws[0]}':
                db = int(s['pv'][2:5])
                b0 = int(re.search(r'DBW(\d+)', s['pv']).group(1)) - 4
                for d_, t_, o in re.findall(r'%DB(10[012])\.DB([XWD])(\d+)', body):
                    if int(d_) != db or not b0 <= int(o) < b0 + 20:
                        wrong.append((s, f'DB{d_}.DB{t_}{o}'))
    for s in temps + hums + pres + common:
        rawname = next((k for k, v in sym.items() if v == s['raw']), None)
        s['scaled'] = bool(rawname and rawname in scaled)
        s['wrong_writes'] = sorted({w for x, w in wrong if x is s})
        if not s['scaled']:
            s['note'] = (f'not read by the PLC program (FC60 has no network for {rawname or "its input"}) – the value stays 0 '
                         'and its alarms cannot work')

    # ------------------------------------------------------------------ air veins (FB900 VA): gas burner + servo in the air duct
    veins = []
    va_db = {k: int(f'12{n}{k}') for k in (1, 2, 3)}          # S1 1211-1213, S2 1221-1223, S3 1231-1233
    for k, db in va_db.items():
        e = lambda p: adr(db, 'BITS_EST.' + p)      # noqa: E731
        v = {'key': f'VA{k}', 'label': VEIN_LABEL[k], 'db': db, 'duct': 'recirculation' if k == 3 else 'supply',
             'ready': e('RDY'), 'on': e('ON'), 'allowed': e('PRM_MARCHA'), 'duct_mode': e('RGL_DUC'),
             'pid_inc': e('PID_INC'), 'pid_dec': e('PID_DEC'),
             'fire': sym.get(f'q{S}_MARCHA_VA{k}'), 'gas_open': sym.get(f'q{S}_AB_GAS_VA{k}'),
             'gas_close': sym.get(f'q{S}_CE_GAS_VA{k}'), 'reset_out': sym.get(f'q{S}_RST_BLQ_VA{k}'),
             'cfm_in': sym.get(f'i{S}_CFM_VA{k}'), 'lock_in': sym.get(f'i{S}_BLQ_VA{k}'), 'qm_in': sym.get(f'i{S}_QM_VT_VA{k}'),
             'pos': adr(db, 'ACT_POS_0100.R'), 'pos_raw': sym.get(f'iw{S}_LEC_POS_GAS_VENA_{k}'), 'sp': adr(db, 'CSG_0100'),
             'ctrl_pv': adr(db, 'TEMP_CTRL.I') or f'DB{db}.DBW42', 'ctrl_sp': adr(db, 'TEMP_CTRL.CSG.I'),
             'duct_pv': adr(db, 'TEMP_CTRL_DUC.LEC.I'), 'duct_sp': adr(db, 'TEMP_CTRL_DUC.CSG.I'),
             'duct_alarm': adr(db, 'TEMP_ALR_DUC'), 'blocks': adr(db, 'CNT_BLQ'),
             'alarms': {name: e(b) for name, b in (('servo protection', 'aQM'), ('cal 0 %', 'aCAL_0'), ('cal 100 %', 'aCAL_100'),
                                                     ('travel time', 'aTMX'), ('position reading', 'aLEC_POS'),
                                                     ('locked out', 'aBLO'), ('duct too hot', 'aTEMP_DUC')) if e(b)}}
        r(*[x for kk, x in v.items() if isinstance(x, str) and re.match(r'^(DB|I|Q)', x)], *v['alarms'].values())
        veins.append(v)
    running = veins[0]['allowed']

    # ------------------------------------------------------------------ fans
    drives = []
    for off, name, label, cfm in FANS:
        db = n * 1000 + off
        tag = f'{S}_{name}'
        cfm_ad = sym.get(cfm.format(n=n)) if cfm else None
        if str(db) not in dbs:
            continue
        if has_offsets(db) and mem(db, 'BITS_EST.ON'):
            d = {'run_bit': adr(db, 'BITS_EST.ON'), 'fault_bit': adr(db, 'BITS_EST.aFAULT'), 'ready_bit': adr(db, 'BITS_EST.RDY'),
                 'cfm_bit': adr(db, 'BITS_EST.CFM'), 'overload_bit': adr(db, 'BITS_EST.aQUM'), 'auto_bit': adr(db, 'BITS_EST.AUT'),
                 'local_bit': adr(db, 'BITS_EST.CMD_LOC'), 'hz_word': adr(db, 'ACT_01HZ'), 'hz_sp_word': adr(db, 'CSG_01HZ'),
                 'current_word': adr(db, 'Ia_M'), 'source': f'DB{db}'}
        elif cfm_ad:
            d = {'run_bit': cfm_ad, 'fault_bit': None, 'ready_bit': None, 'cfm_bit': cfm_ad, 'overload_bit': None,
                 'auto_bit': None, 'local_bit': None, 'hz_word': None, 'hz_sp_word': None, 'current_word': None,
                 'source': f'input {cfm_ad} (DB{db} has optimized access – not readable)'}
        else:
            continue
        dv = {'tag': tag, 'title': label, 'name': f'{tag} {label}', 'kind': 'db_vt', 'db': db, **d, 'pi': None, 'pq': None,
              'dp_address': None, 'fc': '', 'maybe_disabled': False, 'controller': '(controller)' in label, 'zone': 0}
        if has_offsets(db) and mem(db, 'BITS_EST.PID_INC') and mem(db, 'PID.YMAX'):
            dv['pid_inc_bit'] = adr(db, 'BITS_EST.PID_INC')
        r(*[x for kk, x in dv.items() if kk.endswith(('_bit', '_word')) and x])
        drives.append(dv)

    # ------------------------------------------------------------------ alarms
    scada_live = n == 3            # FC10 packs only S3 (and the common word) into DB10 – S1/S2 words are constant 0
    alarms = []

    def scada(no, prefix=S):
        tag = f'{prefix}_ALR_BIT[{no}]'
        return tag, H['texts'].get(tag, ''), int(H['count'].get(tag, 0)), H['first'].get(tag), H['last'].get(tag)

    def add(no, addr, text, sev, area, group=1, scada_no=None, prefix=S, signals=None, note=None, disabled=False):
        tag, es, cnt, f, l_ = scada(scada_no or no, prefix)
        alarms.append({'no': no, 'group': group, 'addr': addr, 'fc': 'FC10' if (scada_live or prefix == 'S0') else '',
                       'net': 0, 'line': 0, 'text': text,
                       'text2': (f'SCADA {tag}: {es}' if es else (f'SCADA {tag}' if scada_live or prefix == 'S0' else
                                                                    'not in the SCADA (FC10 word fixed at 0)')),
                       'text_source': 'program', 'latched': False, 'possibly_disabled': disabled,
                       'expr': {'t': 'bit', 'a': addr}, 'zone': 0, 'area': area, 'severity': sev,
                       'signals': signals or [addr], 'scada_tag': tag, 'scada_count': cnt, 'scada_first': f, 'scada_last': l_,
                       **({'note': note} if note else {})})
        r(addr)

    for v in veins:
        k = int(v['key'][2])
        for off, b, txt, sev in VA_ALARMS:
            ad = v['alarms'].get({'aQM': 'servo protection', 'aCAL_0': 'cal 0 %', 'aCAL_100': 'cal 100 %', 'aTMX': 'travel time',
                                  'aLEC_POS': 'position reading', 'aBLO': 'locked out', 'aTEMP_DUC': 'duct too hot'}[b])
            if not ad:
                continue
            no = (k - 1) * 8 + off
            sc = 7 if (b == 'aTEMP_DUC' and k == 2) else None       # PLC ORs vein 1 and 2 duct alarms into bit 7
            add(no, ad, txt.format(k=k, duct=v['duct']), sev, 'Burners (air veins)', scada_no=sc)
    for al in alarms:                    # vein 2 duct alarm shares SCADA bit 7 with vein 1: count it once
        if al['no'] == 15 and al['scada_tag'].endswith('[7]'):
            al.update(scada_count=0, text2=al['text2'] + ' (bit shared with air vein 1, history counted there)')
    probe_err = [(33 + i, s) for i, s in enumerate(hums)] + [(37 + i, s) for i, s in enumerate(temps)] + \
                [(43 + i, s) for i, s in enumerate(pres)]
    for no, s in probe_err:
        add(no, s['err'], f'Reading error – {s["label"].lower()}', 'warning', 'Probes & sensors',
            note=s.get('note'), disabled=not s['scaled'])
    for i, s in enumerate(temps[:4] + pres):
        base = 49 + 2 * i
        word = 'temperature' if s['kind'] == 'temp' else 'pressure'
        add(base, s['a_hi'], f'High {word} – {s["label"].lower()}', 'warning', 'Temperatures' if s['kind'] == 'temp' else 'Pressures')
        add(base + 1, s['a_lo'], f'Low {word} – {s["label"].lower()}', 'warning', 'Temperatures' if s['kind'] == 'temp' else 'Pressures')
    for dv in drives:
        nm = dv['tag'][3:]
        if dv.get('overload_bit') and nm in SCADA_FAN_NO:
            add(SCADA_FAN_NO[nm], dv['overload_bit'], f'Protection tripped – {dv["title"].lower()}', 'critical', 'Fans')
    # common word (S0): one CPU, one cabinet, one hot-air duct from the kiln for the three dryers
    cm = [(1, sym.get('iQM_H'), '230 VAC protection tripped – lighting and ventilation of the control cabinet', 'warning', 'Power supply'),
          (2, sym.get('aKASEG'), 'Safety relay fault (dryer cabinet)', 'critical', 'Safety'),
          (3, common[0]['err'], 'Reading error – kiln hot-air supply duct temperature', 'warning', 'Probes & sensors'),
          (4, common[0]['a_hi'], 'High temperature – kiln hot-air supply duct', 'warning', 'Temperatures'),
          (5, common[0]['a_lo'], 'Low temperature – kiln hot-air supply duct', 'warning', 'Temperatures'),
          (6, common[1]['err'], 'Reading error – kiln hot-air supply duct pressure', 'warning', 'Probes & sensors'),
          (7, common[1]['a_hi'], 'High pressure – kiln hot-air supply duct', 'warning', 'Pressures'),
          (8, common[1]['a_lo'], 'Low pressure – kiln hot-air supply duct', 'warning', 'Pressures')]
    for no, ad, txt, sev, area in cm:
        if ad:
            dis = no >= 3
            add(100 + no, ad, txt + ' (common to the 3 dryers)', sev, area, group=2, scada_no=no, prefix='S0',
                note='input of the probe is not read by the PLC (FC60 network with input 0)' if dis else None, disabled=dis)
    alarm_groups = [{'index': 1, 'area': f'Dryer B{n}', 'prefix': 'DB', 'byte0': 0},
                    {'index': 2, 'area': 'Dryers – common', 'prefix': 'DB', 'byte0': 0}]

    # ------------------------------------------------------------------ gas, groups, production, trends
    gdb = {1: 2, 2: 488, 3: 974}[n]
    gas = {'m3': f'DB12.DBD{gdb}', 'pulse_in': sym.get(f'i{S}_CNT_GAS'), 'm3_per_pulse': {1: 0.1, 2: 1.0, 3: 1.0}[n],
           'note': f'FB8 "Counter GAS" (DB{ {1: 7, 2: 23, 3: 27}[n] }): pulses on {sym.get(f"i{S}_CNT_GAS")} × '
                   f'{ {1: 0.1, 2: 1.0, 3: 1.0}[n] } m³ → CONT_GAS.{S}.Gas_ACT_m3 (UDInt) + 30-day history'}
    r(gas['m3'])
    autoarr = {1: 1002, 2: 1003, 3: 1004}[n]
    groups = [{'n': 1, 'title': f'Dryer B{n} running (fans OK, burners allowed)', 'area': 'Dryer', 'auto_run': running,
               'manual_run': None, 'aux_auto': None, 'aux_man': None, 'lamp': None, 'start_horn': None, 'timer': '',
               'block': f'FC{n}03', 'line': 0, 'status_byte': None, 'alarm_groups': [1, 2], 'problem_bits': [],
               'local_bit': None, 'prod_key': 'run_min', 'standby': None, 'no_stall': True,
               'note': f'"{S}_VA1".BITS_EST.PRM_MARCHA – set by FC{n}03 "PERMISO MARCHA VENAS" when the extraction, supply '
                       'and recirculation fans run (2 of 3 extraction fans)'}]
    counters = [{'key': 'run_min', 'label': 'Running (min)', 'kind': 'time', 'addr': running, 'line': 'dryer', 'unit': 'min',
                 'note': 'minutes with the run permission of the air veins (all fans running)'},
                {'key': 'gas_m3', 'label': 'Gas (m³)', 'kind': 'counter', 'addr': gas['m3'], 'line': 'gas', 'unit': 'm³',
                 'note': gas['note']}]
    for v in veins:
        if v['fire']:
            counters.append({'key': f'fire_{v["key"].lower()}', 'label': f'{v["label"]} firing (min)', 'kind': 'time',
                             'addr': v['fire'], 'line': 'burners', 'unit': 'min', 'note': f'burner start output {v["fire"]}'})
    production = {'counters': counters, 'primary': ['run_min'], 'kpi_label': 'Running', 'plc_counters': [], 'formats': {}}
    trend_points = {}
    for s in temps + hums + pres + common:
        trend_points[f'{s["kind"][0].upper()}.{s["key"]}'] = [s['pv'], 'int']
    for s in temps[:4] + hums:
        trend_points[f'{s["kind"][0].upper()}.{s["key"]}.sp'] = [s['sp'], 'int']
    for v in veins:
        trend_points[f'{v["key"]}.pos'] = [v['pos'], 'real']
        trend_points[f'{v["key"]}.duct'] = [v['duct_pv'], 'int']
        trend_points[f'{v["key"]}.duct_sp'] = [v['duct_sp'], 'int']
        trend_points[f'{v["key"]}.ctrl'] = [v['ctrl_pv'], 'int']       # burner control temperature and its setpoint
        trend_points[f'{v["key"]}.ctrl_sp'] = [v['ctrl_sp'], 'int']
    trend_points['gas.m3'] = [gas['m3'], 'int']

    # ------------------------------------------------------------------ findings
    finding('critical', 'Before connecting: PUT/GET on the dryer CPU',
            'CPU properties → Protection & Security → Connection mechanisms → tick "Permit access with PUT/GET communication '
            f'from remote partner" and download. Connection: {a.ip or "IP to be set"}, rack 0, slot 1 (S7-1500). The same CPU '
            'runs the three dryers; BrickMon opens one connection per dryer (3 in total – an S7-1500 accepts many more).')
    if n in (1, 2):
        finding('critical', f'Dryer B{n} alarms never reach the SCADA',
                f'In FC10 ALARMAS the alarm words of dryer {n} (ALR.GRUAL[{4 + (n - 1) * 5}…{8 + (n - 1) * 5}], DB10.DBW'
                f'{6 + (n - 1) * 10}…{14 + (n - 1) * 10}) have every input wired to the constant 0. Burner lock-outs, gas servo '
                f'faults, probe failures and limit alarms of dryer B{n} are computed in the PLC but never shown or logged by '
                f'the AVEVA SCADA (the history has S{n} alarms only from the commissioning day '
                f'{min((v for k, v in H["first"].items() if k.startswith(S)), default="–")}). BrickMon reads the same status '
                f'bits directly from the air-vein, probe and fan data blocks, so B{n} gets the same {len(alarms)} alarms as B3.')
    else:
        finding('info', 'Dryer B3 alarms', 'FC10 packs the B3 alarms into DB10 (ALR.GRUAL[14…18]) for the SCADA. BrickMon '
                                           'reads the same status bits directly in the air-vein, probe and fan DBs and keeps '
                                           'the SCADA alarm number (S3_ALR_BIT[n]) and its history count on every alarm.')
    hist = sorted(((al['scada_count'], al) for al in alarms if al['scada_count']), key=lambda x: -x[0])
    if hist:
        span = f'{min(al["scada_first"] for _, al in hist)} – {max(al["scada_last"] for _, al in hist)}'
        finding('warning' if n == 3 else 'info', f'Alarm history in the SCADA ({span})',
                '; '.join(f'{al["text"]} – {c}×' for c, al in hist[:12]) +
                ('. The duct high-temperature alarm and the humidity 4 / temperature 4 / pressure 1 reading errors are '
                 'chronic: check those probes and their wiring first.' if n == 3 else ''))
    bad_probe = [s for s in temps + hums + pres if s['wrong_writes']]
    if bad_probe:
        finding('warning', 'Copy/paste errors in FC60 (analog scaling) touch this dryer',
                '; '.join(f'{s["label"]}: FC60 writes into {", ".join(s["wrong_writes"])}' for s in bad_probe) +
                '. Effects: ' + ({1: 'a reading error of temperature 2, 3 or 4 is signalled as temperature 1 (DB101.DBX26.0); '
                                     'the REAL value of pressure 1 (DB100.DBD20) is overwritten by dryer B2\'s pressures.',
                                  2: 'a reading error of temperature 2, 3 or 4 sets the error bit of dryer B3 temperature 1 '
                                     '(DB101.DBX266.0) – the SCADA then shows "B3 temperature 1 reading error" for a B2 probe; '
                                     'the REAL values of B2 pressures 1 and 2 are written into B1 pressure 1 (DB100.DBD20) and '
                                     'their own REALs never update.',
                                  3: ''}[n]) + ' BrickMon uses the integer values (.LEC.I), which FC60 writes correctly.')
    if n == 3:
        finding('warning', 'Dryer B3 "temperature 1 reading error" can come from dryer B2',
                'FC60 networks 13, 15, 16 (B2 temperatures 2–4) write their reading-error bit into DB101.DBX266.0 = B3 '
                'temperature 1. When that alarm appears in the SCADA, check B2 probes 2–4 too.')
    unscaled = [s for s in temps + hums + pres if not s['scaled']]
    if unscaled:
        finding('warning', f'{len(unscaled)} probe(s) never read by the PLC program',
                '; '.join(f'{s["label"]} ({s["raw"]})' for s in unscaled) +
                '. FC60 ANALOGICAS has no network for this input, so the value stays 0 in DB101. '
                + (f'FC{n}06 (air vein 3, recirculation burner) uses this temperature: with 0 °C the burner never reaches '
                   'its duct temperature limit and only the dryer temperature stops it. Check on site whether the probe is '
                   'fitted and add the scaling network.' if any(s['key'] == 'T_RCL' for s in unscaled) else ''))
    finding('warning', 'Common hot-air duct probes are not read',
            'FC60 networks 6 and 28 (supply duct pressure and temperature, common to the 3 dryers) have their input wired to the '
            'constant 0 instead of IW130 / IW162. The values stay 0, so the common alarms S__003…S__008 (seen in the SCADA '
            'only during commissioning, 2025-09-06…08) can no longer work. BrickMon lists them as "disabled in the PLC".')
    finding('warning', 'Automatic start sequence switched off (FC2 not called)',
            'OB1 line 7 "// CALL 06 - AUTO_ARRAQUE" is commented out. The SCADA Start/Stop buttons of the dryers (SCA_RUN_Sx / '
            'SCA_STP_Sx, M105–M107) and the "start active" indications (INI_RUN_Sx, RUN_ON_Sx) therefore do nothing; fans are '
            'started from their own faceplates. FC2 also has copy errors (dryer 1 network starts dryer 3 fans, dryer 2 uses '
            'the dryer 1 buttons) and the countdowns TtoRUN_S1/S2/S3 are MW108/MW109/MW110 – overlapping words. Fix all '
            'three before switching it back on.')
    finding('info', 'SCADA screen of dryer 3 shows dryer 1 values',
            'In "Variables Driver Secadero.xlsx" the tags S3_Hum[1…4], S3_Marcha/Paro_Secadero, S3_ArranqueActivoSecadero and '
            'S3_InicioArranqueSecadero point to HUM.S1.x / SCA_RUN_S1 / SCA_STP_S1 / RUN_ON_S1 / INI_RUN_S1 (dryer 1). '
            'Humidity on the B3 screen is therefore B1\'s humidity.')
    finding('info', 'Gas meter factor',
            'FB8 "Counter GAS": dryer 1 uses 0.1 m³ per pulse, dryers 2 and 3 use 1.0 m³ per pulse. If the three meters are '
            'the same model, one setting is wrong (factor 10 on B1 or on B2/B3). BrickMon logs CONT_GAS.Sx.Gas_ACT_m3 as the '
            'PLC computes it.')
    opt = [dv['title'] for dv in drives if 'optimized' in dv['source']]
    if opt:
        finding('info', f'{len(opt)} fan data blocks with optimized access',
                ', '.join(opt) + f': their DBs (S{n}_VT_…) have no fixed offsets, so they cannot be read over PUT/GET. '
                'BrickMon shows these fans from their run-confirmation input only (no speed, no fault bit).')
    finding('info', 'Annulled blocks still in the alarm word', 'FC191 S_RM_DIL_RCP (dilution damper) and FC192 '
            'S_VT_RCP_IMP_H (kiln hot-air fan) are not called any more, but their alarm bits (S0 word 1 bit 9, word 2) are '
            'still packed into DB10: they are frozen at their last value. BrickMon does not use them.')
    finding('info', 'How this program was read',
            f'TIA Portal printout (377 pages) and the PLC tag table: {len(K["blocks"])} blocks, {len(dbs)} data blocks with '
            f'{sum(len(d["members"]) for d in dbs.values())} members read with their offsets. Alarm texts come from the PLC '
            'status bits (translated, the SCADA alarm number and history kept). The burner logic (FB900 VA, SCL) was read: '
            'a vein fires when it is ready, the fans run and the temperature is below setpoint + stop margin; it regulates on '
            'the duct temperature while the dryer is more than 0.5 °C below setpoint.')

    machine = {
        'machine': {'id': f'DRY_B{n}', 'name': f'Dryer B{n}', 'group': f'B{n}', 'type': 'dryer',
                    'description': f'Dryer of line B{n} (PLC prefix {S}): 4 temperature + 4 humidity probes, 2 pressures, '
                                   'supply and recirculation duct temperatures, 3 gas air veins (2 supply, 1 recirculation) '
                                   'with modulating gas servo, extraction / supply / recirculation fans, gas meter. Hot air '
                                   'from the kiln through a common supply duct. One S7-1500 for the three dryers.'},
        'plc': {'cpu': 'S7-1500 (TIA Portal) – dryers S1/S2/S3', 'ip': a.ip, 'rack': 0, 'slot': 1, 'mpi': None,
                'watchdog_ms': None, 'step7': 'TIA Portal', 'profibus_baud': None},
        'shifts': {'source': 'plant shifts (the dryer PLC has no shift logic)', 'starts': ['05:00', '13:00', '21:00']},
        'production': production,
        'dryer': {'n': n, 'prefix': S, 'chart_groups': [[0, 1], [2]], 'running': running, 'temps': temps, 'hums': hums, 'pressures': pres, 'common': common,
                  'veins': veins, 'gas': gas, 'autoarr_db': autoarr, 'read': sorted(read)},
        'trend_points': trend_points,
        'clock': {}, 'clock_bytes': [], 'log_dbs': ['10'], 'ob_faults': [], 'scan_time': {'last': 'MW50'},
        'energy': None, 'power_safety': [], 'extra_alarms': [], 'cycle_counters': {}, 'reset': {'pb': [], 'bit': None},
        'alarm_groups': alarm_groups, 'alarms': sorted(alarms, key=lambda x: x['no']), 'groups': groups, 'drives': drives,
        'cylinders': [], 'encoders': [], 'robots': [], 'timers': [],
        'network': {'profibus': [], 'profibus_symbol_only': [], 'profinet': [], 'baud': None, 'mpi_partners': []},
        'io': sorted([{'addr': ad, 'name': v['name'], 'comment': v.get('comment', ''), 'spare': False}
                      for ad, v in m['symbols'].items() if re.match(r'^[IQ]\d+\.\d$', ad) and
                      not re.match(r'^[iq](res|w)', v['name']) and
                      not (re.match(r'^[iq]S[123]_', v['name']) and not v['name'][1:4] == f'{S}_')],
                     key=lambda x: (x['addr'][0], float(x['addr'][1:]))),
        'not_called_blocks': [],
        'findings': sorted(findings, key=lambda f: {'critical': 0, 'warning': 1}.get(f['sev'], 2)),
        'sequence_bits': [],
    }
    machine['counts'] = {'alarms': len(alarms), 'probes': len(temps) + len(hums) + len(pres), 'veins': len(veins),
                         'fans': len(drives), 'io': len(machine['io']), 'scada_history_alarms': len(hist),
                         'probes_not_scaled': len(unscaled)}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(machine, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'DRY_B{n}', json.dumps(machine['counts']), 'findings', len(findings), 'read', len(read))


if __name__ == '__main__':
    main()
