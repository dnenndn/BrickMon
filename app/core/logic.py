"""
Live evaluation of the PLC logic model + "why is it OFF?" diagnosis.

Three-valued logic: 1 / 0 / None (unknown: not read, indirect addressing,
block parameter, edge pulse ...).
"""
import json
import re
from collections import defaultdict
from pathlib import Path

from . import addr as A


class LogicModel:
    def __init__(self, data_dir):
        d = Path(data_dir)
        self.base = json.loads((d / 'model_base.json').read_text(encoding='utf-8'))
        self.machine = json.loads((d / 'machine.json').read_text(encoding='utf-8'))
        src = d / 'source.awl.txt'
        self.source = src.read_text(encoding='utf-8').splitlines() if src.exists() else []
        self.symbols = self.base['symbols']
        self.writers = defaultdict(list)      # live writers (blocks that execute)
        self.dead_writers = defaultdict(list) # writers in blocks that are never called
        for x in self.base['assigns']:
            (self.dead_writers if x.get('dead') else self.writers)[x['target']].append(x)
        self.timer_cfg = {}
        self._tb_cache = {}
        for t, lst in self.writers.items():
            if t.startswith('T') and t[1:].isdigit():
                for x in lst:
                    if x['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                        self.timer_cfg.setdefault(t, x)
        self.xread = self.base['xref_read']
        self.xwrite = self.base['xref_write']
        self.blocks = {b['id']: b for b in self.base['blocks']}
        # search index
        self.index = []
        for ad, s in self.symbols.items():
            self.index.append((ad, s['name'], s.get('comment', '')))
        known = set(self.symbols)
        for ad in set(self.writers) | set(self.xread):
            if ad not in known and A.parse(ad):
                self.index.append((ad, '', ''))

    # ------------------------------------------------------------ meta
    def sym(self, ad):
        return self.symbols.get(ad, {}).get('name', '')

    def comment(self, ad):
        return self.symbols.get(ad, {}).get('comment', '')

    def search(self, q, limit=60):
        q = q.strip().lower()
        if not q:
            return []
        qa = q.upper().replace(' ', '')
        out = []
        for ad, n, c in self.index:
            score = 0
            if ad.upper() == qa:
                score = 100
            elif ad.upper().startswith(qa):
                score = 60
            elif q in n.lower():
                score = 40
            elif q in c.lower():
                score = 20
            if score:
                out.append((score, ad, n, c))
        out.sort(key=lambda r: (-r[0], r[1]))
        return [{'addr': a, 'name': n, 'comment': c} for _, a, n, c in out[:limit]]

    def network_source(self, block_id, net):
        b = self.blocks.get(block_id)
        if not b:
            return None
        nets = b['networks']
        cur = next((n for n in nets if n['n'] == net), None)
        if not cur:
            return None
        nxt = next((n for n in nets if n['n'] == net + 1), None)
        end = (nxt['line'] - 1) if nxt else b['end']
        return {'block': block_id, 'block_name': b['name'], 'net': net, 'title': cur['title'],
                'first_line': cur['line'], 'lines': self.source[cur['line'] - 1:end]}

    # ------------------------------------------------------------ evaluation
    def operand_value(self, txt, snap, typ='I'):
        """Evaluate compare operand: address, constant or small arithmetic string."""
        if txt is None:
            return None
        t = str(txt).strip()
        if t.startswith('(') and t.endswith(')'):
            inner = t[1:-1]
            depth = 0
            for i, ch in enumerate(inner):
                if ch == '(':
                    depth += 1
                elif ch == ')':
                    depth -= 1
                elif depth == 0 and ch in '+-*/' and i > 0:
                    l = self.operand_value(inner[:i], snap, typ)
                    r = self.operand_value(inner[i + 1:], snap, typ)
                    if l is None or r is None:
                        return None
                    try:
                        return {'+': l + r, '-': l - r, '*': l * r, '/': (l // r if typ != 'R' else l / r) if r else None}[ch]
                    except Exception:
                        return None
            return None
        m = re.match(r'^(L#|B#16#|W#16#|DW#16#|2#)?(-?[0-9A-Fa-f.]+)$', t)
        if m and not re.match(r'^[A-Za-z]', t.replace('L#', '').replace('B#16#', '').replace('W#16#', '').replace('DW#16#', '')):
            pre, val = m.groups()
            try:
                if pre and '16#' in pre:
                    return int(val, 16)
                if pre == '2#':
                    return int(val, 2)
                return float(val) if '.' in val else int(val)
            except ValueError:
                return None
        if t.upper().startswith('S5T#'):
            return A.s5t_text_to_ms(t)
        a = A.parse(t)
        if not a:
            return None
        if typ == 'R' and a.kind == 'dword':
            return snap.get_real(a)
        return snap.get(a)

    def leaf_value(self, ad, snap, depth=0):
        a = A.parse(ad)
        if not a:
            return None
        if a.kind == 'timer':
            return self.timer_bit(ad, snap, depth)
        if a.kind == 'counter':
            v = snap.get(a)
            return None if v is None else int(v > 0)
        if a.kind != 'bit':
            v = snap.get(a)
            return None if v is None else int(v != 0)
        return snap.get(a)

    def timer_bit(self, t, snap, depth=0):
        rem = snap.get(t)
        cfg = self.timer_cfg.get(t)
        if rem is None:
            return None
        if not cfg:
            return int(rem > 0)
        # timer inputs reference other timers: memoise per snapshot (else the evaluation explodes)
        ck = (id(snap), getattr(snap, 'ts', 0), t)
        c = self.__dict__.setdefault('_tb_cache', {})
        if ck in c:
            return c[ck]
        if len(c) > 20000:
            c.clear()
        c[ck] = None   # cycle guard
        inp = self.eval(cfg['expr'], snap, depth + 1) if depth < 4 else None
        r = self._timer_out(cfg, inp, rem)
        c[ck] = r
        return r

    @staticmethod
    def _timer_out(cfg, inp, rem):
        k = cfg['kind']
        if k in ('SE', 'SS', 'SD'):
            if inp is None:
                return None if rem == 0 else 0
            return int(bool(inp) and rem == 0)
        if k in ('SA', 'SF'):
            if inp is None:
                return 1 if rem > 0 else None
            return int(bool(inp) or rem > 0)
        return int(rem > 0)

    def eval(self, e, snap, depth=0):
        if e is None:
            return None
        t = e.get('t')
        if t == 'bit':
            return self.leaf_value(e['a'], snap, depth)
        if t == 'const':
            return e['v']
        if t == 'not':
            v = self.eval(e['e'], snap, depth)
            return None if v is None else 1 - v
        if t == 'and':
            vals = [self.eval(c, snap, depth) for c in e['c']]
            if 0 in vals:
                return 0
            return None if None in vals else 1
        if t == 'or':
            vals = [self.eval(c, snap, depth) for c in e['c']]
            if 1 in vals:
                return 1
            return None if None in vals else 0
        if t == 'xor':
            vals = [self.eval(c, snap, depth) for c in e['c']]
            if None in vals:
                return None
            r = 0
            for v in vals:
                r ^= v
            return r
        if t == 'cmp':
            typ = e['op'][-1]
            l = self.operand_value(e['l'], snap, typ)
            r = self.operand_value(e['r'], snap, typ)
            if l is None or r is None:
                return None
            op = e['op'][:-1]
            return int({'==': l == r, '<>': l != r, '>': l > r, '<': l < r, '>=': l >= r, '<=': l <= r}[op])
        if t == 'edge':
            return None  # a one-scan pulse cannot be observed by polling
        if t == 'val':
            return self.leaf_value(e['a'], snap, depth)
        return None

    # ------------------------------------------------------------ explanation
    def label(self, ad):
        n = self.sym(ad)
        c = self.comment(ad)
        return {'addr': ad, 'name': n, 'comment': c}

    def explain(self, e, snap, depth=0):
        """Annotated tree for the UI."""
        if e is None:
            return None
        t = e.get('t')
        v = self.eval(e, snap)
        node = {'t': t, 'v': v}
        if t == 'bit':
            node.update(self.label(e['a']))
            a = A.parse(e['a'])
            if a and a.kind == 'timer':
                node['timer_ms'] = snap.get(a)
                cfg = self.timer_cfg.get(e['a'])
                if cfg:
                    node['timer_type'] = cfg['kind']
                    node['preset'] = cfg.get('preset')
                    node['preset_ms'] = A.s5t_text_to_ms(cfg.get('preset'))
            node['has_writers'] = e['a'] in self.writers
        elif t == 'not':
            node['c'] = [self.explain(e['e'], snap, depth + 1)]
        elif t in ('and', 'or', 'xor'):
            node['c'] = [self.explain(c, snap, depth + 1) for c in e['c']]
        elif t == 'cmp':
            typ = e['op'][-1]
            node.update({'op': e['op'], 'l': e['l'], 'r': e['r'],
                         'lv': self.operand_value(e['l'], snap, typ), 'rv': self.operand_value(e['r'], snap, typ),
                         'lname': self.sym(e['l']) if isinstance(e['l'], str) else '',
                         'rname': self.sym(e['r']) if isinstance(e['r'], str) else ''})
        elif t == 'edge':
            node['dir'] = e['dir']
            node['c'] = [self.explain(e['e'], snap, depth + 1)]
        elif t == 'const':
            node['v'] = e['v']
        else:
            node['txt'] = e.get('txt', '')
        return node

    def blockers(self, e, snap, want=1, depth=0):
        """Leaves preventing expression from reaching `want`. Returns list of (addr|desc, value, want)."""
        if e is None or depth > 40:
            return []
        v = self.eval(e, snap)
        if v == want:
            return []
        t = e.get('t')
        if t == 'bit':
            return [{'addr': e['a'], 'v': v, 'want': want}]
        if t == 'not':
            return self.blockers(e['e'], snap, 1 - want, depth + 1)
        if t == 'const':
            return [{'desc': f'constant {e["v"]} (logic permanently {"TRUE" if e["v"] else "FALSE"})', 'v': e['v'], 'want': want}]
        if t == 'cmp':
            typ = e['op'][-1]
            return [{'desc': f'{e["l"]} {e["op"]} {e["r"]}', 'cmp': True, 'v': v, 'want': want,
                     'lv': self.operand_value(e['l'], snap, typ), 'rv': self.operand_value(e['r'], snap, typ),
                     'l': e['l'], 'r': e['r']}]
        if t == 'edge':
            return [{'desc': 'edge (one-scan pulse)', 'v': None, 'want': want, 'inner': self.blockers(e['e'], snap, want, depth + 1)}]
        if t in ('and', 'or'):
            conj = (t == 'and') == (want == 1)
            if conj:
                # every child must reach want: collect from children that don't
                out = []
                for c in e['c']:
                    if self.eval(c, snap) != want:
                        out.extend(self.blockers(c, snap, want, depth + 1))
                return out
            # any child reaching want is enough: pick the child with fewest blockers
            best = None
            for c in e['c']:
                b = self.blockers(c, snap, want, depth + 1)
                if best is None or (len(b) < len(best) and b):
                    best = b
            return best or []
        return [{'desc': e.get('txt', t), 'v': v, 'want': want}]

    def why(self, ad, snap, want=None):
        """Explain the current value of an address: all writers with live logic."""
        a = A.parse(ad)
        cur = self.leaf_value(ad, snap) if a and (a.is_bit or a.kind in ('timer', 'counter')) else snap.get(a) if a else None
        if want is None and cur is not None and a and a.is_bit:
            want = 1 - cur
        writers = []
        for w in self.writers.get(ad, []):
            item = {'block': w['block'], 'block_name': self.blocks.get(w['block'], {}).get('name', ''), 'net': w['net'],
                    'title': w.get('title', ''), 'line': w['line'], 'kind': w['kind']}
            if w.get('guard') is not None:
                item['guard'] = self.explain(w['guard'], snap)
                item['guard_v'] = self.eval(w['guard'], snap)
            if w['kind'] == 'CALL_OUT':
                item['callee'] = w['callee']
                item['param'] = w['param']
                item['subs'] = []
                for s in w.get('sub', []):
                    item['subs'].append({'kind': s['kind'], 'tree': self.explain(s['expr'], snap),
                                         'v': self.eval(s['expr'], snap),
                                         'blockers': self.describe_blockers(self.blockers(s['expr'], snap, self._want_for(s['kind'], want)), snap)})
            elif 'expr' in w:
                item['tree'] = self.explain(w['expr'], snap)
                item['v'] = self.eval(w['expr'], snap)
                if want is not None:
                    item['blockers'] = self.describe_blockers(
                        self.blockers(w['expr'], snap, self._want_for(w['kind'], want)), snap)
                if w['kind'] in ('SE', 'SA', 'SV', 'SI', 'SS', 'SD'):
                    item['preset'] = w.get('preset')
                    item['preset_ms'] = A.s5t_text_to_ms(w.get('preset'))
            else:
                item['src'] = w.get('src')
            writers.append(item)
        dead = [{'block': w['block'], 'net': w['net'], 'kind': w['kind'], 'title': w.get('title', '')}
                for w in self.dead_writers.get(ad, [])]
        info = {'addr': ad, **self.label(ad), 'value': cur, 'want': want, 'writers': writers, 'dead_writers': dead,
                'read_by': self.xread.get(ad, [])[:40], 'written_by': self.xwrite.get(ad, [])[:40]}
        if a and a.kind == 'timer':
            info['timer_ms'] = snap.get(a)
            cfg = self.timer_cfg.get(ad)
            if cfg:
                info['timer_type'] = cfg['kind']
                info['preset'] = cfg.get('preset')
        if not writers:
            info['note'] = self.origin_note(ad)
        return info

    @staticmethod
    def _want_for(kind, want):
        # to make a bit become `want`: '=' needs expr==want; 'S' needs expr==1 when want 1; 'R' needs expr==1 when want 0
        if kind in ('=', 'CALL_OUT', 'T'):
            return want if want is not None else 1
        if kind == 'S':
            return 1
        if kind == 'R':
            return 1
        if kind in ('SE', 'SS', 'SD', 'SA', 'SV', 'SI'):
            return 1
        return want if want is not None else 1

    def describe_blockers(self, bl, snap):
        out = []
        for b in bl:
            d = dict(b)
            if 'addr' in b:
                d.update(self.label(b['addr']))
                d['origin'] = self.origin_note(b['addr'])
            out.append(d)
        return out

    def origin_note(self, ad):
        a = A.parse(ad)
        if not a:
            return ''
        if a.area == 'I':
            return 'physical input / field device (sensor, button, drive status) – check the device, wiring and module LED'
        if a.area == 'Q':
            return 'output' if ad in self.writers else 'output not written in the exported logic'
        if a.kind == 'timer':
            return 'timer'
        if ad in self.writers:
            return 'internal memory (logic)'
        if a.area == 'DB':
            return 'data value (HMI/recipe/communication) – not written by the exported logic'
        return 'memory not written by the exported logic (HMI, communication, indirect write)'

    def trace(self, ad, snap, want=None, max_depth=8):
        """Follow the chain of blocking conditions down to physical inputs."""
        chain = []
        seen = set()
        root_causes = []

        def walk(addr, want, depth, path):
            if depth > max_depth or (addr, want) in seen:
                return
            seen.add((addr, want))
            a = A.parse(addr)
            cur = self.leaf_value(addr, snap) if a else None
            ws = self.writers.get(addr, [])
            if not ws or (a and a.area == 'I'):
                root_causes.append({'addr': addr, **self.label(addr), 'v': cur, 'want': want,
                                    'origin': self.origin_note(addr), 'path': path})
                return
            for w in ws:
                exprs = []
                if w['kind'] == 'CALL_OUT':
                    exprs = [(s['kind'], s['expr']) for s in w.get('sub', [])]
                elif 'expr' in w:
                    exprs = [(w['kind'], w['expr'])]
                for kind, ex in exprs:
                    if kind == 'R' and want == 1:
                        # bit must be set and must not be reset
                        if self.eval(ex, snap) == 1:
                            chain.append({'addr': addr, 'kind': 'R', 'block': w['block'], 'net': w['net'],
                                          'msg': 'RESET condition is active'})
                            for b in self.blockers(ex, snap, 0)[:6]:
                                if 'addr' in b:
                                    walk(b['addr'], b['want'], depth + 1, path + [addr])
                        continue
                    if kind == 'S' and want == 0:
                        continue
                    tw = self._want_for(kind, want)
                    v = self.eval(ex, snap)
                    if v == tw:
                        continue
                    bl = self.blockers(ex, snap, tw)
                    chain.append({'addr': addr, **self.label(addr), 'kind': kind, 'block': w['block'], 'net': w['net'],
                                  'title': w.get('title', ''),
                                  'blockers': self.describe_blockers(bl, snap)[:10]})
                    for b in bl[:8]:
                        if 'addr' in b:
                            walk(b['addr'], b['want'], depth + 1, path + [addr])

        a = A.parse(ad)
        cur = self.leaf_value(ad, snap) if a else None
        if want is None:
            want = 1 - cur if cur in (0, 1) else 1
        walk(ad, want, 0, [])
        return {'addr': ad, **self.label(ad), 'value': cur, 'want': want, 'chain': chain[:80],
                'root_causes': root_causes[:40]}

    # ------------------------------------------------------------ stuck finder
    def waiting_for(self, ad, snap):
        """For a set S/R memory: what its RESET (next step) is waiting for."""
        out = []
        for w in self.writers.get(ad, []):
            if w['kind'] == 'R' and 'expr' in w:
                out.append({'block': w['block'], 'net': w['net'], 'title': w.get('title', ''),
                            'blockers': self.describe_blockers(self.blockers(w['expr'], snap, 1), snap)[:8]})
        return out

    def all_addresses(self):
        """Every address referenced by the logic (used to build the read plan)."""
        s = set(self.writers) | set(self.xread)
        return [x for x in s if A.parse(x)]
