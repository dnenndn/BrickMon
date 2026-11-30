"""
STL (AWL) source parser for STEP 7 V5.x generated sources.

Turns every logic network into evaluable expression trees so that a runtime
can answer "why is this output OFF?".  Handles German mnemonics (U/O/E/A/Z),
nested parentheses, edges, comparisons, S5 timers, counters, conditional
jumps (as guards), local/temporary bits (inlined), CALL parameter bindings,
symbol table resolution and data block layouts (absolute address of every
DB field).

Output is plain JSON-able dicts; see build_model.py.
"""
import re
import csv
from collections import defaultdict

# ----------------------------------------------------------------- addresses
AREA_MAP = {  # German -> international
    'E': 'I', 'A': 'Q', 'M': 'M', 'T': 'T', 'Z': 'C', 'L': 'L',
    'EB': 'IB', 'EW': 'IW', 'ED': 'ID', 'AB': 'QB', 'AW': 'QW', 'AD': 'QD',
    'MB': 'MB', 'MW': 'MW', 'MD': 'MD', 'PEB': 'PIB', 'PEW': 'PIW', 'PED': 'PID',
    'PAB': 'PQB', 'PAW': 'PQW', 'PAD': 'PQD', 'LB': 'LB', 'LW': 'LW', 'LD': 'LD',
    'DBX': 'DBX', 'DBB': 'DBB', 'DBW': 'DBW', 'DBD': 'DBD',
    'DIX': 'DIX', 'DIB': 'DIB', 'DIW': 'DIW', 'DID': 'DID',
    'I': 'I', 'Q': 'Q', 'C': 'C', 'IB': 'IB', 'IW': 'IW', 'ID': 'ID', 'QB': 'QB', 'QW': 'QW', 'QD': 'QD',
    'FC': 'FC', 'FB': 'FB', 'DB': 'DB', 'SFC': 'SFC', 'SFB': 'SFB', 'OB': 'OB', 'UDT': 'UDT', 'VAT': 'VAT',
}

ABS_RE = re.compile(r'^(?:(DB)\s*(\d+)\s*\.\s*)?(PEB|PEW|PED|PAB|PAW|PAD|DBX|DBB|DBW|DBD|DIX|DIB|DIW|DID|EB|EW|ED|AB|AW|AD|MB|MW|MD|LB|LW|LD|SFC|SFB|FC|FB|DB|OB|UDT|VAT|E|A|M|T|Z|L|I|Q|C)\s*(\d+)(?:\.(\d))?$')


def norm_abs(text, open_db=None):
    """Normalise an absolute operand. Returns canonical string or None."""
    t = text.strip()
    m = ABS_RE.match(t)
    if not m:
        return None
    db, dbn, area, num, bit = m.groups()
    area = AREA_MAP.get(area, area)
    if area in ('DBX', 'DBB', 'DBW', 'DBD'):
        n = dbn or open_db
        prefix = f'DB{n}.' if n else 'DB?.'
        return prefix + area + num + (f'.{bit}' if bit is not None else '')
    if area in ('DIX', 'DIB', 'DIW', 'DID'):
        return 'DI.' + area + num + (f'.{bit}' if bit is not None else '')
    return area + num + (f'.{bit}' if bit is not None else '')


def sym_addr_norm(s):
    """Symbol-table address column -> canonical."""
    s = ' '.join(s.split())
    r = norm_abs(s)
    return r or s


# ----------------------------------------------------------------- symbols
class SymbolTable:
    def __init__(self, path):
        self.by_name = defaultdict(list)
        self.by_addr = {}
        with open(path, encoding='utf-8', errors='replace') as f:
            for row in csv.reader(f):
                if len(row) < 4 or not row[0].strip():
                    continue
                name = row[0].strip()
                addr = sym_addr_norm(row[1])
                dtype = row[2].strip()
                cmt = row[3].strip()
                rec = {'name': name, 'addr': addr, 'type': dtype, 'comment': cmt}
                self.by_name[name].append(rec)
                self.by_addr[addr] = rec

    def resolve(self, name):
        recs = self.by_name.get(name.strip())
        if not recs:
            return None, []
        if len(recs) == 1:
            return recs[0]['addr'], []
        return recs[0]['addr'], [r['addr'] for r in recs]


# ----------------------------------------------------------------- DB layouts
TYPE_SIZE = {'BYTE': 1, 'CHAR': 1, 'WORD': 2, 'INT': 2, 'S5TIME': 2, 'DATE': 2,
             'DWORD': 4, 'DINT': 4, 'REAL': 4, 'TIME': 4, 'TIME_OF_DAY': 4, 'TOD': 4,
             'DATE_AND_TIME': 8, 'DT': 8, 'TIMER': 2, 'COUNTER': 2, 'POINTER': 6, 'ANY': 10,
             'BLOCK_DB': 2, 'BLOCK_FC': 2, 'BLOCK_FB': 2}


class Layout:
    """Computes byte/bit offsets for STRUCT declarations (S7-300 rules)."""

    def __init__(self, udts):
        self.udts = udts  # name -> list of decl lines (raw)
        self.cache = {}

    def parse_decls(self, lines):
        """lines: declaration lines inside STRUCT ... END_STRUCT. Returns list of nodes."""
        nodes = []
        i = 0
        while i < len(lines):
            ln = lines[i].split('//')[0].strip()
            i += 1
            if not ln or ln.startswith('END_STRUCT'):
                continue
            m = re.match(r'^([A-Za-z_0-9]+)\s*:\s*(.*?)\s*;?\s*$', ln)
            if not m:
                continue
            name, typ = m.group(1), m.group(2).rstrip(';').strip()
            typ = re.sub(r':=.*$', '', typ).strip()
            arr = None
            ma = re.match(r'ARRAY\s*\[\s*(-?\d+)\s*\.\.\s*(-?\d+)\s*\]\s*OF\s*(.*)$', typ, re.I)
            if ma:
                arr = (int(ma.group(1)), int(ma.group(2)))
                typ = ma.group(3).strip()
            if typ.upper().startswith('STRUCT'):
                depth = 1
                sub = []
                while i < len(lines) and depth:
                    l2 = lines[i].split('//')[0].strip()
                    i += 1
                    if re.search(r':\s*STRUCT\b', l2) or re.search(r'ARRAY.*OF\s*STRUCT', l2):
                        depth += 1
                    if l2.startswith('END_STRUCT'):
                        depth -= 1
                        if depth == 0:
                            break
                    sub.append(l2)
                nodes.append({'name': name, 'kind': 'struct', 'children': self.parse_decls(sub), 'arr': arr})
            else:
                nodes.append({'name': name, 'kind': 'elem', 'type': typ.strip('" '), 'arr': arr})
        return nodes

    def assign(self, nodes, byte, bit, prefix, out):
        """Assign offsets; returns (byte, bit) after."""
        for n in nodes:
            reps = [None] if not n['arr'] else list(range(n['arr'][0], n['arr'][1] + 1))
            if n['arr']:
                # arrays start on even byte
                if bit:
                    byte += 1; bit = 0
                if byte % 2:
                    byte += 1
            for r in reps:
                path = prefix + n['name'] + (f'[{r}]' if r is not None else '')
                if n['kind'] == 'struct' or (n['kind'] == 'elem' and n['type'] in self.udts):
                    if bit:
                        byte += 1; bit = 0
                    if byte % 2:
                        byte += 1
                    children = n['children'] if n['kind'] == 'struct' else self.udt_nodes(n['type'])
                    out.append((path, byte, None, 'STRUCT'))
                    byte, bit = self.assign(children, byte, 0, path + '.', out)
                    if bit:
                        byte += 1; bit = 0
                    if byte % 2:
                        byte += 1
                    continue
                t = n['type'].upper()
                if t == 'BOOL':
                    out.append((path, byte, bit, 'BOOL'))
                    bit += 1
                    if bit == 8:
                        byte += 1; bit = 0
                    continue
                if bit:
                    byte += 1; bit = 0
                if t.startswith('STRING'):
                    ms = re.search(r'\[(\d+)\]', t)
                    size = (int(ms.group(1)) if ms else 254) + 2
                    if byte % 2: byte += 1
                else:
                    size = TYPE_SIZE.get(t, 2)
                    if size >= 2 and byte % 2:
                        byte += 1
                out.append((path, byte, None, t))
                byte += size
            if n['arr']:
                if bit:
                    byte += 1; bit = 0
                if byte % 2:
                    byte += 1
        return byte, bit

    def udt_nodes(self, name):
        if name not in self.cache:
            self.cache[name] = self.parse_decls(self.udts[name])
        return self.cache[name]


# ----------------------------------------------------------------- source split
BLOCK_RE = re.compile(r'^(ORGANIZATION_BLOCK|FUNCTION_BLOCK|FUNCTION|DATA_BLOCK|TYPE)\s+("[^"]*"|[A-Z]+\s*\d+)(.*)$')


def split_blocks(text):
    lines = text.splitlines()
    blocks = []
    cur = None
    for i, ln in enumerate(lines, 1):
        m = BLOCK_RE.match(ln)
        if m and cur is None:
            cur = {'kind': m.group(1), 'name': m.group(2).strip().strip('"'), 'quoted': m.group(2).startswith('"'),
                   'header': ln, 'start': i, 'lines': []}
            continue
        if cur is not None:
            if re.match(r'^END_(ORGANIZATION_BLOCK|FUNCTION_BLOCK|FUNCTION|DATA_BLOCK|TYPE)\b', ln):
                cur['end'] = i
                blocks.append(cur)
                cur = None
            else:
                cur['lines'].append((i, ln))
    return blocks


def struct_lines(block_lines):
    """Extract decl lines of the top STRUCT of TYPE/DATA_BLOCK."""
    out = []
    depth = 0
    started = False
    for _, ln in block_lines:
        s = ln.split('//')[0].strip()
        if not started:
            if s.startswith('STRUCT'):
                started = True; depth = 1
            continue
        if re.search(r':\s*STRUCT\b', s) or re.search(r'OF\s*STRUCT\b', s):
            depth += 1
        if s.startswith('END_STRUCT'):
            depth -= 1
            if depth == 0:
                break
        out.append(s)
    return out


# ----------------------------------------------------------------- expression helpers
def leaf(a, neg=False):
    n = {'t': 'bit', 'a': a}
    return {'t': 'not', 'e': n} if neg else n


def neg(e):
    if e['t'] == 'not':
        return e['e']
    if e['t'] == 'const':
        return {'t': 'const', 'v': 1 - e['v']}
    return {'t': 'not', 'e': e}


def build(terms):
    prods = []
    for t in terms:
        if not t:
            continue
        prods.append(t[0] if len(t) == 1 else {'t': 'and', 'c': t})
    if not prods:
        return {'t': 'const', 'v': 1}
    return prods[0] if len(prods) == 1 else {'t': 'or', 'c': prods}


CMP_OPS = {'==I', '<>I', '>I', '<I', '>=I', '<=I', '==D', '<>D', '>D', '<D', '>=D', '<=D',
           '==R', '<>R', '>R', '<R', '>=R', '<=R'}
TIMER_OPS = {'SE': 'on-delay', 'SV': 'pulse-ext', 'SI': 'pulse', 'SD': 'on-delay-ret', 'SS': 'on-delay-ret',
             'SA': 'off-delay', 'SF': 'off-delay'}
LOGIC_OPS = {'U', 'UN', 'O', 'ON', 'X', 'XN', 'A', 'AN'}


class ParseCtx:
    def __init__(self, syms, dbsym, dblayout, blockname):
        self.syms = syms
        self.dbsym = dbsym          # DB symbol -> number
        self.dblayout = dblayout    # dbnum -> {path: (byte,bit,type)}
        self.block = blockname
        self.unresolved = defaultdict(int)
        self.ambiguous = {}


def resolve_operand(op, ctx, open_db, locals_, write=False):
    """Returns (kind, value). kind: addr|local|param|const|indirect|unk"""
    op = op.strip()
    if not op:
        return 'unk', op
    if re.search(r'\[\s*(AR[12]|[A-Z]*[WD]\s*\d|#)', op) and not op.startswith('"'):
        return 'indirect', op
    if op.startswith('#'):
        return 'local', op
    if op.startswith('"'):
        m = re.match(r'^"([^"]*)"(.*)$', op)
        name, rest = m.group(1), m.group(2).strip()
        if rest.startswith('.'):
            # DB symbol + field path
            dbn = ctx.dbsym.get(name)
            path = rest[1:].replace(' ', '')
            if dbn is not None and dbn in ctx.dblayout:
                f = ctx.dblayout[dbn].get(path)
                if f:
                    b, bit, t = f
                    if bit is not None:
                        return 'addr', f'DB{dbn}.DBX{b}.{bit}'
                    size = TYPE_SIZE.get(t, 2)
                    area = {1: 'DBB', 2: 'DBW', 4: 'DBD'}.get(size, 'DBB')
                    return 'addr', f'DB{dbn}.{area}{b}'
            ctx.unresolved[op] += 1
            return 'unk', op
        addr, amb = ctx.syms.resolve(name)
        if addr is None:
            a2 = norm_abs(name)            # symbol deleted from the table but its name is an address ("M365.0")
            if a2:
                return 'addr', a2
            ctx.unresolved[op] += 1
            return 'unk', op
        if amb:
            ctx.ambiguous[name] = amb
            if write:
                # lost characters made two names equal: a written operand is not an input
                addr = next((c for c in amb if not c.startswith(('I', 'PI'))), addr)
        return 'addr', addr
    a = norm_abs(op, open_db)
    if a:
        if a.startswith(('L', 'LB', 'LW', 'LD')) and not a.startswith('LD') and re.match(r'^L\d', a):
            return 'local', a
        if re.match(r'^L[BWD]?\d', a):
            return 'local', a
        return 'addr', a
    if re.match(r'^-?\d', op) or op.startswith(('L#', 'S5T#', 'W#', 'B#', 'DW#', 'P#', 'T#', 'C#', '2#', "'")):
        return 'const', op
    return 'unk', op


def parse_statements(block):
    """Split code part of a logic block into networks of statements."""
    networks = []
    cur = None
    in_code = False
    pending_call = None
    for lineno, raw in block['lines']:
        line = raw.rstrip()
        s = line.strip()
        if not in_code:
            if s == 'BEGIN':
                in_code = True
            continue
        if s.startswith('NETWORK'):
            cur = {'title': '', 'comment': [], 'stmts': [], 'line': lineno}
            networks.append(cur)
            continue
        if cur is None:
            continue
        if s.startswith('TITLE =') or s.startswith('TITLE='):
            cur['title'] = s.split('=', 1)[1].strip()
            continue
        if pending_call is not None:
            # inside CALL parameter list
            body = s.split('//')[0].strip()
            m = re.match(r'^([A-Za-z_0-9]+)\s*:=\s*(.*?)[,)]?\s*;?\s*$', body)
            if m:
                val = m.group(2).strip().rstrip(',').rstrip(')').strip()
                pending_call['params'][m.group(1)] = val
            if body.endswith(');') or body.endswith(')'):
                cur['stmts'].append(pending_call)
                pending_call = None
            continue
        if not s or s.startswith('//'):
            if s.startswith('//') and not cur['stmts']:
                cur['comment'].append(s[2:].strip())
            continue
        code, _, cmt = line.partition('//')
        code = code.strip().rstrip(';').strip()
        label = None
        m = re.match(r'^([A-Za-z_][A-Za-z_0-9]{0,3}):\s*(.*)$', code)
        if m and not code.startswith(('L ', 'T ')):
            label, code = m.group(1), m.group(2).strip()
        if not code:
            if label:
                cur['stmts'].append({'op': 'NOP', 'arg': '', 'label': label, 'line': lineno})
            continue
        mc = re.match(r'^CALL\s+("[^"]*"(?:\s*,\s*(?:"[^"]*"|DB\s*\d+))?|[^(]+?)\s*(\(|$)', code)
        if mc:
            st = {'op': 'CALL', 'arg': mc.group(1).strip().rstrip(','), 'label': label, 'line': lineno,
                  'params': {}, 'cmt': cmt.strip()}
            if mc.group(2) == '(':
                pending_call = st
                rest = code[mc.end():].strip()
                for m2 in re.finditer(r'([A-Za-z_0-9]+)\s*:=\s*([^,)]+)', rest):
                    st['params'][m2.group(1)] = m2.group(2).strip()
                if rest.endswith(')'):
                    cur['stmts'].append(st); pending_call = None
            else:
                cur['stmts'].append(st)
            continue
        parts = code.split(None, 1)
        op = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ''
        # instructions like "U(" or "O(" glued
        if op.endswith('(') and op[:-1] in ('U', 'UN', 'O', 'ON', 'X', 'XN', 'A', 'AN'):
            pass
        cur['stmts'].append({'op': op, 'arg': arg, 'label': label, 'line': lineno, 'cmt': cmt.strip()})
    return networks


def analyse_block(block, ctx):
    """Produce assignments, reads, writes and calls for one logic block."""
    nets = parse_statements(block)
    assigns = []
    reads = defaultdict(list)
    writes = defaultdict(list)
    calls = []
    block_locals = {}  # local bit -> expr (persists across networks within block, like real temp)
    open_db = None
    for ni, net in enumerate(nets, 1):
        terms = [[]]
        first = True
        stack = []
        acc = []
        guards = []  # (label, expr)
        last_loaded = None
        where = {'block': ctx.block, 'net': ni, 'title': net['title']}

        def cur_expr():
            return build(terms)

        def guard_expr():
            if not guards:
                return None
            g = [x[1] for x in guards]
            return g[0] if len(g) == 1 else {'t': 'and', 'c': g}

        def operand_expr(arg, negate):
            kind, val = resolve_operand(arg, ctx, open_db, block_locals)
            if kind == 'addr':
                reads[val].append(where_line)
                e = leaf(val)
            elif kind == 'local':
                e = block_locals.get(val)
                if e is None:
                    e = {'t': 'unk', 'txt': val}
            elif kind == 'unk' and arg.strip() in ('BIE', 'OV', 'OS', 'BIE '):
                e = {'t': 'const', 'v': 1}
            elif kind == 'unk' and arg.strip() in ('==0', '<>0', '>0', '<0', '>=0', '<=0', 'UO'):
                e = {'t': 'unk', 'txt': 'status ' + arg}
            else:
                e = {'t': 'unk', 'txt': val}
            return neg(e) if negate else e

        for st in net['stmts']:
            op, arg = st['op'], st['arg']
            where_line = dict(where, line=st['line'])
            if st.get('label'):
                guards = [g for g in guards if g[0] != st['label']]
            opu = op.upper()
            # --- DB open tracking (explicit and via fully qualified access)
            mdb = re.match(r'^DB\s*(\d+)\s*\.', arg)
            if mdb:
                open_db = mdb.group(1)
            if opu == 'AUF' or opu == 'OPN':
                a = arg.strip()
                if a.startswith('"'):
                    open_db = str(ctx.dbsym.get(a.strip('"'), '?'))
                else:
                    m = re.match(r'^DB\s*(\d+)$', a)
                    open_db = m.group(1) if m else '?'
                continue
            # --- parentheses
            mp = re.match(r'^(U|UN|O|ON|X|XN|A|AN)\($', opu)
            if mp:
                stack.append((terms, first, mp.group(1)))
                terms = [[]]; first = True
                continue
            if opu == ')':
                sub = build(terms)
                terms, first, pop = stack.pop() if stack else ([[]], True, 'U')
                n = pop.endswith('N')
                e = neg(sub) if n else sub
                base = pop.rstrip('N')
                if first:
                    terms = [[e]]
                elif base in ('U', 'A'):
                    terms[-1].append(e)
                elif base == 'O':
                    terms.append([e])
                else:
                    terms = [[{'t': 'xor', 'c': [build(terms), e]}]]
                first = False
                continue
            if opu in LOGIC_OPS:
                if opu == 'O' and not arg:
                    terms.append([])
                    continue
                negate = opu.endswith('N')
                e = operand_expr(arg, negate)
                base = opu.rstrip('N')
                if first:
                    terms = [[e]]
                elif base in ('U', 'A'):
                    terms[-1].append(e)
                elif base == 'O':
                    terms.append([e])
                else:
                    terms = [[{'t': 'xor', 'c': [build(terms), e]}]]
                first = False
                continue
            if opu == 'NOT':
                terms = [[neg(build(terms))]]
                continue
            if opu in ('SET', 'CLR'):
                terms = [[{'t': 'const', 'v': 1 if opu == 'SET' else 0}]]
                first = True
                continue
            if opu in ('FP', 'FN'):
                kind, val = resolve_operand(arg, ctx, open_db, block_locals)
                terms = [[{'t': 'edge', 'dir': opu[1], 'e': build(terms), 'mem': val}]]
                if kind == 'addr':
                    writes[val].append(where_line)
                continue
            if opu in CMP_OPS:
                l = acc[-2] if len(acc) >= 2 else '?'
                r = acc[-1] if acc else '?'
                e = {'t': 'cmp', 'op': opu, 'l': l, 'r': r}
                if first:
                    terms = [[e]]
                else:
                    terms[-1].append(e)
                first = False
                continue
            if opu in ('L', 'LC'):
                kind, val = resolve_operand(arg, ctx, open_db, block_locals)
                if kind == 'addr':
                    reads[val].append(where_line)
                acc.append(val if kind in ('addr', 'const') else arg)
                acc = acc[-2:]
                last_loaded = val if kind in ('addr', 'const') else arg
                continue
            if opu in ('+I', '-I', '*I', '/I', '+D', '-D', '*D', '/D', '+R', '-R', '*R', '/R', 'MOD', '+') and len(acc) >= 1:
                if opu == '+' and arg:
                    acc[-1] = f'({acc[-1]}+{arg})'
                elif len(acc) >= 2:
                    acc = [f'({acc[-2]}{opu[0]}{acc[-1]})']
                continue
            if opu == 'T':
                kind, val = resolve_operand(arg, ctx, open_db, block_locals, write=True)
                if kind == 'addr':
                    writes[val].append(where_line)
                    assigns.append(dict(where_line, target=val, kind='T', src=acc[-1] if acc else '?',
                                        guard=guard_expr()))
                continue
            if opu in ('=', 'S', 'R'):
                kind, val = resolve_operand(arg, ctx, open_db, block_locals, write=True)
                e = cur_expr()
                if kind == 'local':
                    if opu == '=':
                        block_locals[val] = e
                    elif opu == 'S':
                        block_locals[val] = {'t': 'or', 'c': [block_locals.get(val, {'t': 'const', 'v': 0}), e]}
                    elif opu == 'R':
                        old = block_locals.get(val, {'t': 'const', 'v': 0})
                        block_locals[val] = {'t': 'const', 'v': 0} if (e.get('t') == 'const' and e.get('v') == 1) \
                            else {'t': 'and', 'c': [old, neg(e)]}
                    assigns.append(dict(where_line, target=val, kind=opu, expr=e, guard=guard_expr(), local=True))
                    first = True
                    continue
                if kind == 'addr':
                    writes[val].append(where_line)
                    k = opu
                    if val.startswith('T'):
                        k = 'R_T' if opu == 'R' else opu
                    if val.startswith('C'):
                        k = {'S': 'S_C', 'R': 'R_C'}.get(opu, opu)
                    assigns.append(dict(where_line, target=val, kind=k, expr=e, guard=guard_expr()))
                first = True
                continue
            if opu in TIMER_OPS:
                kind, val = resolve_operand(arg, ctx, open_db, block_locals)
                if kind in ('addr', 'local'):
                    if kind == 'addr':
                        writes[val].append(where_line)
                    assigns.append(dict(where_line, target=val, kind=opu, ttype=TIMER_OPS[opu], expr=cur_expr(),
                                        preset=last_loaded, guard=guard_expr(), local=(kind == 'local')))
                first = True
                continue
            if opu in ('ZV', 'ZR', 'CU', 'CD'):
                kind, val = resolve_operand(arg, ctx, open_db, block_locals)
                if kind == 'addr':
                    writes[val].append(where_line)
                    assigns.append(dict(where_line, target=val, kind=opu, expr=cur_expr(), guard=guard_expr()))
                first = True
                continue
            if opu in ('SPB', 'SPBN', 'SPBB', 'SPBNB', 'JC', 'JCN', 'JCB', 'JNB'):
                e = cur_expr()
                if opu in ('SPBN', 'SPBNB', 'JCN', 'JNB'):
                    guards.append((arg.strip(), e))
                else:
                    guards.append((arg.strip(), neg(e)))
                terms = [[{'t': 'const', 'v': 1}]]
                first = True
                continue
            if opu in ('SPA', 'JU', 'BEA', 'BE', 'BEB', 'LOOP', 'SPL'):
                first = True
                continue
            if opu in ('UC', 'CC', 'CALL'):
                target = arg.strip().rstrip(',')
                mt = re.match(r'^("[^"]*"|[^,\s]+(?:\s+\d+)?)\s*(?:,\s*("[^"]*"|.+))?$', target)
                instance = None
                if mt:
                    target = mt.group(1)
                    instance = (mt.group(2) or '').strip().strip('"') or None
                cname = target.strip('"') if target.startswith('"') else re.sub(r'\s+', ' ', target)
                params = st.get('params', {})
                g = guard_expr()
                if opu == 'CC':
                    g = cur_expr() if g is None else {'t': 'and', 'c': [g, cur_expr()]}
                pexprs = {}
                for p, v in params.items():
                    k2, v2 = resolve_operand(v, ctx, open_db, block_locals)
                    if k2 == 'addr':
                        pexprs[p] = {'t': 'bit', 'a': v2} if re.match(r'^(I|Q|M|T|C|DB\d+\.DBX)\d', v2) or '.DBX' in v2 else {'t': 'val', 'a': v2}
                    elif k2 == 'local':
                        pexprs[p] = block_locals.get(v2, {'t': 'unk', 'txt': v2})
                    elif k2 == 'const':
                        pexprs[p] = {'t': 'cst', 'v': v2}
                    else:
                        pexprs[p] = {'t': 'unk', 'txt': v}
                calls.append(dict(where_line, callee=cname, instance=instance, params=params, pexprs=pexprs, guard=g,
                                  open_db=open_db))
                # outputs bound to addresses
                for p, v in params.items():
                    kind, val = resolve_operand(v, ctx, open_db, block_locals)
                    if kind == 'addr':
                        # we cannot know direction from here; build_model fixes using callee interface
                        reads[val].append(where_line)
                first = True
                continue
            if opu in ('SAVE', 'BLD', 'NOP', 'TAR1', 'TAR2', 'LAR1', 'LAR2', '+AR1', '+AR2', 'TAK', 'INVI', 'INVD',
                       'SLW', 'SRW', 'SLD', 'SRD', 'UW', 'OW', 'XOW', 'UD', 'OD', 'XOD', 'ITD', 'DTR', 'RND', 'TRUNC',
                       'BTI', 'ITB', 'BTD', 'DTB', 'NEGI', 'NEGD', 'NEGR', 'ABS', 'SQRT', 'INC', 'DEC', 'ENT', 'POP',
                       'PUSH', 'TAD', 'TAW', 'CAW', 'CAD', 'FR', 'RLD', 'RRD'):
                if opu in ('UW', 'OW', 'XOW', 'UD', 'OD', 'XOD') and len(acc) >= 2:
                    acc = [f'({acc[-2]} {opu} {acc[-1]})']
                continue
        net['_n'] = ni
    return nets, assigns, reads, writes, calls


def interface_of(block):
    """Return {param: direction} for FC/FB interface sections."""
    out = {}
    mode = None
    for _, ln in block['lines']:
        s = ln.strip()
        if s == 'BEGIN':
            break
        if s in ('VAR_INPUT', 'VAR_OUTPUT', 'VAR_IN_OUT', 'VAR_TEMP', 'VAR', 'VAR_STAT'):
            mode = s
            continue
        if s == 'END_VAR':
            mode = None
            continue
        m = re.match(r'^([A-Za-z_0-9]+)\s*:', s)
        if m and mode in ('VAR_INPUT', 'VAR_OUTPUT', 'VAR_IN_OUT'):
            out[m.group(1)] = mode
    return out
