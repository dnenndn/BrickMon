"""
Build the machine model (model.json) from the STEP 7 exports:
  - STL source  (.AWL, "Generate source" of all blocks)
  - Symbol table (.SDF)
  - Hardware config (.CFG)

Usage:
  python build_model.py --awl prog.awl --sdf symbols.sdf --cfg hw.cfg --out ../app/model.json

Re-run it whenever the PLC program changes (or when you get a clean export
with the Greek characters intact - every name/comment then becomes readable).
"""
import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import stlparse as sp  # noqa: E402


def load_text(p):
    raw = Path(p).read_bytes()
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('cp1253', errors='replace')  # Greek Windows code page (STEP 7 V5 default here)


def parse_cfg(path):
    txt = load_text(path)
    # split into top-level sections: header line, BEGIN ... END (END at column 0)
    sections = []
    lines = txt.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        k = None
        if ln and not ln[0].isspace() and ln.strip() not in ('BEGIN', 'END'):
            for d in (1, 2, 3):
                if i + d < len(lines) and lines[i + d].strip() == 'BEGIN':
                    k = i + d
                    break
        if k is not None:
            body = []
            j = k + 1
            while j < len(lines) and lines[j].rstrip() != 'END':
                body.append(lines[j]); j += 1
            sections.append((ln.strip(), '\n'.join(body)))
            i = j + 1
            continue
        i += 1

    def io_of(body):
        io = {}
        for k, short in (('LOCAL_IN_ADDRESSES', 'in'), ('LOCAL_OUT_ADDRESSES', 'out')):
            mm = re.search(k + r'\s*\n\s*ADDRESS\s+(\d+),\s*(\d+),\s*(\d+)(?:,\s*(\d+),\s*(\d+),\s*(\d+))?', body)
            if mm:
                start, bit, n = int(mm.group(1)), int(mm.group(2)), int(mm.group(3))
                if mm.group(6) == '16':      # bit-granular module (ET200S): length is in bits
                    n = max(1, (bit + n + 7) // 8)
                io[short] = [start, n]
        syms_ = re.findall(r'SYMBOL\s+([IO])\s*,\s*(\d+),\s*"([^"]*)",\s*"([^"]*)"', body)
        return io, syms_

    slaves = {}
    rack = []
    for head, body in sections:
        m = re.match(r'^DPSUBSYSTEM (\d+), DPADDRESS (\d+), "([^"]*)"(?: "[^"]*")?, "([^"]*)"$', head)
        if m:
            addr = int(m.group(2))
            slaves[addr] = {'dp_address': addr, 'order_no': m.group(3), 'name': m.group(4), 'modules': []}
            continue
        m = re.match(r'^DPSUBSYSTEM (\d+), DPADDRESS (\d+), SLOT (\d+), "([^"]*)", "([^"]*)"$', head)
        if m:
            addr = int(m.group(2))
            io, _ = io_of(body)
            if addr in slaves:
                slaves[addr]['modules'].append({'slot': int(m.group(3)), 'order_no': m.group(4), 'name': m.group(5), 'io': io})
            continue
        m = re.match(r'^RACK (\d+), SLOT (\d+), "([^"]*)"(?: "([^"]*)")?, "([^"]*)"$', head)
        if m:
            io, _ = io_of(body)
            rack.append({'slot': int(m.group(2)), 'order_no': m.group(3), 'fw': m.group(4), 'name': m.group(5), 'io': io})
    def hexip(h):
        return '.'.join(str(int(h[i:i + 2], 16)) for i in range(0, 8, 2))
    pn = {}
    cpu_ip = None
    for head, body in sections:
        ipm = re.search(r'IPADDRESS "([0-9A-F]{8})"', body)
        if head.startswith('RACK 0, SLOT 2, SUBSLOT') and ipm:
            cpu_ip = hexip(ipm.group(1))
        m = re.match(r'^IOSUBSYSTEM (\d+), IOADDRESS (\d+), SLOT (\d+), (?:SUBSLOT (\d+), )?"([^"]*)", "([^"]*)"$', head)
        if m:
            dev = int(m.group(2))
            d = pn.setdefault(dev, {'device': dev, 'modules': [], 'ip': None, 'name': None})
            if m.group(3) == '0' and m.group(4) is None:
                d['name'] = m.group(6); d['order_no'] = m.group(5)
                if ipm:
                    d['ip'] = hexip(ipm.group(1))
            io, _ = io_of(body)
            if io:
                d['modules'].append({'slot': int(m.group(3)), 'sub': m.group(4), 'name': m.group(6), 'io': io})
    pn = list(pn.values())
    head = {}
    for k in ('STEP7_VERSION', 'CREATED'):
        mm = re.search('#' + k + r'\s+(.*)', txt)
        if mm:
            head[k] = mm.group(1).strip().strip('"')
    pb = re.search(r'PROFIBUS_BAUDRATE "([^"]+)"', txt)
    head['profibus_baud'] = pb.group(1) if pb else None
    head['cpu_ip'] = cpu_ip
    return {'header': head, 'rack': rack, 'dp_slaves': [slaves[k] for k in sorted(slaves)], 'profinet': pn}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--awl', required=True)
    ap.add_argument('--sdf', required=True)
    ap.add_argument('--cfg', help='hardware config export (.cfg); optional - without it I/O comes from the symbol table')
    ap.add_argument('--out', required=True)
    ap.add_argument('--legacy', help='model_base.json built from an OFFLINE export (with comments/names). Used to put '
                                     'parameter names, network titles and texts back when the AWL was generated from '
                                     'a program UPLOADED from the CPU (IN0/OUT4/TEMP12 names, no titles).')
    a = ap.parse_args()

    syms = sp.SymbolTable(a.sdf)
    text = load_text(a.awl)
    blocks = sp.split_blocks(text)

    # ---------------- block numbers
    def block_id(b):
        kind = {'ORGANIZATION_BLOCK': 'OB', 'FUNCTION_BLOCK': 'FB', 'FUNCTION': 'FC', 'DATA_BLOCK': 'DB', 'TYPE': 'UDT'}[b['kind']]
        if not b['quoted']:
            return b['name'].replace(' ', ''), []
        cands = [r['addr'] for r in syms.by_name.get(b['name'], []) if r['addr'].startswith(kind)]
        if len(cands) == 1:
            return cands[0], []
        if cands:
            return '|'.join(cands), cands
        return kind + '?' + b['name'], []

    seen_amb = defaultdict(int)
    for b in blocks:
        bid, amb = block_id(b)
        if amb:
            # same garbled name for several blocks: assign by order of appearance (best guess)
            k = seen_amb[bid]
            seen_amb[bid] += 1
            b['id'] = amb[k] if k < len(amb) else bid
            b['id_uncertain'] = amb
        else:
            b['id'] = bid

    # ---------------- UDTs / DB layouts
    udts = {}
    udt_num = {}
    for b in blocks:
        if b['kind'] == 'TYPE':
            udts[b['name']] = sp.struct_lines(b['lines'])
            udt_num[b['name']] = b['id']
    lay = sp.Layout(udts)
    dbsym = {}
    dblayout = {}
    db_info = {}
    for b in blocks:
        if b['kind'] != 'DATA_BLOCK':
            continue
        m = re.match(r'DB(\d+)', b['id'])
        if not m:
            continue
        n = m.group(1)
        dbsym[b['name']] = n
        sl = sp.struct_lines(b['lines'])
        fields = []
        inst_of = None
        if not sl:
            # instance DB or UDT-typed DB: header line 2 contains the FB/UDT
            for _, ln in b['lines'][:6]:
                mm = re.match(r'^\s*"([^"]+)"\s*$|^\s*(FB|UDT)\s*(\d+)\s*$', ln)
                if mm:
                    inst_of = mm.group(1) or (mm.group(2) + mm.group(3))
                    break
            if inst_of and inst_of in udts:
                lay.assign(lay.udt_nodes(inst_of), 0, 0, '', fields)
        else:
            nodes = lay.parse_decls(sl)
            lay.assign(nodes, 0, 0, '', fields)
        dblayout[n] = {p: (by, bi, t) for p, by, bi, t in fields}
        size = 0
        for p, by, bi, t in fields:
            size = max(size, by + (1 if bi is not None else sp.TYPE_SIZE.get(t, 0)))
        # initial values from BEGIN section
        init = {}
        inb = False
        for _, ln in b['lines']:
            s = ln.strip()
            if s == 'BEGIN':
                inb = True; continue
            if inb:
                mm = re.match(r'^(.*?)\s*:=\s*(.*?);\s*$', s)
                if mm:
                    init[mm.group(1).replace(' ', '')] = mm.group(2)
        db_info[n] = {'name': b['name'], 'size': size, 'instance_of': inst_of,
                      'fields': [{'path': p, 'byte': by, 'bit': bi, 'type': t, 'init': init.get(p)} for p, by, bi, t in fields if t != 'STRUCT']}
    # DBs that exist only in symbol table (instance DBs of FBs missing from source)
    for name, recs in syms.by_name.items():
        for r in recs:
            mm = re.match(r'^DB(\d+)$', r['addr'])
            if mm:
                dbsym.setdefault(name, mm.group(1))

    # ---------------- logic
    interfaces = {}
    iface_order = {}
    for b in blocks:
        if b['kind'] in ('FUNCTION', 'FUNCTION_BLOCK'):
            interfaces[b['name']] = sp.interface_of(b)
            iface_order[b['id']] = list(interfaces[b['name']].keys())
    all_assign = []
    xr_read = defaultdict(list)
    xr_write = defaultdict(list)
    call_graph = []
    block_list = []
    ambiguous = {}
    unresolved = defaultdict(int)
    source_lines = text.splitlines()
    pending_calls = []
    pending_timers = []
    local_assigns = defaultdict(list)
    alarm_locals = {}
    for b in blocks:
        if b['kind'] not in ('FUNCTION', 'FUNCTION_BLOCK', 'ORGANIZATION_BLOCK'):
            continue
        ctx = sp.ParseCtx(syms, dbsym, dblayout, b['id'])
        nets, assigns, reads, writes, calls = sp.analyse_block(b, ctx)
        ambiguous.update(ctx.ambiguous)
        for k, v in ctx.unresolved.items():
            unresolved[k] += v
        for k, v in reads.items():
            xr_read[k].extend(v)
        for k, v in writes.items():
            xr_write[k].extend(v)
        for c in calls:
            itf = interfaces.get(c['callee'], {})
            for p, v in c['params'].items():
                kind, val = sp.resolve_operand(v, ctx, c.get('open_db'), {}, write=itf.get(p) == 'VAR_OUTPUT')
                if kind == 'addr' and itf.get(p) in ('VAR_OUTPUT', 'VAR_IN_OUT'):
                    pending_calls.append(({'block': b['id'], 'net': c['net'], 'title': c['title'], 'line': c['line'],
                                           'target': val, 'kind': 'CALL_OUT', 'callee': c['callee'], 'param': p,
                                           'guard': c['guard'], 'params': c['params']}, c['pexprs']))
                    xr_write[val].append({'block': b['id'], 'net': c['net'], 'line': c['line'], 'title': c['title']})
                if kind == 'addr' and val.startswith('T') and itf.get(p) == 'VAR_INPUT':
                    pending_timers.append((b['id'], c, p, val))
            call_graph.append({'caller': b['id'], 'callee': c['callee'], 'net': c['net'], 'line': c['line'],
                               'params': c['params'], 'title': c['title'], 'guard': c['guard'], 'instance': c.get('instance')})
        local_assigns[b['name']].extend([x for x in assigns if x.get('local')])
        all_assign.extend([x for x in assigns if not x.get('local')])
        alarm_locals[b['id']] = [x for x in assigns if x.get('local') and (str(x['target']).startswith('#ALR.') or
                                                                            (b['name'].startswith('ALR ') and '.' in str(x['target'])))]
        block_list.append({'id': b['id'], 'name': b['name'], 'kind': b['kind'], 'start': b['start'], 'end': b.get('end'),
                           'uncertain': b.get('id_uncertain'),
                           'networks': [{'n': i + 1, 'title': n['title'], 'line': n['line'],
                                         'comment': ' '.join(n['comment'])[:300]} for i, n in enumerate(nets)]})

    # ---- substitute callee logic into call outputs (so diagnosis can see through FC calls)
    def subst(e, pex, depth=0):
        if e is None or depth > 6:
            return e
        t = e.get('t')
        if t == 'unk' and str(e.get('txt', '')).startswith('#'):
            key = e['txt'][1:]
            if key in pex:
                r = pex[key]
                return r if r.get('t') != 'cst' else {'t': 'unk', 'txt': r['v']}
            return e
        out = dict(e)
        if 'c' in e:
            out['c'] = [subst(x, pex, depth) for x in e['c']]
        if 'e' in e and isinstance(e['e'], dict):
            out['e'] = subst(e['e'], pex, depth)
        return out

    for asg, pex in pending_calls:
        subs = []
        for la in local_assigns.get(asg['callee'], []):
            if la['target'] == '#' + asg['param'] and la['kind'] in ('=', 'S', 'R'):
                subs.append({'kind': la['kind'], 'expr': subst(la['expr'], pex), 'guard': subst(la.get('guard'), pex),
                             'callee_net': la['net'], 'callee_title': la.get('title', '')})
        asg['sub'] = subs
        all_assign.append(asg)
    for bid, c, p, tval in pending_timers:
        for la in local_assigns.get(c['callee'], []):
            if la['target'] == '#' + p and la['kind'] in sp.TIMER_OPS:
                pre = la.get('preset')
                if isinstance(pre, str) and pre.startswith('#') and pre[1:] in c['params']:
                    pre = c['params'][pre[1:]]
                all_assign.append({'block': bid, 'net': c['net'], 'title': c['title'], 'line': c['line'],
                                   'target': tval, 'kind': la['kind'], 'ttype': la.get('ttype'),
                                   'expr': subst(la['expr'], c['pexprs']), 'preset': pre, 'guard': c['guard'],
                                   'via': c['callee']})

    # callee names -> ids
    name2id = defaultdict(list)
    for b in blocks:
        name2id[b['name']].append(b['id'])
    for c in call_graph:
        ids = name2id.get(c['callee'])
        if ids:
            c['callee_id'] = ids[0] if len(ids) == 1 else '|'.join(ids)
        else:
            r = syms.by_name.get(c['callee'])
            c['callee_id'] = r[0]['addr'] if r else c['callee'].replace(' ', '')

    # ---------------- uploaded-program support: restore names from an offline export
    legacy = json.loads(Path(a.legacy).read_text(encoding='utf-8')) if a.legacy else None
    generic = re.compile(r'^(IN|OUT|IO)(\d+)$')
    if legacy:
        lif = dict(legacy.get('interfaces', {}))
        for c in legacy.get('calls', []):      # blocks whose source was not in the offline export (FB13 …)
            k = str(c.get('callee_id', ''))
            if k and k not in lif and c.get('params') and '|' not in k:
                lif[k] = list(c['params'].keys())

        def rename(callee_id, params):
            names = lif.get(callee_id or '')
            if not names or not params or not all(generic.match(k) for k in params):
                return params, {}
            out, mp = {}, {}
            for k, v in params.items():
                n = int(generic.match(k).group(2))
                nk = names[n] if n < len(names) else k
                out[nk] = v
                mp[k] = nk
            return out, mp
        for c in call_graph:
            c['params'], _ = rename(c.get('callee_id'), c['params'])
        cid = {c['line']: c.get('callee_id') for c in call_graph}
        for x in all_assign:
            if x['kind'] == 'CALL_OUT':
                newp, mp = rename(cid.get(x['line']), x.get('params', {}))
                x['params'] = newp
                x['param'] = mp.get(x['param'], x['param'])
        lb = {b['id']: b for b in legacy['blocks']}
        restored = 0
        for b in block_list:
            o = lb.get(b['id'])
            if o and len(o['networks']) == len(b['networks']) and not any(n['title'] for n in b['networks']):
                for n, on in zip(b['networks'], o['networks']):
                    n['title'], n['comment'] = on['title'], on['comment']
                restored += 1
        titles = {(b['id'], n['n']): n['title'] for b in block_list for n in b['networks']}
        for x in all_assign + call_graph:
            x['title'] = titles.get((x.get('block') or x.get('caller'), x['net']), x.get('title', ''))
        print(f'legacy names applied; network titles restored in {restored} blocks')

    # ---------------- reachability (blocks really executed: OBs and everything they call)
    edges = defaultdict(set)
    for c in call_graph:
        for x in str(c.get('callee_id', '')).split('|'):
            edges[c['caller']].add(x)
    reach = set()
    stack = [b['id'] for b in block_list if b['id'].startswith('OB')]
    while stack:
        x = stack.pop()
        if x in reach:
            continue
        reach.add(x)
        stack.extend(edges.get(x, ()))
    for b in block_list:
        if b.get('uncertain') and any(u in reach for u in b['uncertain']):
            reach.add(b['id'])
    for x in all_assign:
        if x['block'] not in reach:
            x['dead'] = True

    # ---------------- symbols
    symbols = {}
    for addr, r in syms.by_addr.items():
        symbols[addr] = {'name': r['name'], 'type': r['type'], 'comment': r['comment']}

    cfg = parse_cfg(a.cfg) if a.cfg else {'header': {}, 'rack': [], 'dp_slaves': [], 'profinet': []}

    model = {
        'source': {'awl': Path(a.awl).name, 'sdf': Path(a.sdf).name, 'cfg': Path(a.cfg).name if a.cfg else None,
                   'awl_lines': len(source_lines), 'greek_lost': text.count('�')},
        'hardware': cfg,
        'symbols': symbols,
        'ambiguous_symbols': ambiguous,
        'unresolved_operands': dict(sorted(unresolved.items(), key=lambda x: -x[1])[:300]),
        'blocks': block_list,
        'calls': call_graph,
        'assigns': [x for x in all_assign],
        'xref_read': {k: v[:60] for k, v in xr_read.items()},
        'xref_write': {k: v[:60] for k, v in xr_write.items()},
        'dbs': db_info,
        'udts': {k: udt_num.get(k) for k in udts},
        'alarm_locals': alarm_locals,
        'interfaces': iface_order,
        'uploaded_source': text.count('TITLE =\n') > 0.8 * max(1, text.count('TITLE =')) and '//' not in text,
        'reachable': sorted(reach),
        'not_called': sorted(b['id'] for b in block_list if b['id'] not in reach),
    }
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # source text kept separately (for the code viewer)
    (out.parent / 'source.awl.txt').write_text(text, encoding='utf-8')
    out.write_text(json.dumps(model, ensure_ascii=False), encoding='utf-8')
    print(f'blocks={len(block_list)} assigns={len(all_assign)} symbols={len(symbols)} '
          f'ambiguous={len(ambiguous)} unresolved={len(unresolved)} dp_slaves={len(cfg["dp_slaves"])}')


if __name__ == '__main__':
    main()
