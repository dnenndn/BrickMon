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
      [[x['tag'], x['name'], x['pi'], x['dp_address'], x['cmd_byte'], x['run_bit'], x['fault_bit'], x['fc'], x['caller'], x['maybe_disabled']] for x in M['drives']])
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
    print('written to', out)


if __name__ == '__main__':
    main()
