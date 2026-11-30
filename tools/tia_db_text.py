"""Read TIA Portal printouts (pdftotext -layout) as text: block list, data-block members with offsets,
SCL source, and symbol names next to absolute addresses. Used for the kiln (FOUR 1), whose program is
mostly FBD/SCL – the LAD reader (tia_pdf_model.py) needs a tag table and LAD drawings.

    python tia_db_text.py --txt four.txt --out kiln_text_model.json
"""
import argparse
import json
import re
from collections import defaultdict

HDR = re.compile(r'^\s*Name\s+(.+?)\s+Number\s+(\d+)\s+Type\s+(OB|FB|FC|DB)\s+Language\s+(\w+)')
TITLE = re.compile(r'^\s*(.+?) \[(OB|FB|FC|DB)(\d+)\]\s*$')
ROW = re.compile(r'^(\s*)([A-Za-z_#"][\w\[\]",. #/-]*?)\s{2,}(.+?)\s+(\d+\.\d)\b(.*)$')
NOISE = re.compile(r'Totally Integrated|Automation Portal|^\s*(HMI|OPC|UA/|API|/OP|C|m|fro|Web|ble from|HMI/OPC|'
                   r'UA/Web API|UA/Web|HMI/|from|sion)\s*$')
SIZES = {'Bool': 0, 'Byte': 1, 'Char': 1, 'Word': 2, 'Int': 2, 'UInt': 2, 'DWord': 4, 'DInt': 4, 'UDInt': 4,
         'Real': 4, 'Time': 4, 'Date': 2, 'S5Time': 2, 'LReal': 8}


def split_blocks(lines):
    """[(kind, number, name, language, first line, last line)] in printout order."""
    starts = []
    for i, ln in enumerate(lines):
        m = TITLE.match(ln)
        if m and i + 1 < len(lines) and lines[i + 1].strip().startswith(m.group(1).split(' ')[0][:6]):
            starts.append((i, m.group(2), int(m.group(3)), m.group(1)))
    out = []
    for k, (i, kind, no, name) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(lines)
        lang = None
        for ln in lines[i:i + 8]:
            h = HDR.match(ln)
            if h:
                lang = h.group(4)
                break
        out.append({'kind': kind, 'no': no, 'name': name, 'lang': lang, 'a': i, 'b': end})
    return out


def db_members(lines):
    """Flat list of members of a DB / block interface section: path, type, offset, comment."""
    mem, stack = [], []          # stack of (indent, name)
    section = None
    for ln in lines:
        if NOISE.search(ln):
            continue
        s = ln.strip()
        if s in ('Static', 'Input', 'Output', 'InOut', 'Temp', 'Constant', 'Return'):
            section, stack = s, []
            continue
        if s.startswith(('0001', 'Network 1', 'Symbol ')):
            break
        m = ROW.match(ln)
        if not m:
            continue
        ind, name, typ, off, rest = len(m.group(1)), m.group(2).strip(), m.group(3).strip(), m.group(4), m.group(5)
        if name in ('Name',) or typ.startswith('Data type'):
            continue
        typ = typ.split('  ')[0].strip()
        while stack and stack[-1][0] >= ind:
            stack.pop()
        path = '.'.join([p for _, p in stack] + [name])
        # the comment is whatever follows the True/False columns
        cm = re.sub(r'^.*?(True|False)(\s+(True|False))*\s*', '', rest).strip() if re.search(r'True|False', rest) else ''
        byte, bit = off.split('.')
        mem.append({'path': path, 'name': name, 'type': typ.strip('"'), 'byte': int(byte), 'bit': int(bit),
                    'section': section, 'comment': cm})
        stack.append((ind, name))
    return mem


def scl_source(lines):
    out = []
    for ln in lines:
        m = re.match(r'^(\d{4})\s?(.*)$', ln)
        if m:
            out.append(m.group(2))
        elif out and ln.startswith('     ') and not ln.strip().startswith(('Symbol', '#')) and not NOISE.search(ln):
            out[-1] += ' ' + ln.strip()      # wrapped line
    return out


ADDR = re.compile(r'%(?:[IQM][BWD]?\d+(?:\.\d)?|DB\d+\.DB[XBWD]\d+(?:\.\d)?|[IQ]W\d+)')


def symbols_near(lines):
    """Absolute address followed (same or next line, roughly same column) by "symbol"."""
    sym = {}
    for i, ln in enumerate(lines[:-1]):
        for m in ADDR.finditer(ln):
            col = m.start()
            for ln2 in (ln[m.end():m.end() + 40], lines[i + 1][max(0, col - 18):col + 30]):
                q = re.search(r'"([^"]{1,40})"?', ln2)
                if q:
                    sym.setdefault(m.group(0)[1:], q.group(1).replace('‐', ''))
                    break
    return sym


def _operands(rows):
    """Operands of one FBD network: %address line, then its "symbol" on the lines below in the same column."""
    ops = []
    for i, ln in enumerate(rows):
        for m in ADDR.finditer(ln):
            col = m.start()
            if 'WORD_OUT' in ln[m.end():m.end() + 30] or re.search(r'BIT_\d+', ln[:col]):
                continue
            sym, end = '', i
            tail = ln[m.end():]
            if '"' in tail[:6]:
                sym, end = tail.strip(), i
            else:
                for j in range(i + 1, min(i + 4, len(rows))):
                    seg_ = rows[j][max(0, col - 14):col + 26]
                    t = re.split(r'\s{3,}', seg_.strip())[0] if seg_.strip() else ''
                    if not t or ADDR.search(t) or re.match(r'BIT_|&|>=1|\.\.\.', t):
                        break
                    sym += t
                    end = j
            ops.append({'addr': m.group(0)[1:], 'sym': sym.replace('"', '').replace('‐', '').replace(' ', ''),
                        'row': end, 'col': col})
    return ops


def db_addr_index(dbs):
    """'DB540.DBX3.7' -> 'VT_TIRO.BITS_EST.CRG' from the parsed DB members."""
    idx = {}
    for no, d in dbs.items():
        for x in d['members']:
            t = x['type']
            if t == 'Bool':
                k = f'DB{no}.DBX{x["byte"]}.{x["bit"]}'
            elif t in ('Int', 'Word', 'UInt', 'S5Time', 'Date'):
                k = f'DB{no}.DBW{x["byte"]}'
            elif t in ('Real', 'DInt', 'DWord', 'UDInt', 'Time'):
                k = f'DB{no}.DBD{x["byte"]}'
            elif t in ('Byte', 'Char', 'USInt', 'SInt'):
                k = f'DB{no}.DBB{x["byte"]}'
            else:
                continue
            idx.setdefault(k, f'{d["name"]}.{x["path"]}')
    return idx


def bitword_networks(seg):
    """FBD networks calling "BIT a WORD" (FC1007): 16 signals packed into one alarm/warning word.
    A signal printed next to the BIT pin (right column, same row) feeds it directly; signals further left are
    inputs of an AND/OR box and go to the nearest BIT pin that has no direct signal.
    -> [{'word': 'DB10.DBW0', 'net': 1, 'bits': [{'bit': 0, 'signals': [{'addr','sym'}], 'const': None}]}]"""
    nets, rows, n = [], None, 0

    def finish():
        if rows is None:
            return
        pins = []
        for i, ln in enumerate(rows):
            mb = re.search(r'\bBIT_(\d+)\b', ln)
            if mb:
                left = ln[:mb.start()].strip()
                pins.append({'bit': int(mb.group(1)), 'row': i, 'col': mb.start(),
                             'const': left.split()[-1] if left.split() and left.split()[-1] in ('0', '1') and
                             not ADDR.search(left) else None, 'signals': []})
        if not pins:
            return
        word = None
        for ln in rows:
            mw = re.search(r'%(DB\d+\.DBW\d+)', ln)
            if mw and mw.start() > pins[0]['col']:
                word = mw.group(1)
        bitcol = min(p['col'] for p in pins)
        ops = _operands(rows)
        boxed = []
        for o in ops:
            if o['col'] > bitcol - 34:
                pin = min(pins, key=lambda p: (abs(p['row'] - o['row']), p['row'] < o['row']))
                if abs(pin['row'] - o['row']) <= 1 and pin['const'] is None:
                    pin['signals'].append(o)
                    pin['direct'] = True
                    continue
            boxed.append(o)
        for o in boxed:
            free = [p for p in pins if not p.get('direct') and p['const'] is None]
            if free:
                pin = min(free, key=lambda p: (abs(p['row'] - o['row']) if p['row'] >= o['row'] else 100 + o['row'] - p['row']))
                pin['signals'].append(o)
        nets.append({'net': n, 'word': word, 'bits': [{'bit': p['bit'], 'const': p['const'],
                     'signals': [{'addr': o['addr'], 'sym': o['sym']} for o in p['signals']]} for p in pins]})

    for ln in seg:
        mh = re.match(r'^Network (\d+):', ln.strip())
        if mh:
            finish()
            n, rows = int(mh.group(1)), []
            continue
        if rows is not None and not NOISE.search(ln) and not ln.startswith('Program blocks'):
            rows.append(ln)
    finish()
    return nets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--txt', required=True)
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    lines = open(a.txt, encoding='utf-8').read().split('\n')
    blocks = split_blocks(lines)
    model = {'blocks': [], 'dbs': {}, 'interfaces': {}, 'scl': {}, 'symbols': {}}
    for b in blocks:
        seg = lines[b['a']:b['b']]
        model['blocks'].append({k: b[k] for k in ('kind', 'no', 'name', 'lang')} | {'line': b['a'] + 1})
        if b['kind'] == 'DB':
            model['dbs'][str(b['no'])] = {'name': b['name'], 'members': db_members(seg)}
        else:
            model['interfaces'][f'{b["kind"]}{b["no"]}'] = db_members(seg)
            if b['lang'] == 'SCL':
                model['scl'][f'{b["kind"]}{b["no"]}'] = scl_source(seg)
    model['bitwords'] = {}
    for b in blocks:
        if b['kind'] == 'FC':
            bw = bitword_networks(lines[b['a']:b['b']])
            if bw:
                model['bitwords'][f'FC{b["no"]}'] = bw
    model['symbols'] = symbols_near(lines)
    idx = db_addr_index(model['dbs'])
    for nets in model['bitwords'].values():
        for n_ in nets:
            for b_ in n_['bits']:
                for sg in b_['signals']:
                    if sg['addr'] in idx:
                        sg['sym'] = idx[sg['addr']]
    model['db_index'] = idx
    json.dump(model, open(a.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    n_mem = sum(len(d['members']) for d in model['dbs'].values())
    print(f'{len(blocks)} blocks, {len(model["dbs"])} DBs, {n_mem} DB members, {len(model["scl"])} SCL blocks, '
          f'{len(model["symbols"])} symbols')


if __name__ == '__main__':
    main()
