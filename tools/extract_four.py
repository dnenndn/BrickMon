"""Four1 (gas tunnel kiln, S7-1500, TIA Portal) -> machine.json for BrickMon.

Sources (tools/sources/FOUR1/):
  model_base.json  tia_pdf_model.py on the program printout + PLC tag table (LAD/STL networks, symbols, calls)
  kiln_text.json   tia_db_text.py on the same printout as text: every DB member with its offset, the SCL source,
                   the FBD "BIT a WORD" networks that pack the alarms (FC10 -> DB10 ALR, FC11 -> DB11 AVI)
  h1_alarms.json   AVEVA Edge SCADA alarm history (Alarm/*.alh, 2022-2026): text and occurrences of every
                   H1_ALR_BIT[n] / H1_AVI_BIT[n]; n = (alarm word - 1) * 16 + bit + 1

    python extract_four.py --model ../app/machines/FOUR1/model_base.json --text sources/FOUR1/kiln_text.json \
        --scada sources/FOUR1/h1_alarms.json --out ../app/machines/FOUR1/machine.json --ip 10.100.42.1
"""
import argparse
import json
import re
from pathlib import Path

# ----------------------------------------------------------------------------- Spanish SCADA texts -> English
PHRASES = [
    (r'No ha hecho la impulsi[oó]n \(Tiempo excesivo transcurrido desde la orden de impulsi[oó]n\)',
     'No push done (too long since the push order)'),
    (r'Hay alg[uú]n quemador bloqueado?r? en el grupo del? (?:los )?quemadores? ', 'A burner is locked out in burner group '),
    (r'Temperatura por debajo de la m[ií]nima de encendido del quemador', 'Temperature below minimum ignition temperature, burner'),
    (r'Temperatura de inflamacion', 'Ignition temperature'),
    (r'Error de lectura de la temperatura', 'Temperature reading error'),
    (r'Error de lectura del sensor de presi[oó]n', 'Pressure sensor reading error'),
    (r'Error Lectura Temperatura', 'Temperature reading error'),
    (r'Fallo de la presi[oó]n de aire', 'Air pressure fault'),
    (r'Fallo de la presi[oó]n de gas', 'Gas pressure fault'),
    (r'Fallo de la protecci[oó]n del registro motorizado', 'Motor protection fault, motorised damper'),
    (r'Fallo (?:de la )?protecci[oó]n (?:de los|de las|del|de la|de)\b', 'Protection tripped:'),
    (r'Fallo de la tensi[oó]n', 'Supply fault'),
    (r'Fallo Comunicaci[oó]n', 'Communication fault'),
    (r'Fallo comunicaciones con el PLC de la Movimentaci[oó]n', 'Communication fault with the handling PLC'),
    (r'Fallo del variador del ventilador', 'Drive fault, fan'),
    (r'Fallo Rel[eé] de Seguridad Horno', 'Kiln safety relay fault'),
    (r'Fallo Rampa de GAS', 'Gas train fault'),
    (r'Presostato de? ?Gas', 'Gas pressure switch'),
    (r'Presostato de Aire', 'Air pressure switch'),
    (r'Magnetot[eé]rmico', 'Circuit breaker'),
    (r'Esta activado el by-pass de(?:l| los)', 'Bypass active:'),
    (r'El selector del armario que selecciona el variador de(?:l| los)', 'Cabinet selector for the drive of'),
    (r'esta en posici[oó]n 0', 'is in position 0'),
    (r'El quemador (\d) del lateral (\d) esta bloqueado', r'Side burner \2.\1 locked out'),
    (r'Bloqueo Quemador (\d) Lateral Zona (\d)', r'Side burner \1 zone \2 locked out'),
    (r'Temperatura (?:alta|Alta)', 'High temperature'),
    (r'Temperatura (?:baja|Baja)', 'Low temperature'),
    (r'Presi[oó]n (?:alta|Alta)', 'High pressure'),
    (r'Presi[oó]n (?:baja|Baja)', 'Low pressure'),
    (r'en (?:en )?(?:el |la |los )?', 'in '),
    (r'de los quemadores laterales', 'of the side burners'),
    (r'los quemadores laterales', 'the side burners'),
    (r'quemadores laterales', 'side burners'),
    (r'(?:del |el )?quemador(?:es)? vertical', 'vertical burner'),
    (r'Quemadores Vertical', 'vertical burners'),
    (r'(?:del |el )?quemador(?:es)? ICVs?', 'burner ICV'),
    (r'Quemador(?:es)? ICV', 'burners ICV'),
    (r'(?:la )?zona de quemadores del lateral', 'side burner zone'),
    (r'(?:del )?grupo de quemadores', 'burner group'),
    (r'de autoencendido', 'self-ignition'),
    (r'(?:del |la |el )?enfriamiento r[aá]pido', 'rapid cooling'),
    (r'(?:del |la |el )?enfriamiento', 'cooling'),
    (r'(?:del |la |el )?precalentamiento', 'preheating'),
    (r'(?:del |el )?conducto de recuperaci[oó]n', 'recovery duct'),
    (r'(?:de |la |el )?recuperaci[oó]n', 'recovery'),
    (r'(?:de la |la )?extracci[oó]n de (?:la )?b[oó]veda', 'roof extraction'),
    (r'(?:de la |la )?extracci[oó]n de(?:l)? foso', 'pit extraction'),
    (r'Extraccion del Foso', 'pit extraction'),
    (r'(?:de la |la )?impul(?:a)?si[oó]n de(?:l)? foso', 'pit supply'),
    (r'(?:de la |la )?impul(?:a)?si[oó]n de (?:la )?b[oó]veda', 'roof supply'),
    (r'(?:de )?impulsi[oó]n de(?:l)? foso', 'pit supply'),
    (r'(?:de la |la )?b[oó]veda', 'roof'),
    (r'B[oó]veda', 'roof'),
    (r'(?:de )?equilibrio', 'balance'),
    (r'(?:del |el )?tiro', 'draught'),
    (r'ventilador(?:es)? de(?:l)? ', 'fan '),
    (r'ventilador(?:es)?', 'fans'),
    (r'Ventil?d?ador', 'fan'),
    (r'recirculador', 'recirculation'),
    (r'contravec', 'counter-current'),
    (r'servos de aire', 'air servos'),
    (r'Lateral Zona', 'side zone'),
    (r'lateral(?:es)?', 'side'),
    (r'Izquierdo|izquierdo', 'left'),
    (r'derechos?|Derecho', 'right'),
    (r'(?:de la |la )?tensi[oó]n a', 'supply'),
    (r'maniobra', 'control circuit'),
    (r'(?:en )?(?:el )?armario (?:del? )?control', 'in the control cabinet of the'),
    (r'armario', 'cabinet'),
    (r'el[eé]ctrico', 'electrical'),
    (r'viejo', 'old'),
    (r'comunicaci[oó]n', 'communication'),
    (r'grupo', 'group'),
    (r'extracci[oó]n', 'extraction'),
    (r'[Qq]uemadores', 'burners'),
    (r'[Qq]uemador', 'burner'),
    (r'\bFallo\b', 'Fault'),
    (r'\bcon\b', 'with'),
    (r'\bde\b|\bdel\b|\bla\b|\blos\b|\bel\b|\bal\b', ''),
    (r'\bin in\b', 'in'),
    (r'\by\b', 'and'),
]


def translate(es):
    t = es
    for pat, rep in PHRASES:
        t = re.sub(pat, rep, t)
    t = re.sub(r'\s{2,}', ' ', t).strip(' :')
    return t[:1].upper() + t[1:] if t else t


# SCADA text keyword -> fragments that the PLC signals behind the bit must contain (consistency check)
EXPECT = [      # first matching rule decides (most specific first)
    (r'selector', ('SA_',)), (r'by-pass', ('SA_', 'VF')), (r'lectura', ('aERR', 'LEC', 'ERR')),
    (r'no ha hecho la impulsi', ('IMP',)), (r'(?:fallo|falla) del variador', ('aFAULT', 'FAULT')),
    (r'debajo de la m[ií]nima|inflamaci', ('MIN_ENC', 'INFL')), (r'temperatura alta', ('TEMP_ALTA', 'aSUP', 'SUP')),
    (r'temperatura baja', ('TEMP_BAJA', 'aINF', 'INF', 'LIM')), (r'presi[oó]n alta|presi[oó]n baja', ('LIM', 'aSUP', 'aINF', 'PRES')),
    (r'presi[oó]n de aire|presostato de aire', ('SP_AIR',)), (r'presi[oó]n de gas|presostato (?:de )?gas', ('SP_GAS',)),
    (r'bloque', ('BLO',)), (r'protecci[oó]n del (?:ventilador|registro)', ('QUM', 'aQM', 'QM_')),
    (r'24 ?vdc', ('24V',)), (r'24 ?vac', ('24VAC',)), (r'rampa', ('RMP',)), (r'comunicaci', ('COM',)),
]


def consistent(es, names):
    """False when the SCADA text clearly describes something else than the PLC signals packed into the bit."""
    if not es or not names:
        return True
    low, sig = es.lower(), ' '.join(names).upper()
    for pat, frags in EXPECT:
        if re.search(pat, low):
            if not any(f.upper() in sig for f in frags):
                return False
            break
    m = re.search(r'\bicv ?(\d+)', low)
    if m and re.search(r'ICV\d', sig) and f'ICV{m.group(1)}' not in sig.replace('_', ''):
        return False
    return True


def strip_prefix(msg):
    return re.sub(r'^(F1_\d+|AH\d+)\s*:?\s*', '', msg or '').strip()


# ----------------------------------------------------------------------------- what the parts of the kiln are
PROBE_LABEL = {
    'TIRO_1': 'Draught 1 (flue gas)', 'TIRO_2': 'Draught 2 (flue gas)',
    'PREC_1': 'Preheating 1', 'PREC_2': 'Preheating 2', 'PREC_3': 'Preheating 3', 'PREC_4': 'Preheating 4',
    'FOCL1': 'Side burners 1', 'FOCL2': 'Side burners 2', 'FOCV1': 'Vertical burners 1', 'FOCV2': 'Vertical burners 2',
    'ENFR': 'Rapid cooling 1', 'ENFR_aux_1': 'Rapid cooling 2', 'ENFR_aux_2': 'Rapid cooling 3',
    'ENF_1': 'Cooling 1', 'ENF_2': 'Cooling 2', 'ENF_3': 'Cooling 3', 'ENF_4': 'Cooling 4', 'ENF_5': 'Cooling 5',
    'RCP_CND': 'Recovery duct', 'BOV_EXT': 'Roof extraction', 'FOSO_IMP': 'Pit supply', 'FOSO_EXT': 'Pit extraction',
    'BOV_IMP': 'Roof supply', 'BOV': 'Roof',
}
PROFILE = ['TIRO_1', 'TIRO_2', 'PREC_1', 'PREC_2', 'PREC_3', 'PREC_4', 'FOCL1', 'FOCL2', 'FOCV1', 'FOCV2'] + \
          [f'ICV{i}' for i in range(1, 11)] + ['ENFR', 'ENFR_aux_1', 'ENFR_aux_2', 'ENF_1', 'ENF_2', 'ENF_3', 'ENF_4', 'ENF_5']
ZONE = {'TIRO': 'Preheating', 'PREC': 'Preheating', 'FOCL': 'Firing', 'FOCV': 'Firing', 'ICV': 'Firing',
        'ENFR': 'Rapid cooling', 'ENF_': 'Cooling'}
PRES_LABEL = {'TIRO_1': 'Draught 1', 'TIRO_2': 'Draught 2', 'QLAT_IZQ': 'Side burners air, left',
              'QLAT_DRC': 'Side burners air, right', 'EQL': 'Balance (equilibrium)', 'RCP': 'Recovery',
              'FOSO_EXT': 'Pit extraction', 'BOV_EXT': 'Roof extraction'}
FAN_LABEL = {
    'VT_TIRO': 'Draught fans (controller)', 'VT_TIRO_1': 'Draught fan 1', 'VT_TIRO_2': 'Draught fan 2',
    'VT_RCP': 'Recovery fan', 'VT_BOV_IMP': 'Roof supply fans (controller)', 'VT_BOV_IMP_1': 'Roof supply fan 1',
    'VT_BOV_IMP_2': 'Roof supply fan 2', 'VT_BOV_EXT': 'Roof extraction fan',
    'VT_CTRVEC': 'Counter-current fans (controller)', 'VT_FOSO_IMP': 'Pit supply fans (controller)',
    'VT_FOSO_IMP_1': 'Pit supply fan 1', 'VT_FOSO_IMP_2': 'Pit supply fan 2', 'VT_FOSO_EXT': 'Pit extraction fan',
    'VT_QLAT_IZQ': 'Side burners air fan, left', 'VT_QLAT_DRC': 'Side burners air fan, right',
    'VT_FOCV1': 'Vertical burners 1 air fan', 'VT_FOCV2': 'Vertical burners 2 air fan',
}
DAMPER_LABEL = {'RM_TIRO_1': 'Draught damper 1', 'RM_TIRO_2': 'Draught damper 2', 'RM_ENFR_1': 'Rapid-cooling damper 1',
                'RM_ENFR_2': 'Rapid-cooling damper 2', 'RM_ENFR_3': 'Rapid-cooling damper 3', 'RM_SCP': 'Recovery damper (SCP)'}
# Danfoss drives on PROFIBUS (FC5 "DanffosProfibusDriver"): their status word arrives in cvH (DB44). The program only uses
# running / fault; bits 7 warning, 14 current/torque limit, 15 thermal warning are free for an early overload warning.
DANFOSS_STATUS = {'VT_TIRO_1': 'DB44.DBW0', 'VT_TIRO_2': 'DB44.DBW4', 'VT_RCP': 'DB44.DBW8', 'VT_CTRVEC': 'DB44.DBW12',
                  'VT_BOV_IMP': 'DB44.DBW16', 'VT_FOSO_IMP': 'DB44.DBW20'}
ICV_DB = {1: 811, 2: 812, 3: 13, 4: 14, 5: 15, 6: 16, 7: 17, 8: 18}
FOC_DB = {'FOCL1': 111, 'FOCL2': 121, 'FOCV1': 191, 'FOCV2': 196}
FOC_LABEL = {'FOCL1': 'Side burners 1', 'FOCL2': 'Side burners 2', 'FOCV1': 'Vertical burners 1', 'FOCV2': 'Vertical burners 2'}


def fan_label(name):
    if name in FAN_LABEL:
        return FAN_LABEL[name]
    m = re.match(r'VT_ICV(\d+)$', name)
    if m:
        return f'Burner ICV{m.group(1)} combustion air fan'
    m = re.match(r'VT_CTRVEC_(\d)$', name)
    if m:
        return f'Counter-current fan {m.group(1)}'
    m = re.match(r'VT_RCL_(\d)$', name)
    if m:
        return f'Recirculation fan {m.group(1)}'
    m = re.match(r'VT_ENFR_(\d)$', name)
    if m:
        return f'Rapid-cooling fan {m.group(1)}'
    return name


def area_of(text, sigs):
    s = (text + ' ' + ' '.join(sigs)).lower()
    for key, area in (('push', 'Pusher'), ('impul', 'Pusher'), ('reading error', 'Probes & sensors'),
                      ('aerr', 'Probes & sensors'), ('icv', 'Burners ICV'), ('vertical', 'Vertical burners'),
                      ('focv', 'Vertical burners'), ('side', 'Side burners'), ('focl', 'Side burners'),
                      ('qlat', 'Side burners'), ('damper', 'Dampers'), ('rm_', 'Dampers'), ('fan', 'Fans'),
                      ('vt_', 'Fans'), ('drive', 'Fans'), ('temperature', 'Temperatures'), ('pressure', 'Pressures'),
                      ('pres', 'Pressures'), ('gas', 'Gas & safety'), ('safety', 'Gas & safety'),
                      ('communication', 'Communication'), ('supply', 'Power supply'), ('qm_', 'Power supply')):
        if key in s:
            return area
    return 'General'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', required=True)
    ap.add_argument('--text', required=True)
    ap.add_argument('--scada', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--ip', default='')
    ap.add_argument('--kiln', type=int, default=1, help='kiln number: 1 = Four1 (SCADA tags H1_), 2 = Four2 (H2_)')
    ap.add_argument('--plc300', help='text of the old S7-300 program that reads the analog cards (Four2: four2-311)')
    a = ap.parse_args()
    n_k = a.kiln
    m = json.loads(Path(a.model).read_text(encoding='utf-8'))
    K = json.loads(Path(a.text).read_text(encoding='utf-8'))
    H = json.loads(Path(a.scada).read_text(encoding='utf-8'))
    S = m['symbols']
    dbs = K['dbs']
    findings = []

    def finding(sev, title, detail):
        findings.append({'sev': sev, 'title': title, 'detail': detail})

    def mem(db, path):
        return next((x for x in dbs[str(db)]['members'] if x['path'] == path), None)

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

    def db_no(name):
        return next((k for k, d in dbs.items() if d['name'] == name), None)

    read = set()

    def r(*ads):
        for x in ads:
            if x:
                read.add(x)
        return ads[0] if len(ads) == 1 else ads

    # ------------------------------------------------------------------ alarms (DB10 ALR) and warnings (DB11 AVI)
    alarms, extra, scada_stats, mismatch, retired = [], [], [], [], []
    for fc, db, kind in (('FC10', 10, 'ALR'), ('FC11', 11, 'AVI')):
        for net in K['bitwords'].get(fc, []):
            mw = re.match(rf'DB{db}\.DBW(\d+)', net.get('word') or '')
            if not mw:
                continue
            w = int(mw.group(1)) // 2 + 1                       # GRUAL[w], 1-based
            bits = {b['bit']: b for b in net['bits']}
            for b in range(16):
                idx = (w - 1) * 16 + b + 1
                tag = f'H{n_k}_{kind}_BIT[{idx}]'
                es = strip_prefix(H['texts'].get(tag, ''))
                sig = bits.get(b, {}).get('signals', [])
                if not es and not sig:
                    continue
                addr = f'DB{db}.DBX{(w - 1) * 2 + (0 if b >= 8 else 1)}.{b % 8}'
                names = [re.sub(r'(?<=[A-Za-z])0+$', '', re.sub(r'^\d+(?=[A-Za-z])', '', s_['sym'])) or s_['addr'] for s_ in sig]
                const0 = not sig and bits.get(b, {}).get('const') in ('0', 'false')
                n_hist0 = int(H['count'].get(tag, 0))
                if const0:              # bit fixed at 0 in the program: an old SCADA text that can no longer fire
                    if n_hist0:
                        retired.append((n_hist0, idx, es))
                    continue
                ok = consistent(es, names)
                if not ok:
                    mismatch.append((idx, es, names))
                text = translate(es) if es and ok else ('Signal ' + ' + '.join(names) +
                                                        (f' (SCADA text "{translate(es)}" does not match)' if es else ''))
                area = area_of(text, names)
                n_hist = int(H['count'].get(tag, 0))
                if n_hist:
                    scada_stats.append((n_hist, tag, text, H['first'].get(tag), H['last'].get(tag)))
                expr = {'t': 'or', 'c': [{'t': 'bit', 'a': s_['addr']} for s_ in sig]} if len(sig) > 1 else \
                    ({'t': 'bit', 'a': sig[0]['addr']} if sig else {'t': 'bit', 'a': addr})
                r(addr)
                if kind == 'ALR':
                    sev = 'warning' if area == 'Probes & sensors' else 'critical'
                    alarms.append({'no': idx, 'group': w, 'addr': addr, 'fc': fc, 'net': net['net'], 'line': 0,
                                   'text': text, 'text2': f'F{n_k}_{idx:03d} {es}' if es else f'derived from {fc} network {net["net"]}',
                                   'text_source': 'SCADA' if es and ok else 'program', 'latched': False,
                                   'possibly_disabled': False, 'expr': expr, 'zone': 0, 'area': area,
                                   'severity': sev, 'signals': names, 'scada_count': n_hist})
                else:
                    extra.append({'key': f'AVI{idx:03d}', 'addr': addr, 'text': f'W{idx:03d} {text}', 'area': area,
                                  'severity': 'warning', 'notify': False, 'signals': names, 'scada_count': n_hist})
    alarm_groups = [{'index': w, 'area': f'Alarm word {w}', 'prefix': 'DB10.DBX', 'byte0': (w - 1) * 2}
                    for w in sorted({al['group'] for al in alarms})]

    # ------------------------------------------------------------------ temperature probes (DB101 TEMP), pressures (DB100)
    def sensors(db, labels, profile=()):
        out = []
        for x in dbs[str(db)]['members']:
            if x['path'].count('.') or x['type'] not in ('SONDAS_TEM‐PyPRES', 'SONDAS_TEMPyPRES') and not x['type'].startswith('SONDAS'):
                continue
            n_, b0 = x['path'], x['byte']
            zone = next((z for p_, z in ZONE.items() if n_.startswith(p_)), 'Auxiliary')
            s = {'key': n_, 'label': labels.get(n_) or (f'Firing {n_}' if n_.startswith('ICV') else n_), 'zone': zone,
                 'pv': f'DB{db}.DBD{b0}', 'sp': f'DB{db}.DBD{b0 + 8}', 'lo': f'DB{db}.DBW{b0 + 14}',
                 'hi': f'DB{db}.DBW{b0 + 16}', 'err': f'DB{db}.DBX{b0 + 6}.0', 'a_lo': f'DB{db}.DBX{b0 + 18}.0',
                 'a_hi': f'DB{db}.DBX{b0 + 18}.1', 'in_profile': n_ in profile,
                 'order': profile.index(n_) if n_ in profile else 100 + len(out)}
            r(s['pv'], s['sp'], s['lo'], s['hi'], s['err'], s['a_lo'], s['a_hi'])
            out.append(s)
        return sorted(out, key=lambda s: s['order'])

    probes = sensors(101, PROBE_LABEL, PROFILE)
    pressures = sensors(100, PRES_LABEL)
    # the analog card word of each probe (ciwH, DB19): 0 or 32767 means a broken wire
    ciw = {x['path'].replace('iLEC_TEMP_', '').upper(): x['byte'] for x in dbs['19']['members'] if x['path'].startswith('iLEC_TEMP_')}
    for s in probes:
        k = s['key'].upper()
        if k in ciw:
            s['raw'] = f'DB19.DBW{ciw[k]}'

    # ------------------------------------------------------------------ burners
    burners = []
    for i, db in ICV_DB.items():
        f = {k: adr(db, k) for k in ('Etapa', 'Estado', 'Habilitar', 'Preparado', 'EV_General', 'EV_Pulsos', 'aMIN_ENC',
                                     'aTEMP_BAJA', 'aTEMP_ALTA', 'aSP_AIR', 'aVel', 'a24V', 'CSG_VEL', 'Temp_Dif')}
        r(*[v for v in f.values() if v])
        burners.append({'key': f'ICV{i}', 'label': f'Burner group ICV{i} (roof, pulse firing)', 'kind': 'icv', 'db': db,
                        'probe': f'ICV{i}', 'fan': f'VT_ICV{i}', 'stage': f['Etapa'], 'state': f['Estado'],
                        'enabled': f['Habilitar'], 'ready': f['Preparado'], 'gas_valve': f['EV_General'],
                        'pulse_valve': f['EV_Pulsos'], 'speed_sp': f['CSG_VEL'], 'diff': f['Temp_Dif'],
                        'alarms': {'below ignition': f['aMIN_ENC'], 'low temp.': f['aTEMP_BAJA'], 'high temp.': f['aTEMP_ALTA'],
                                   'air pressure': f['aSP_AIR'], 'fan speed': f['aVel'], '24 V': f['a24V']}})
    for key, db in FOC_DB.items():
        e = lambda p: adr(db, 'BITS_EST.' + p)   # noqa: E731
        al = {'high temp.': e('aTEMP_ALTA'), 'low temp.': e('aTEMP_BAJA'), 'below ignition': e('aTEMP_INFL'),
              'locked out L': e('aBLO_IZQ'), 'locked out R': e('aBLO_DRC'), 'air pressure': e('aSP_AIR'),
              'gas pressure': e('aSP_GAS'), 'air servo': e('aQSV_AIR'), 'gas valve': e('aQYV_GAS')}
        b = {'key': key, 'label': FOC_LABEL[key] + (' (side wall)' if key.startswith('FOCL') else ' (vertical, modulating)'),
             'kind': 'foc', 'db': db, 'probe': key, 'fan': 'VT_' + key if key.startswith('FOCV') else
             ('VT_QLAT_IZQ' if key == 'FOCL1' else 'VT_QLAT_DRC'),
             'on': e('ON'), 'ready': e('RDY'), 'max_flame': e('LLAMA_MAX'), 'pid_inc': e('PID_INC'), 'pid_dec': e('PID_DEC'),
             'sp': adr(db, 'CSG_TEMP_PID'), 'diff': adr(db, 'DIF_TEMP'), 'alarms': {k: v for k, v in al.items() if v}}
        r(*[v for v in (b['on'], b['ready'], b['max_flame'], b['pid_inc'], b['pid_dec'], b['sp'], b['diff']) if v],
          *b['alarms'].values())
        burners.append(b)

    # ------------------------------------------------------------------ fans -> drives (kind db_vt), dampers
    drives = []
    for k, d in sorted(dbs.items(), key=lambda kv: int(kv[0])):
        name = d['name']
        if not name.startswith('VT_') or name.endswith('_INS') or not mem(k, 'BITS_EST.ON'):
            continue
        dv = {'tag': name, 'title': fan_label(name), 'name': f'{name} {fan_label(name)}', 'kind': 'db_vt', 'db': int(k),
              'run_bit': adr(k, 'BITS_EST.ON'), 'fault_bit': adr(k, 'BITS_EST.aFAULT'), 'ready_bit': adr(k, 'BITS_EST.RDY'),
              'cfm_bit': adr(k, 'BITS_EST.CFM'), 'overload_bit': adr(k, 'BITS_EST.aQUM'), 'auto_bit': adr(k, 'BITS_EST.AUT'),
              'local_bit': adr(k, 'BITS_EST.CMD_LOC'), 'hz_word': adr(k, 'ACT_01HZ'), 'hz_sp_word': adr(k, 'CSG_01HZ'),
              'current_word': adr(k, 'Ia_M'), 'pi': None, 'pq': None, 'dp_address': None, 'fc': '', 'maybe_disabled': False,
              'controller': '(controller)' in fan_label(name), 'zone': 0}
        if mem(k, 'BITS_EST.PID_INC') and mem(k, 'PID.YMAX'):
            dv['pid_inc_bit'] = adr(k, 'BITS_EST.PID_INC')
        if name in DANFOSS_STATUS:
            dv['status_word'] = DANFOSS_STATUS[name]
            dv['status_bits'] = {'7': 'warning', '14': 'current / torque limit', '15': 'thermal warning'}
        r(*[v for kk, v in dv.items() if kk.endswith(('_bit', '_word')) and v])
        drives.append(dv)
    dampers = []
    for k, d in sorted(dbs.items(), key=lambda kv: int(kv[0])):
        if d['name'] not in DAMPER_LABEL:
            continue
        e = lambda p: adr(k, 'BITS_EST.' + p)   # noqa: E731
        dm = {'key': d['name'], 'label': DAMPER_LABEL[d['name']], 'db': int(k), 'on': e('ON'), 'auto': e('AUT'),
              'pos': adr(k, 'ACT_POS_0100.R') or adr(k, 'POS_ANA'), 'sp': adr(k, 'CSG_0100'),
              'alarms': {x: e(y) for x, y in (('motor protection', 'aQM'), ('travel time', 'aTMX'),
                                              ('position reading', 'aLEC_POS'), ('calibration 0', 'aCAL_0'),
                                              ('calibration 100', 'aCAL_100')) if e(y)}}
        r(*[v for v in (dm['on'], dm['auto'], dm['pos'], dm['sp']) if v], *dm['alarms'].values())
        dampers.append(dm)

    # ------------------------------------------------------------------ pusher (FB300 IMP_HORNO, DB51 IMP_HOR + DB50 instance)
    P = {k: adr(51, k) for k in ('IMP_AUT', 'ORD_IMP_VAG', 'ORD_IMP_VAG_SCA', 'IMP_FRZ', 'RLJ_STP', 'AVI1', 'AVI2', 'AVI3',
                                 'PERM_QUEM', 'ALR_NOIMP_VAG', 'VAGx10', 'TMP_ALR_NIMP', 'MOD_VAG_PHOR', 'TMP_IMP_VAG',
                                 'TMP_IMP_FALT')}
    pusher = {'auto': P['IMP_AUT'], 'order': P['ORD_IMP_VAG'], 'order_handling': P['ORD_IMP_VAG_SCA'], 'forced': P['IMP_FRZ'],
              'clock_stopped': P['RLJ_STP'], 'warn': [P['AVI1'], P['AVI2'], P['AVI3']], 'burners_allowed': P['PERM_QUEM'],
              'no_push_alarm': P['ALR_NOIMP_VAG'], 'wagons_day_x10': P['VAGx10'], 'no_push_alarm_min': P['TMP_ALR_NIMP'],
              'modules_left': P['MOD_VAG_PHOR'], 'interval_s': P['TMP_IMP_VAG'], 'time_left_s': P['TMP_IMP_FALT'],
              'since_order_s': adr(50, 'TMP_SIN_IMP_ORD'), 'since_push_s': adr(50, 'TMP_SIN_IMP_FIN'),
              'pushing': 'DB4.DBX17.0', 'push_done': 'DB4.DBX17.1', 'pushes_per_wagon': 3,
              'note': 'FC52 network 4 calls FB300 IMP_HORNO (DB50) with NIMP_VAG = 3 pushes per kiln car, IMP_ON = '
                      'ciH.iIMP_VAG_AV (push in progress), FIN_IMP = ciH.iFIN_AVANCE (end of push). Push interval = '
                      '864000 / (VAGx10 × 3) s. The push itself is done by the handling PLC (S7-300) on the order sent '
                      'through PUT (FC8).'}
    r(*[v for k, v in pusher.items() if isinstance(v, str) and v.startswith('DB')], *pusher['warn'])
    # Kiln doors: ciH (DB4) holds the old S7-300's inputs; iPH1_CE … iPH4_CE = door 1-4 closed limit switches. The door
    # control itself is in the S7-300 (not in this program): BrickMon counts open / close from these switches.
    doors = []
    for i in range(1, 5):
        m_ = mem(4, f'iPH{i}_CE')
        if m_:
            doors.append({'key': f'PH{i}', 'label': f'Door PH{i}', 'closed': f'DB4.DBX{m_["byte"]}.{m_["bit"]}',
                          'note': f'ciH.iPH{i}_CE – door closed limit switch (S7-300 input copied into DB4)'})
    r(*[d['closed'] for d in doors])
    gas = {'m3': 'DB12.DBD2', 'note': 'FB8 CONTADOR_GAS → DB12 "Gas m3 Current" (UDInt, m³) + 30-day history'}
    r(gas['m3'])

    # ------------------------------------------------------------------ groups, production, trends
    groups = [
        {'n': 1, 'title': 'Kiln in operation', 'area': 'Kiln', 'auto_run': 'M2.3', 'manual_run': None, 'aux_auto': None,
         'aux_man': None, 'lamp': None, 'start_horn': None, 'timer': '', 'block': 'FC1', 'line': 0, 'status_byte': None,
         'alarm_groups': sorted({al['group'] for al in alarms}), 'problem_bits': [], 'local_bit': None, 'prod_key': 'wagons',
         'standby': None, 'no_stall': True, 'note': 'M2.3 "MRC_ON" from FB1000 BASE (FC1 network 2)'},
        {'n': 2, 'title': 'Pusher in automatic', 'area': 'Pusher', 'auto_run': P['IMP_AUT'], 'manual_run': None,
         'aux_auto': None, 'aux_man': None, 'lamp': None, 'start_horn': None, 'timer': '', 'block': 'FC52', 'line': 0,
         'status_byte': None, 'alarm_groups': [2], 'problem_bits': [P['ALR_NOIMP_VAG']], 'local_bit': None,
         'prod_key': 'pushes', 'standby': None, 'no_stall': True, 'note': 'DB51 IMP_HOR.IMP_AUT (FB300)'},
    ]
    production = {
        'counters': [
            {'key': 'wagons', 'label': 'Kiln cars in (door PH1 after 3 pushes)', 'kind': 'tracker', 'addr': pusher['push_done'],
             'line': 'kiln', 'unit': 'wagons',
             'note': 'counted by the kiln tracker when the entrance door PH1 opens after the 3rd push of a car '
                     '(push position 1-2-3, operator can correct it)'},
            {'key': 'wagons_out', 'label': 'Kiln cars out (door PH4 after 2 pushes)', 'kind': 'tracker',
             'addr': pusher['push_done'], 'line': 'kiln', 'unit': 'wagons',
             'note': 'counted by the kiln tracker when the exit door PH4 opens after every 2nd push'},
            {'key': 'pushes', 'label': 'Pushes', 'kind': 'edge', 'addr': pusher['push_done'], 'line': 'pusher',
             'unit': 'pushes', 'note': 'rising edge of the end-of-push limit switch'},
            {'key': 'gas_m3', 'label': 'Gas (m³)', 'kind': 'counter', 'addr': gas['m3'], 'line': 'gas', 'unit': 'm³',
             'note': 'DB12 "Gas m3 Current" from FB8 CONTADOR_GAS'},
        ],
        'primary': ['wagons'], 'kpi_label': 'Kiln cars', 'plc_counters': [], 'formats': {},
    }
    trend_points = {}
    for s in probes:
        trend_points[f'T.{s["key"]}'] = [s['pv'], 'real']
        trend_points[f'T.{s["key"]}.sp'] = [s['sp'], 'real']
    for s in pressures:
        trend_points[f'P.{s["key"]}'] = [s['pv'], 'real']
    for b in burners:
        if b.get('stage'):
            trend_points[f'{b["key"]}.stage'] = [b['stage'], 'int']
    for dm in dampers:
        if dm.get('pos'):
            trend_points[f'{dm["key"]}.pos'] = [dm['pos'], 'real' if 'DBD' in dm['pos'] else 'int']
    trend_points['pusher.time_left_s'] = [pusher['time_left_s'], 'int']
    trend_points['pusher.wagons_day_x10'] = [pusher['wagons_day_x10'], 'int']
    trend_points['gas.m3'] = [gas['m3'], 'int']

    # ------------------------------------------------------------------ io, findings
    io = sorted([{'addr': ad, 'name': v['name'], 'comment': v.get('comment', ''), 'spare': False}
                 for ad, v in S.items() if re.match(r'^[IQ]\d+\.\d$', ad)], key=lambda x: (x['addr'][0], float(x['addr'][1:])))
    scada_stats.sort(reverse=True)
    top = scada_stats[:12]
    yrs = sorted(v for v in H.get('first', {}).values() if v)
    span = f'{yrs[0][:4]}–{max(H.get("last", {}).values())[:4]}' if yrs else ''
    finding('critical' if len(scada_stats) > 5 else 'info', f'Chronic alarms in the SCADA history ({span})',
            f'Most frequent Four{n_k} alarms in the AVEVA Edge alarm history: ' +
            '; '.join(f'{t} – {n}× (from {f} to {l})' for n, _, t, f, l in top) +
            '. A probe that reports a reading error thousands of times has a loose thermocouple, a damaged compensation '
            'cable or a bad terminal – the kiln then regulates on a wrong value. BrickMon shows the raw card value of every '
            'probe and counts the reading errors per shift so the repair can be checked.')
    probe_err = [x for x in scada_stats if 'reading error' in x[2].lower()]
    if probe_err:
        finding('warning', f'{len(probe_err)} probes/sensors with reading errors in the history',
                ', '.join(f'{t.replace("Temperature reading error ", "").replace("Pressure sensor reading error ", "")} '
                          f'({n}×)' for n, _, t, _f, _l in probe_err[:15]) + '.')
    if a.plc300:
        txt = Path(a.plc300).read_text(encoding='utf-8')
        seg = txt[txt.find('DB19 [DB19]'):txt.find('DB44 [DB44]')]
        snap = {int(o.split('.')[0]): int(v) for o, v in re.findall(r'Static_\d+\s+Int\s+(\d+\.0)\s+(-?\d+)', seg)}
        ciwn = {x['byte']: x['path'] for x in dbs['19']['members'] if x['section'] == 'Static'}
        dead = [f'{ciwn.get(b, f"DBW{b}")}' for b, v in sorted(snap.items()) if v in (32767, -32768) and
                not ciwn.get(b, 'res').startswith(('iwres', 'Libre', 'Static'))]
        finding('warning', 'Analog values come from the old S7-300 (FC2 → DB19 → GET)',
                'The small program "four2-311" is an S7-300 in the old cabinet: FC2 copies the analog cards (IW256…) into '
                'its DB19, the kiln CPU fetches it with GET into "ciwH" (DB19) – FC8 COM_PLC_300. If that link fails '
                '(alarm "communication with the PLC300"), every temperature and pressure of the kiln freezes at its last '
                'value. In the uploaded snapshot of DB19 these used channels read 32767/-32768 (open circuit or no '
                'card): ' + (', '.join(dead) or 'none') + '.')
    if retired:
        finding('info', f'{len(retired)} SCADA alarms belong to an older program',
                'They are in the SCADA alarm history but their bit is fixed at 0 in the current PLC program, so they cannot '
                'appear any more: ' + '; '.join(f'#{i} "{es}" ({n}×)' for n, i, es in sorted(retired, reverse=True)[:15]) + '.')
    if mismatch:
        finding('warning', f'{len(mismatch)} SCADA alarm texts do not match the PLC bit',
                'The AVEVA Edge alarm sheet shows these texts for bits that, in the PLC program (FC10/FC11), are fed by '
                'other signals – the operators read a wrong text when they appear. BrickMon names them from the PLC '
                'signals: ' + '; '.join(f'#{i} "{es}" → PLC: {" + ".join(n)}' for i, es, n in mismatch[:20]) + '.')
    unused = sorted({v['name'] for v in S.values() if 'NoUtiliz' in json.dumps(v)})
    nc = m.get('not_called', [])
    finding('info', 'How this program was read',
            f'TIA Portal printout (462 pages, LAD + FBD + SCL + STL) and the PLC tag table: {len(K["blocks"])} blocks, '
            f'{len(dbs)} data blocks with {sum(len(d["members"]) for d in dbs.values())} members read with their offsets '
            '(standard access – BrickMon can read them). Alarm texts and their history come from the AVEVA Edge SCADA '
            f'project (alarm history files): {sum(1 for al in alarms if al["text_source"] == "SCADA")} of {len(alarms)} '
            'alarms carry the SCADA text (translated to English, Spanish original kept), the rest are named from the '
            'signals packed into the alarm word by FC10. LAD/STL logic is traced live; FBD networks (FC1, FC9–FC11, FC55, '
            'FC60, burner and fan FCs) are read for their signals only.')
    finding('critical', 'Before connecting: PUT/GET on the kiln CPU',
            'CPU properties → Protection & Security → Connection mechanisms → tick "Permit access with PUT/GET communication '
            f'from remote partner" and download. Connection: {a.ip or "IP to be set"}, rack 0, slot 1 (S7-1500). The data '
            'blocks used (TEMP DB101, PRES DB100, ALR DB10, AVI DB11, IMP_HOR DB51, CONT_GAS DB12, burner, fan and damper '
            'DBs) have standard access, so they can be read.')
    finding('info', 'Pusher and production',
            pusher['note'] + ' BrickMon counts pushes on the end-of-push signal, a car at the 3rd push of its push position (1-2-3, the operator can correct it), alerts when the push rate VAGx10 is changed in the PLC, and compares the '
            'real interval between pushes with the PLC target.')
    finding('info', 'Pulse-fired burners ICV1–8 (FB2 CONTROL_ICV)',
            'Stage 0 = below ignition temperature (no gas), 1 = continuous firing, 2–4 = pulsing (on/off times by '
            'distance to the setpoint), 5 = stopped for high temperature. A group that stays in stage 1 cannot reach its '
            'setpoint (burner, gas pressure or air); one that stays in 5 is overheated by its neighbours. BrickMon logs '
            'the time in each stage and the number of pulses per shift.')
    if unused:
        finding('info', f'{len(unused)} tags in the "NoUtilizado" (not used) tag table', ', '.join(unused[:40]))
    # not_called from the LAD/STL reader is meaningless here: most calls sit in FBD networks (FB1000 BASE, FB100, …)

    machine = {
        'machine': {'id': f'FOUR{n_k}', 'name': f'Four {n_k}', 'group': 'FOUR', 'type': 'kiln',
                    'description': f'Gas tunnel kiln {n_k}: preheating (draught fans, probes 1–4), firing with side burners '
                                   '(FOCL 1–2), vertical burners (FOCV 1–2) and pulse-fired roof burner groups ICV 1–10, '
                                   'rapid cooling and cooling with fans and dampers; kiln-car pusher driven by the handling '
                                   'PLC; gas meter. SCADA: AVEVA Edge.'},
        'plc': {'cpu': 'S7-1500 (TIA Portal) – ET200M with SM331 analog cards', 'ip': a.ip, 'rack': 0, 'slot': 1, 'mpi': None,
                'watchdog_ms': None, 'step7': 'TIA Portal', 'profibus_baud': None},
        'shifts': {'source': 'plant shifts (the kiln PLC has no shift logic)', 'starts': ['05:00', '13:00', '21:00']},
        'production': production,
        'kiln': {'probes': probes, 'pressures': pressures, 'burners': burners, 'dampers': dampers, 'pusher': pusher,
                 'doors': doors,
                 'gas': gas, 'curve_db': 3, 'read': sorted(read)},
        'trend_points': trend_points,
        'clock': {}, 'clock_bytes': [], 'log_dbs': ['10', '11'], 'ob_faults': [], 'scan_time': {'last': 'MW50'},
        'energy': None, 'power_safety': [], 'extra_alarms': extra, 'cycle_counters': {},
        'reset': {'pb': [], 'bit': None},
        'alarm_groups': alarm_groups, 'alarms': alarms, 'groups': groups, 'drives': drives, 'cylinders': [],
        'encoders': [], 'robots': [], 'timers': [],
        'network': {'profibus': [], 'profibus_symbol_only': [], 'profinet': [], 'baud': None, 'mpi_partners': []},
        'io': io, 'not_called_blocks': nc,
        'findings': sorted(findings, key=lambda f: {'critical': 0, 'warning': 1}.get(f['sev'], 2)),
        'sequence_bits': [],
    }
    machine['counts'] = {'alarms': len(alarms), 'warnings': len(extra), 'probes': len(probes), 'pressures': len(pressures),
                         'burners': len(burners), 'fans': len(drives), 'dampers': len(dampers), 'io': len(io),
                         'alarm_texts_from_scada': sum(1 for al in alarms if al['text_source'] == 'SCADA')}
    Path(a.out).write_text(json.dumps(machine, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(machine['counts']), 'findings', len(findings), 'read', len(read))


if __name__ == '__main__':
    main()
