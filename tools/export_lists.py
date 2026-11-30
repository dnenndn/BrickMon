"""Export the extracted machine model as CSV lists (open in Excel):
alarms, I/O, drives, cylinders, timers, PROFIBUS slaves, blocks not executed.
Usage: python export_lists.py --data ../app/machines/B2 --out ../docs/lists/B2"""
import argparse, csv, json, re
from pathlib import Path


def clean(t):
    return re.sub(r'�+', '…', str(t if t is not None else ''))


def leaves(e, out):
    if isinstance(e, dict):
        if e.get('t') == 'bit':
            out.append(e['a'])
        for c in e.get('c', []):
            leaves(c, out)
        if isinstance(e.get('e'), dict):
            leaves(e['e'], out)
    return out


def sig(x):
    if not x or not x.get('addr'):
        return ''
    return ('NOT ' if x.get('neg') else '') + x['addr']


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', default='../app/machines/B1')
    ap.add_argument('--out', default='../docs/lists')
    a = ap.parse_args()
    d = Path(a.data)
    M = json.loads((d / 'machine.json').read_text(encoding='utf-8'))
    B = json.loads((d / 'model_base.json').read_text(encoding='utf-8'))
    S = B['symbols']
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)

    def w(name, header, rows):
        with open(out / name, 'w', newline='', encoding='utf-8-sig') as f:
            cw = csv.writer(f, delimiter=';')
            cw.writerow(header)
            for r in rows:
                cw.writerow([clean(x) for x in r])

    w('alarms.csv', ['No', 'Group', 'Alarm bit', 'Latched (S)', 'Disabled in PLC', 'Monitored as shadow alarm', 'Text', 'Block', 'Network',
                     'Signals in condition (address = comment)'],
      [[x['no'], x['group'], x['addr'], x['latched'], x['possibly_disabled'],
        'yes' if x.get('shadow_expr') else (x.get('shadow_skip') or ''), x['text'], x['fc'], x['net'],
        ' | '.join(f'{l} = {S.get(l, {}).get("comment") or S.get(l, {}).get("name", "")}' for l in dict.fromkeys(leaves(x['expr'], [])))]
       for x in M['alarms']])
    w('io_list.csv', ['Address', 'Symbol', 'Comment', 'Spare'], [[x['addr'], x['name'], x['comment'], x['spare']] for x in M['io']])
    w('drives.csv', ['Tag', 'Name', 'PIW/PQW', 'DP address', 'Command byte', 'Run bit', 'Fault bit', 'Driver FC', 'Called in', 'Disabled in PLC'],
      [[x.get(k) for k in ('tag', 'name', 'pi', 'dp_address', 'cmd_byte', 'run_bit', 'fault_bit', 'fc', 'caller', 'maybe_disabled')] for x in M['drives']])
    w('cylinders.csv', ['Index', 'Name', 'Bench', 'Valve UP', 'Feedback UP', 'Valve DN', 'Feedback DN', 'Timeout s', 'Error UP bit', 'Error DN bit', 'Counter word'],
      [[x['index'], x['name'], x.get('area') or x.get('bench'), sig(x.get('Q_UP')), sig(x.get('I_UP')),
        sig(x.get('Q_DN')), sig(x.get('I_DN')), x.get('timeout_s'), x.get('err_up') or 'monitor', x.get('err_dn') or 'monitor',
        x.get('cnt_word')] for x in M['cylinders']])
    if M.get('findings'):
        w('findings.csv', ['Severity', 'Finding', 'Detail'], [[f['sev'], f['title'], f['detail']] for f in M['findings']])
    w('timers.csv', ['Timer', 'Type', 'Preset', 'Block', 'Network', 'Network title', 'Symbol', 'Comment'],
      [[x['timer'], x['type'], x['preset'], x['block'], x['net'], x['title'], x['name'], x['comment']] for x in M['timers']])
    w('profibus.csv', ['DP', 'Name', 'Order no', 'Missing bit', 'Error bit'],
      [[x['dp'], x['name'], x['order_no'], x['missing_bit'], x['error_bit']] for x in M['network']['profibus']])
    w('blocks.csv', ['Block', 'Name', 'Kind', 'Networks', 'Executed', 'Number uncertain'],
      [[b['id'], b['name'], b['kind'], len(b['networks']), b['id'] not in B['not_called'], '|'.join(b.get('uncertain') or [])] for b in B['blocks']])
    w('sequence_bits.csv', ['Address', 'Symbol', 'Comment', 'Blocks'],
      [[x['addr'], x['name'], x['comment'], ', '.join(x['blocks'])] for x in M['sequence_bits']])
    D = M.get('dryer')
    if D:
        w('dryer_probes.csv', ['Key', 'Probe', 'Kind', 'Value (int)', 'Setpoint', 'Low limit', 'High limit', 'Reading error bit',
                               'Analog input', 'Read by PLC (FC60)', 'FC60 also writes to', 'Note'],
          [[s_['key'], s_['label'], s_['kind'], s_['pv'], s_['sp'], s_['lo'], s_['hi'], s_['err'], s_.get('raw'),
            s_.get('scaled'), ' '.join(s_.get('wrong_writes') or []), s_.get('note', '')]
           for s_ in D['temps'] + D['hums'] + D['pressures'] + D['common']])
        w('dryer_burners.csv', ['Vein', 'Label', 'DB', 'Firing output', 'Gas open', 'Gas close', 'Servo position %', 'Servo setpoint',
                                'Allowed (fans OK)', 'Alarms'],
          [[v['key'], v['label'], v['db'], v.get('fire'), v.get('gas_open'), v.get('gas_close'), v.get('pos'), v.get('sp'),
            v.get('allowed'), ' | '.join(f'{k} {a}' for k, a in v['alarms'].items())] for v in D['veins']])
    hist = [x for x in M['alarms'] if x.get('scada_count')]
    if hist:
        w('scada_alarm_history.csv', ['No', 'Text', 'SCADA tag', 'Occurrences', 'First', 'Last'],
          [[x['no'], x['text'], x.get('scada_tag'), x['scada_count'], x.get('scada_first'), x.get('scada_last')]
           for x in sorted(hist, key=lambda x: -x['scada_count'])])
    print('written to', out)


if __name__ == '__main__':
    main()
