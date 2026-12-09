#!/usr/bin/env python3
"""
Build a BrickMon logic model from a TIA Portal program *printout* (PDF "Microsoft Print to PDF")
plus the PLC tag table export (.xlsx).

TIA Portal cannot export LAD networks as source text, but its printout keeps the drawing as vector
graphics: contacts are two short vertical bars (a diagonal between them = normally-closed), coils
two arcs, boxes rectangles, wires horizontal/vertical lines.  This tool rebuilds every network as a
wire graph and computes the boolean expression feeding each coil / box, producing the same
model_base.json structure as build_model.py (STL sources) so the engine, the "why is it OFF"
tracer and the extractors work unchanged.

STL blocks in the printout are read as text (writes / reads only).

usage: python tia_pdf_model.py --pdf program.pdf --tags PLCTags.xlsx --out ../app/machines/B3/dechargeur/model_base.json
"""
import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import pdfplumber

ADDR = re.compile(r'^%(?:DB\d+\.DB[XBWD]\d+(?:\.\d)?|[IQM][BWD]?\d+(?:\.\d)?|[IQ]\d+\.\d|[TC]\d+|[IQ][BWD]\d+)(?::P)?$')
LIT = re.compile(r'^(-?\d+(\.\d+)?([eE][-+]?\d+)?|S5T#\S+|T#\S+|16#[0-9A-Fa-f]+|2#[01_]+|L#-?\d+|TRUE|FALSE|true|false)$')
CMP_OPS = ('==', '<>', '>=', '<=', '>', '<')
TYPE_SUFFIX = {'Int': 'I', 'DInt': 'D', 'Real': 'R', 'Word': 'I', 'DWord': 'D', 'Byte': 'I', 'Time': 'D',
               'UInt': 'I', 'UDInt': 'D', 'LReal': 'R', 'SInt': 'I', 'USInt': 'I'}
TOL = 1.6


def norm(op):
    """'%M1.2' -> 'M1.2', '%DB10.DBW8' -> 'DB10.DBW8'; literals unchanged; locals '#x' kept."""
    if op is None:
        return None
    op = op.strip().rstrip(',')
    if op.startswith('%'):
        return op[1:].replace(':P', '')
    return op


class UF:
    def __init__(self):
        self.p = {}

    def f(self, a):
        self.p.setdefault(a, a)
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def u(self, a, b):
        ra, rb = self.f(a), self.f(b)
        if ra != rb:
            self.p[ra] = rb


def on_seg(pt, s):
    x, y = pt
    x0, y0, x1, y1 = s
    if abs(y0 - y1) < 0.6:   # horizontal
        return abs(y - y0) <= TOL and min(x0, x1) - TOL <= x <= max(x0, x1) + TOL
    if abs(x0 - x1) < 0.6:   # vertical
        return abs(x - x0) <= TOL and min(y0, y1) - TOL <= y <= max(y0, y1) + TOL
    return False


def AND(parts):
    parts = [p for p in parts if p is not None and p != {'t': 'const', 'v': 1}]
    if any(p == {'t': 'const', 'v': 0} for p in parts):
        return {'t': 'const', 'v': 0}
    flat = []
    for p in parts:
        flat += p['c'] if p.get('t') == 'and' else [p]
    if not flat:
        return {'t': 'const', 'v': 1}
    return flat[0] if len(flat) == 1 else {'t': 'and', 'c': flat}


def OR(parts):
    parts = [p for p in parts if p is not None]
    if not parts:
        return None
    if any(p == {'t': 'const', 'v': 1} for p in parts):
        return {'t': 'const', 'v': 1}
    flat = []
    for p in parts:
        flat += p['c'] if p.get('t') == 'or' else [p]
    uniq = []
    for p in flat:
        if p not in uniq:
            uniq.append(p)
    return uniq[0] if len(uniq) == 1 else {'t': 'or', 'c': uniq}


class Page:
    def __init__(self, page, idx):
        self.idx = idx
        pg = page.dedupe_chars()
        self.words = [w for w in pg.extract_words(keep_blank_chars=True, x_tolerance=1.5, y_tolerance=1.5)
                      if w['text'].strip()]
        for w in self.words:
            w['text'] = w['text'].strip()
        # addresses wrapped on two lines: '%DB176.' + 'DBW3208'
        drop = set()
        for i, w in enumerate(self.words):
            if re.match(r'^%DB\d+\.$', w['text']):
                nx = [v for v in self.words if v is not w and abs(v['x0'] - w['x0']) < 6 and 0 < v['top'] - w['top'] < 11
                      and re.match(r'^DB[XBWD]\d', v['text'])]
                if nx:
                    w['text'] += nx[0]['text']
                    w['x1'] = max(w['x1'], nx[0]['x1'])
                    drop.add(id(nx[0]))
        # local / symbolic names wrapped on two lines: '#SELETTORE_' + 'AUTOMATICO'
        for i, w in enumerate(self.words):
            if id(w) in drop or not re.match(r'^(#|")[A-Za-z][\w.]*_$', w['text']):
                continue
            wc = (w['x0'] + w['x1']) / 2
            nx = [v for v in self.words if v is not w and id(v) not in drop and 0 < v['top'] - w['top'] < 11
                  and (abs(v['x0'] - w['x0']) < 4 or abs((v['x0'] + v['x1']) / 2 - wc) < 4)
                  and re.match(r'^[A-Za-z0-9][\w.]*"?$', v['text'])]
            if len(nx) == 1:
                w['text'] += nx[0]['text']
                w['x0'] = min(w['x0'], nx[0]['x0']); w['x1'] = max(w['x1'], nx[0]['x1'])
                drop.add(id(nx[0]))
        self.words = [w for w in self.words if id(w) not in drop]
        for w in self.words:
            w['cx'] = (w['x0'] + w['x1']) / 2
            w['cy'] = (w['top'] + w['bottom']) / 2
        self.lines = [(l['x0'], l['top'], l['x1'], l['bottom']) for l in page.lines]
        self.curves = [(c['x0'], c['top'], c['x1'], c['bottom'], len(c['pts'])) for c in page.curves]
        self.rects = [(r['x0'], r['top'], r['x1'], r['bottom']) for r in page.rects]
        self.height = page.height

    def text_lines(self):
        out = []
        grp = []
        for w in sorted(self.words, key=lambda w: w['top']):
            if grp and w['top'] - grp[0]['top'] > 2.2:
                ws = sorted(grp, key=lambda w: w['x0'])
                out.append((round(grp[0]['top']), ws[0]['x0'], '  '.join(v['text'] for v in ws), ws))
                grp = []
            grp.append(w)
        if grp:
            ws = sorted(grp, key=lambda w: w['x0'])
            out.append((round(grp[0]['top']), ws[0]['x0'], '  '.join(v['text'] for v in ws), ws))
        return out


_PDF = None


def _init_worker(path):
    global _PDF
    _PDF = pdfplumber.open(path)


def _load_page(i):
    pp = _PDF.pages[i]
    pg = Page(pp, i)
    pp.close()
    return pg


def operand_stack(words, cx, y, half=34, up=48, below=False):
    """Label stack of an element centred at cx on rung y: returns (address, symbol name)."""
    if below:
        cand = [w for w in words if abs(w['cx'] - cx) <= half and y + 3 <= w['top'] <= y + up]
        cand.sort(key=lambda w: w['top'])
    else:
        cand = [w for w in words if abs(w['cx'] - cx) <= half and y - up <= w['top'] and w['bottom'] <= y - 2]
        cand.sort(key=lambda w: (-w['top']))
    addr = None
    name = []
    for w in cand:
        t = w['text']
        if w.get('used'):
            continue
        if t.startswith('%') or t.startswith('#') or LIT.match(t):
            if addr is None or (not below and w['top'] < addr[1]['top'] and addr[0].startswith('%') is False):
                addr = (t, w)
                if not below:
                    break
    if addr and not below:
        # the symbol lines are directly under the address
        nws = [w for w in sorted(cand, key=lambda w: w['top']) if w['top'] > addr[1]['top'] - 0.5 and w is not addr[1]]
        name = [w['text'] for w in nws]
        for w in nws:
            w['used'] = True
    if addr:
        addr[1]['used'] = True
    return (addr[0] if addr else None), ' '.join(name).strip('"')


def parse_network(region, words, lines, curves, rects, ctx):
    """Rebuild one LAD network. region = (y0, y1) on the page. Returns (assigns, reads, calls, text, notes)."""
    y0, y1 = region
    L = [l for l in lines if y0 - 1 <= l[1] <= y1 + 1 and y0 - 1 <= l[3] <= y1 + 1
         and not (l[0] <= 63 and l[2] >= 811)            # frame
         and not (abs(l[0] - 62) < 1 and abs(l[2] - 62) < 1) and not (abs(l[0] - 812) < 1 and abs(l[2] - 812) < 1)]
    W = [w for w in words if y0 <= w['top'] <= y1]
    C = [c for c in curves if y0 <= c[1] <= y1]
    R = [r for r in rects if y0 <= r[1] <= y1 and 15 < (r[2] - r[0]) < 400 and 10 < (r[3] - r[1]) < 600]
    # boxes: keep the outer rectangle of each box (TIA draws outline + title band)
    boxes = []
    for r in sorted(R, key=lambda r: -(r[3] - r[1])):
        if not any(abs(r[0] - b[0]) < 1 and abs(r[2] - b[2]) < 1 and b[1] - 1 <= r[1] and r[3] <= b[3] + 1 for b in boxes):
            boxes.append(r)
    verts = [l for l in L if abs(l[0] - l[2]) < 0.6 and abs(l[1] - l[3]) >= 0.6]
    horiz = [l for l in L if abs(l[1] - l[3]) < 0.6 and abs(l[0] - l[2]) >= 0.6]
    diags = [l for l in L if abs(l[0] - l[2]) >= 0.6 and abs(l[1] - l[3]) >= 0.6]
    # contacts / compare elements: pairs of vertical bars of equal top/bottom
    bars = sorted([v for v in verts if 5 <= v[3] - v[1] <= 20], key=lambda v: (round(v[1]), v[0]))
    used = set()
    elements = []
    for i, a in enumerate(bars):
        if i in used:
            continue
        for j in range(i + 1, len(bars)):
            b = bars[j]
            if j in used or abs(a[1] - b[1]) > 0.8 or abs(a[3] - b[3]) > 0.8:
                continue
            dx = b[0] - a[0]
            h = a[3] - a[1]
            if h <= 10 and 4 <= dx <= 10:
                kind = 'contact'
            elif h > 10 and 8 <= dx <= 20:
                kind = 'compare'
            else:
                continue
            used.update((i, j))
            yc = (a[1] + a[3]) / 2
            el = {'kind': kind, 'xl': a[0], 'xr': b[0], 'y': yc, 'cx': (a[0] + b[0]) / 2, 'top': a[1], 'bot': a[3]}
            if kind == 'contact':
                el['nc'] = any(min(d[0], d[2]) >= a[0] - 0.5 and max(d[0], d[2]) <= b[0] + 0.5 and
                               min(d[1], d[3]) >= a[1] - 0.8 and max(d[1], d[3]) <= a[3] + 0.8 for d in diags)
                inner = [w['text'] for w in W if a[0] - 1 <= w['cx'] <= b[0] + 1 and a[1] - 1 <= w['cy'] <= a[3] + 1]
                el['edge'] = 'P' if 'P' in inner else 'N' if 'N' in inner else None
                el['not'] = 'NOT' in inner
                op, nm = operand_stack(W, el['cx'], el['top'] + 0.5)
                el['op'], el['name'] = op, nm
                if el['edge']:
                    el['mem'], _ = operand_stack(W, el['cx'], el['bot'], below=True)
            else:
                inner = [w for w in W if a[0] - 1 <= w['cx'] <= b[0] + 1 and a[1] - 2 <= w['cy'] <= a[3] + 2]
                opw = next((w['text'] for w in inner if w['text'] in CMP_OPS), None)
                typ = next((w['text'] for w in inner if w['text'] in TYPE_SUFFIX), 'Int')
                in1, _ = operand_stack(W, el['cx'], a[1], up=50)
                in2, _ = operand_stack(W, el['cx'], a[3], below=True, up=30)
                el.update({'cmp': opw or '==', 'type': typ, 'in1': in1, 'in2': in2})
            elements.append(el)
            break
    # coils: pairs of 2-point arcs
    arcs = sorted([c for c in C if c[4] <= 3 and 5 <= c[3] - c[1] <= 11], key=lambda c: (round(c[1]), c[0]))
    usedc = set()
    for i, a in enumerate(arcs):
        if i in usedc:
            continue
        for j in range(i + 1, len(arcs)):
            b = arcs[j]
            if j in usedc or abs(a[1] - b[1]) > 0.8 or not (6 <= b[0] - a[0] <= 18):
                continue
            usedc.update((i, j))
            yc = (a[1] + a[3]) / 2
            el = {'kind': 'coil', 'xl': a[0], 'xr': b[2], 'y': yc, 'cx': (a[0] + b[2]) / 2, 'top': a[1], 'bot': a[3]}
            inner = [w['text'] for w in W if a[0] - 1 <= w['cx'] <= b[2] + 1 and a[1] - 1 <= w['cy'] <= a[3] + 1]
            below = sorted([w for w in W if abs(w['cx'] - (a[0] + b[2]) / 2) <= 14 and a[3] - 1 <= w['top'] <= a[3] + 26],
                           key=lambda w: w['top'])
            neg = any(min(d[0], d[2]) >= a[0] - 0.5 and max(d[0], d[2]) <= b[2] + 0.5 and
                      min(d[1], d[3]) >= a[1] - 0.8 and max(d[1], d[3]) <= a[3] + 0.8 for d in diags)
            below = sorted([w for w in W if abs(w['cx'] - el['cx']) <= 14 and a[3] - 1 <= w['top'] <= a[3] + 26],
                           key=lambda w: w['top'])
            ck = '='
            preset = None
            for t in inner:
                if t in ('S', 'R', 'P', 'N'):
                    ck = t
                if t in ('SD', 'SE', 'SP', 'SS', 'SF', 'CU', 'CD', 'SC', 'SV', 'SA'):
                    ck = {'SP': 'SI', 'SF': 'SA', 'SE': 'SV', 'SD': 'SE', 'SS': 'SS'}.get(t, t)
                    preset = next((w['text'] for w in below[:3] if w['text'].upper().startswith(('S5T#', '%', 'C#'))), None)
            if below and below[0]['text'] in ('SD', 'SE', 'SP', 'SS', 'SF', 'CU', 'CD', 'SC', 'SV', 'SA'):
                ck = {'SP': 'SI', 'SF': 'SA', 'SE': 'SV', 'SD': 'SE', 'SS': 'SS'}.get(below[0]['text'], below[0]['text'])
                # STEP7 mnemonics: SD=on-delay (SE in German), SS=retentive (SS), SE=ext.pulse (SV), SP=pulse (SI), SF=off-delay (SA)
                preset = next((w['text'] for w in below[1:3] if w['text'].upper().startswith(('S5T#', '%', 'C#'))), None)
            if neg:
                ck = '=N'
            op, nm = operand_stack(W, el['cx'], el['top'] + 0.5)
            el.update({'ck': ck, 'op': op, 'name': nm, 'preset': preset})
            elements.append(el)
            break
    # boxes
    calls = []
    box_side = []
    for bx in boxes:
        x0, t0, x1, t1 = bx
        inside = [w for w in W if x0 - 0.5 <= w['x0'] and w['x1'] <= x1 + 0.5 and t0 - 0.5 <= w['top'] <= t1]
        title_w = sorted([w for w in inside if w['top'] <= t0 + 11], key=lambda w: w['x0'])
        title = ' '.join(w['text'] for w in title_w)
        above = sorted([w for w in W if x0 - 10 <= w['cx'] <= x1 + 10 and t0 - 40 <= w['top'] < t0 + 12], key=lambda w: -w['top'])
        blkw = next((w for w in above if re.match(r'^%(FB|FC|SFB|SFC)\d+$', w['text'])), None)
        blk = blkw['text'] if blkw else None
        instw = next((w for w in above if re.match(r'^%DB\d+$', w['text']) and (not blkw or w['top'] < blkw['top'])
                      and (not blkw or blkw['top'] - w['top'] < 30)), None)
        inst = instw['text'] if instw else None
        for w in above:
            if w is blkw or w is instw or (blkw and abs(w['top'] - blkw['top']) < 12 and w['text'].startswith('"')):
                w['used'] = True
        memw = next((w for w in above if ADDR.match(w['text']) and not w.get('used') and w['top'] < t0 - 0.5), None)
        mem_above = memw['text'] if memw else None
        if memw and not blk:
            memw['used'] = True

        lp = [l for l in horiz if abs(max(l[0], l[2]) - x0) <= TOL and t0 < l[1] < t1]
        rp = [l for l in horiz if abs(min(l[0], l[2]) - x1) <= TOL and t0 < l[1] < t1]
        pins_in, pins_out = [], []
        for l in sorted(lp, key=lambda l: l[1]):
            y = l[1]
            nmw = next((w for w in inside if w['x0'] <= x0 + 50 and abs(w['cy'] - y) <= 6 and w not in title_w), None)
            nm = nmw['text'] if nmw else ''
            if nmw:
                up = next((w for w in inside if abs(w['x0'] - nmw['x0']) < 3 and 5 < nmw['top'] - w['top'] < 10 and w not in title_w), None)
                if up and not any(abs(l2[1] - up['cy']) < 4 for l2 in lp):
                    nm = up['text'] + ('' if up['text'].endswith(('_', '/')) else ' ') + nm
            pins_in.append({'pin': nm, 'y': y, 'x': min(l[0], l[2]), 'op': None})
        for l in sorted(rp, key=lambda l: l[1]):
            y = l[1]
            nmw = next((w for w in inside if w['x1'] >= x1 - 50 and abs(w['cy'] - y) <= 6 and w not in title_w), None)
            nm = nmw['text'] if nmw else ''
            if nmw:
                up = next((w for w in inside if abs(w['x1'] - nmw['x1']) < 3 and 5 < nmw['top'] - w['top'] < 10 and w not in title_w), None)
                if up and not any(abs(l2[1] - up['cy']) < 4 for l2 in rp):
                    nm = up['text'] + ('' if up['text'].endswith(('_', '/')) else ' ') + nm
            pins_out.append({'pin': nm, 'y': y, 'x': max(l[0], l[2]), 'op': None})
        box_side.append((bx, pins_in, pins_out, inside))
        el = {'kind': 'box', 'title': title, 'block': blk, 'instance': inst, 'mem': mem_above, 'x0': x0, 'x1': x1,
              'top': t0, 'bot': t1, 'ins': pins_in, 'outs': pins_out, 'y': (pins_in[0]['y'] if pins_in else t0 + 20)}
        elements.append(el)
    def is_op(t, outside=False):
        return ADDR.match(t) or t.startswith('#') or (not outside and LIT.match(t))
    for bx, pins_in, pins_out, inside in box_side:
        x0, t0, x1, t1 = bx
        for pins, cond in ((pins_in, lambda w: x0 - 110 <= w['x1'] <= x0 + 0.5 and w['x0'] < x0),
                           (pins_out, lambda w: x1 - 0.5 <= w['x0'] <= x1 + 45)):
            cands = sorted([w for w in W if cond(w) and t0 - 4 <= w['top'] <= t1 + 2 and w not in inside and not w.get('used')
                            and is_op(w['text'], pins is pins_out)], key=lambda w: w['top'])
            free = list(pins)
            for w in cands:
                tgt = next((p for p in free if p['y'] >= w['cy'] - 4), None)
                if tgt is None:
                    continue
                if tgt['y'] - w['cy'] > 26:
                    continue
                tgt['op'] = w['text']
                w['used'] = True
                free.remove(tgt)
    # ---------------------------------------------------------------- wire graph
    segs = [(min(l[0], l[2]), min(l[1], l[3]), max(l[0], l[2]), max(l[1], l[3])) for l in horiz + verts
            if not any(l is bars[k] for k in used)]
    segs = [s for s in segs if not any(abs(s[0] - b[0]) < 0.6 and abs(s[1] - b[1]) < 0.6 and abs(s[3] - b[3]) < 0.6
                                       for b in [bars[k] for k in used])]
    uf = UF()
    for i, s in enumerate(segs):
        uf.f(i)
        ends = [(s[0], s[1]), (s[2], s[3])]
        for j in range(i):
            t = segs[j]
            if any(on_seg(p, t) for p in ends) or any(on_seg(p, s) for p in [(t[0], t[1]), (t[2], t[3])]):
                uf.u(i, j)
    # power rail: leftmost long vertical
    rails = [i for i, s in enumerate(segs) if s[0] == s[2] and s[3] - s[1] > 18 and s[0] < 320]
    rail_x = min((segs[i][0] for i in rails), default=None)
    rail_nets = {uf.f(i) for i in rails if rail_x is not None and abs(segs[i][0] - rail_x) < 1}

    def net_at(x, y):
        for i, s in enumerate(segs):
            if on_seg((x, y), s):
                return uf.f(i)
        return None

    def opexpr(op):
        a = norm(op)
        if not a:
            return {'t': 'unk', 'd': 'no operand'}
        if a.startswith('#'):
            return {'t': 'bit', 'a': f'#{ctx["block"]}.{a[1:]}'}
        return {'t': 'bit', 'a': a}
    drivers = defaultdict(list)     # net -> [(input net, condition)]
    side = []                       # (kind, element, input net)
    for el in elements:
        if el['kind'] in ('contact', 'compare'):
            ln, rn = net_at(el['xl'], el['y']), net_at(el['xr'], el['y'])
            if el['kind'] == 'contact':
                if el.get('not'):
                    cond = 'NOT'
                elif el.get('edge'):
                    cond = {'t': 'edge', 'e': opexpr(el['op'])}
                else:
                    cond = opexpr(el['op'])
                    if el['nc']:
                        cond = {'t': 'not', 'e': cond}
            else:
                cond = {'t': 'cmp', 'op': el['cmp'] + TYPE_SUFFIX.get(el['type'], 'I'), 'l': norm(el['in1']), 'r': norm(el['in2'])}
            if rn is not None:
                drivers[rn].append((ln, cond))
            el['ln'], el['rn'] = ln, rn
        elif el['kind'] == 'coil':
            ln, rn = net_at(el['xl'], el['y']), net_at(el['xr'], el['y'])
            el['ln'], el['rn'] = ln, rn
            if rn is not None:
                drivers[rn].append((ln, {'t': 'const', 'v': 1}))
            side.append(('coil', el, ln))
        else:
            en = next((p for p in el['ins'] if p['pin'] in ('EN', 'S', 'S1', 'CLK', 'IN', 'CU', 'CD')), el['ins'][0] if el['ins'] else None)
            ln = net_at(en['x'], en['y']) if en else None
            for p in el['ins']:
                p['net'] = net_at(p['x'], p['y'])
            for p in el['outs']:
                rn = net_at(p['x'], p['y'])
                p['net'] = rn
                if rn is None:
                    continue
                t = el['title'].split(' ')[0] if el['title'] else ''
                if p['pin'] == 'ENO':
                    drivers[rn].append((ln, {'t': 'const', 'v': 1}))
                elif t in ('SR', 'RS') and el['mem']:
                    drivers[rn].append((None, {'t': 'bit', 'a': norm(el['mem'])}))
                elif t in ('P_TRIG', 'N_TRIG', 'R_TRIG', 'F_TRIG'):
                    drivers[rn].append((ln, {'t': 'edge', 'e': {'t': 'unk', 'd': t}}))
                elif p['pin'] in ('Q', 'OUT') and not p['op']:
                    drivers[rn].append((ln, {'t': 'unk', 'd': f'{t}.{p["pin"]}'}))
            side.append(('box', el, ln))
    memo = {}

    def expr(net, depth=0):
        if net is None:
            return None
        if net in rail_nets:
            return {'t': 'const', 'v': 1}
        if net in memo:
            return memo[net]
        if depth > 60:
            return {'t': 'unk', 'd': 'loop'}
        memo[net] = {'t': 'unk', 'd': 'cycle'}
        parts = []
        for ln, cond in drivers.get(net, []):
            if cond == 'NOT':
                inner = expr(ln, depth + 1)
                parts.append({'t': 'not', 'e': inner} if inner else None)
                continue
            if ln is None and cond.get('t') == 'bit':
                parts.append(cond)
                continue
            parts.append(AND([expr(ln, depth + 1), cond]) if ln is not None else None)
        r = OR(parts)
        memo[net] = r
        return r
    assigns, reads, notes = [], set(), []

    def leaves(e, acc):
        if not e:
            return acc
        if e.get('t') == 'bit':
            acc.add(e['a'])
        elif e.get('t') == 'cmp':
            for k in ('l', 'r'):
                if e.get(k) and re.match(r'^(DB|[IQM]|T|C)', str(e[k])):
                    acc.add(e[k])
        for c in e.get('c', []):
            leaves(c, acc)
        if e.get('e'):
            leaves(e['e'], acc)
        return acc
    for kind, el, ln in sorted(side, key=lambda s: (s[1].get('y', 0), s[1].get('xl', s[1].get('x0', 0)))):
        e = expr(ln)
        if kind == 'coil':
            if not el['op']:
                notes.append(f'coil without operand at y={el["y"]:.0f}')
                continue
            tgt = norm(el['op'])
            if tgt.startswith('#'):
                tgt = f'#{ctx["block"]}.{tgt[1:]}'
            a = {'target': tgt, 'kind': {'=N': '='}.get(el['ck'], el['ck']), 'expr': e if el['ck'] != '=N' else {'t': 'not', 'e': e},
                 'name': el['name']}
            if el['preset']:
                a['preset'] = el['preset']
            assigns.append(a)
            reads |= leaves(e, set()) if isinstance(reads, set) else set()
        else:
            t = (el['title'] or '').split(' ')
            op = t[0] if t else ''
            ins = {p['pin'] or f'IN{i}': p for i, p in enumerate(el['ins'])}
            outs = {p['pin'] or f'OUT{i}': p for i, p in enumerate(el['outs'])}
            if el['block'] or el['instance']:
                params = {k: norm(p['op']) for k, p in ins.items() if p['op']}
                params.update({k: norm(p['op']) for k, p in outs.items() if p['op']})
                # logic wired into an input pin (contacts instead of an operand), e.g. FC176 SET, FB190 Imp_conteggio
                pin_exprs = {k: expr(p['net']) for k, p in ins.items()
                             if not p['op'] and p.get('net') is not None and k != 'EN'}
                calls.append({'callee': norm(el['block']) or op, 'title': el['title'], 'instance': norm(el['instance']),
                              'params': params, 'guard': e, 'pin_exprs': pin_exprs})
                for k, p in outs.items():
                    if p['op'] and k != 'ENO':
                        assigns.append({'target': norm(p['op']), 'kind': 'CALL_OUT', 'param': k, 'expr': e,
                                        'callee': norm(el['block'])})
                continue
            if op in ('SR', 'RS') and el['mem']:
                m = norm(el['mem'])
                sp = next((p for k, p in ins.items() if k in ('S', 'S1')), None)
                rp = next((p for k, p in ins.items() if k in ('R', 'R1')), None)
                if sp:
                    assigns.append({'target': m, 'kind': 'S', 'expr': expr(sp['net']) if sp['net'] is not None else opexpr(sp['op'])})
                if rp:
                    assigns.append({'target': m, 'kind': 'R', 'expr': expr(rp['net']) if rp['net'] is not None else opexpr(rp['op'])})
                for k, p in outs.items():
                    if p['op']:
                        assigns.append({'target': norm(p['op']), 'kind': '=', 'expr': {'t': 'bit', 'a': m}})
                continue
            if op in ('P_TRIG', 'N_TRIG') and el['mem'] is not None:
                for k, p in outs.items():
                    if p['op']:
                        assigns.append({'target': norm(p['op']), 'kind': '=', 'expr': {'t': 'edge', 'e': e}})
                continue
            # MOVE / CONV / ADD ... : transfers to OUT operands under the EN condition
            src = [norm(p['op']) for k, p in ins.items() if p['op'] and k not in ('EN',)]
            for k, p in outs.items():
                if p['op'] and k != 'ENO':
                    assigns.append({'target': norm(p['op']), 'kind': 'T', 'expr': e, 'op': op, 'src': src})
            for s_ in src:
                if s_ and re.match(r'^(DB|[IQM][BWD]?|T|C)\d', s_):
                    reads.add(s_) if isinstance(reads, set) else None
    return assigns, calls, notes, elements


def expr_text(e, sym):
    if e is None:
        return '?'
    t = e.get('t')
    if t == 'bit':
        n = sym.get(e['a'], {}).get('name')
        return f'{e["a"]}' + (f' "{n}"' if n and n != e['a'] else '')
    if t == 'const':
        return 'TRUE' if e['v'] else 'FALSE'
    if t == 'not':
        return 'NOT ' + expr_text(e['e'], sym)
    if t == 'and':
        return ' AND '.join((f'({expr_text(c, sym)})' if c.get('t') == 'or' else expr_text(c, sym)) for c in e['c'])
    if t == 'or':
        return ' OR '.join(expr_text(c, sym) for c in e['c'])
    if t == 'cmp':
        return f'{e["l"]} {e["op"][:-1]} {e["r"]}'
    if t == 'edge':
        return 'EDGE(' + expr_text(e.get('e'), sym) + ')'
    return f'<{e.get("d", "?")}>'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--pdf', required=True)
    ap.add_argument('--tags', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--pages', help='a-b for testing')
    a = ap.parse_args()
    import openpyxl
    wb = openpyxl.load_workbook(a.tags, read_only=True)
    symbols = {}
    for ws in wb.worksheets:
        hdr = None
        for row in ws.iter_rows(values_only=True):
            if hdr is None:
                hdr = [str(c or '') for c in row]
                continue
            r = dict(zip(hdr, row))
            ad = r.get('Logical Address')
            if not ad:
                continue
            ad = norm(str(ad))
            symbols[ad] = {'name': str(r.get('Name') or ''), 'type': str(r.get('Data Type') or ''),
                           'comment': str(r.get('Comment') or '')}
    by_name = {v['name']: k for k, v in symbols.items()}
    pdf = pdfplumber.open(a.pdf)
    p_from, p_to = 0, len(pdf.pages)
    pdf.close()
    import multiprocessing as mp
    pool = mp.Pool(max(1, min(4, mp.cpu_count())), initializer=_init_worker, initargs=(a.pdf,))
    if a.pages:
        p_from, p_to = [int(x) for x in a.pages.split('-')]
    blocks, assigns, calls, dbs, source = [], [], [], {}, []
    interfaces = {}
    cur = None
    cur_net = None
    pending = []     # regions of the current network not yet parsed: (pageobj, y0, y1)

    def flush_net():
        nonlocal pending
        if not cur or cur_net is None or cur['lang'] != 'LAD' or not pending:
            pending = []
            return
        for pg, y0, y1 in pending:
            ctx = {'block': cur['id']}
            try:
                asg, cl, notes, els = parse_network((y0, y1), pg.words, pg.lines, pg.curves, pg.rects, ctx)
            except Exception as ex:   # keep going – one odd drawing must not stop the whole program
                asg, cl, notes, els = [], [], [f'parse error: {ex}'], []
            line0 = len(source) + 1
            for x in asg:
                x.update({'block': cur['id'], 'net': cur_net['n'], 'line': line0, 'title': cur_net['title'],
                          'page': pg.idx + 1})
                assigns.append(x)
                txt = expr_text(x.get('expr'), symbols)
                k = x['kind']
                lhs = x['target'] + (f' "{symbols[x["target"]]["name"]}"' if x['target'] in symbols else '')
                if k == '=':
                    source.append(f'      {lhs} := {txt};')
                elif k in ('S', 'R'):
                    source.append(f'      IF {txt} THEN {k}ET {lhs};'.replace('RET', 'RESET'))
                elif k == 'T':
                    source.append(f'      IF {txt} THEN {lhs} := {x.get("op", "MOVE")}({", ".join(map(str, x.get("src", [])))});')
                elif k == 'CALL_OUT':
                    source.append(f'      {lhs} := {x.get("callee")}.{x.get("param")};')
                else:
                    source.append(f'      TIMER {lhs} {k} {x.get("preset", "")} WHEN {txt};')
            for c in cl:
                c.update({'caller': cur['id'], 'net': cur_net['n'], 'line': len(source) + 1, 'page': pg.idx + 1})
                calls.append(c)
                source.append(f'      CALL {c["callee"]}' + (f', {c["instance"]}' if c['instance'] else '') +
                              f' ({", ".join(f"{k}:={v}" for k, v in c["params"].items())})' +
                              (f'   // EN = {expr_text(c["guard"], symbols)}' if c.get('guard') not in (None, {'t': 'const', 'v': 1}) else ''))
            for n_ in notes:
                source.append(f'      // {n_}')
        pending = []

    stl_buf = []

    stl_nets = defaultdict(list)    # block id -> [(net no, title, [(source line, code)])]

    def flush_stl():
        nonlocal stl_buf
        if not cur or not stl_buf:
            stl_buf = []
            return
        rows = []
        for ln_no, code in stl_buf:
            source.append('      ' + code)
            rows.append((len(source), code))
        stl_nets[cur['id']].append((cur_net['n'] if cur_net else 1, cur_net['title'] if cur_net else '', rows))
        stl_buf = []
        return
        opened = None
        for ln_no, code in stl_buf:
            m = re.match(r'^(OPN|AUF)\s+(.+)$', code)
            if m:
                o = m.group(2).strip()
                o = by_name.get(o.strip('"'), o)
                mm = re.match(r'%?DB(\d+)', o.lstrip('%'))
                opened = mm.group(1) if mm else None
                continue
            m = re.match(r'^(=|S|R|T)\s+(.+)$', code)
            if m:
                o = m.group(2).strip().rstrip(';')
                ad = by_name.get(o.strip('"')) if o.startswith('"') and '.' not in o else norm(o)
                if ad and ad.startswith('DB') and not ad.startswith('DB') is False and opened and re.match(r'^DB[XBWD]\d', ad):
                    ad = f'DB{opened}.{ad}'
                elif ad and re.match(r'^DB[XBWD]\d', ad) and opened:
                    ad = f'DB{opened}.{ad}'
                if ad:
                    assigns.append({'target': ad, 'kind': {'=': '=', 'S': 'S', 'R': 'R', 'T': 'T'}[m.group(1)],
                                    'expr': {'t': 'unk', 'd': 'STL'}, 'block': cur['id'], 'net': cur_net['n'] if cur_net else 1,
                                    'line': len(source), 'title': '', 'stl': True})
            m = re.match(r'^(CALL|UC|CC)\s+(.+)$', code)
            if m:
                calls.append({'callee': m.group(2).split(',')[0].strip(), 'caller': cur['id'], 'net': cur_net['n'] if cur_net else 1,
                              'line': len(source), 'params': {}, 'instance': None, 'title': ''})
        stl_buf = []

    for pg in pool.imap(_load_page, range(p_from, p_to), chunksize=4):
        pi = pg.idx
        tl = pg.text_lines()
        heads = []    # (y, kind, payload)
        for y, x, txt, ws in tl:
            m = re.match(r'^(.+?)\s*\[(OB|FB|FC|DB)(\d+)\]$', txt)
            if m and x < 70 and not txt.startswith(('Name', 'Network', 'Nom', 'Réseau')):
                heads.append((y, 'block', (m.group(1), m.group(2) + m.group(3))))
                continue
            m = re.match(r'^(?:Name|Nom)\s+(.+?)\s+(?:Number|Numéro)\s+(\d+)\s+Type\s+(\S+)\s+(?:Language|Langage)\s+(\S+)', txt)
            if m:
                # French TIA Portal printouts: CONT = LAD, LOG = FBD, LIST = STL (German: KOP, FUP, AWL)
                lang = {'CONT': 'LAD', 'KOP': 'LAD', 'LOG': 'FBD', 'FUP': 'FBD', 'LIST': 'STL', 'AWL': 'STL'}.get(m.group(4), m.group(4))
                heads.append((y, 'props', (m.group(3), lang)))
                continue
            m = re.match(r'^(?:Network|Réseau) (\d+)\s?:\s*(.*)$', txt)
            if m and x < 70:
                heads.append((y, 'net', (int(m.group(1)), m.group(2).strip())))
                continue
            if txt.startswith(('Name  Data type', 'Nom  Type de don')):
                heads.append((y, 'tblhdr', 'Offset' in txt or 'Décalage' in txt))
                continue
            mm = re.match(r'^(Input|Output|InOut|Static|Temp|Constant|Return)$', txt.strip())
            if mm:
                heads.append((y, 'sec', mm.group(1)))
                continue
            mm = re.match(r'^(\S+(?: \S+)*?)\s+(Bool|Int|DInt|Real|Word|DWord|Byte|Timer|Counter|Time|S5Time|Char|UInt|UDInt|LReal|Struct|Array|String|Block_DB|Any|Pointer)\b(?:\s+(\d+)\.(\d))?', txt.strip())
            if mm and x < 120:
                heads.append((y, 'ifc', (mm.group(1).strip(), mm.group(2), mm.group(3), mm.group(4))))
                continue
            m = re.match(r'^(\d{4})\s+(.*)$', txt)
            if m and x < 70:
                heads.append((y, 'stl', (int(m.group(1)), re.sub(r'\s{2,}', ' ', m.group(2)).strip())))
        heads.sort()
        y_prev = 62.0
        for y, kind, pl in heads + [(pg.height - 40, 'end', None)]:
            if cur and cur_net is not None and cur['lang'] == 'LAD' and y - y_prev > 8:
                pending.append((pg, y_prev, y - 1))
            if kind == 'block':
                flush_net(); flush_stl()
                if cur:
                    cur['end'] = len(source)
                name, bid = pl
                cur = {'id': bid, 'name': name, 'kind': None, 'lang': None, 'start': len(source) + 1, 'end': None,
                       'networks': [], 'num': int(re.sub(r'\D', '', bid)), 'page': pi + 1}
                blocks.append(cur)
                cur_net = None
                source.append(f'BLOCK {bid} "{name}"')
                y_prev = y + 12
            elif kind == 'props' and cur:
                cur['kind'] = {'OB': 'ORGANIZATION_BLOCK', 'FB': 'FUNCTION_BLOCK', 'FC': 'FUNCTION', 'DB': 'DATA_BLOCK'}.get(pl[0], pl[0])
                cur['lang'] = pl[1]
                y_prev = y + 10
            elif kind == 'net' and cur:
                flush_net(); flush_stl()
                cur_net = {'n': pl[0], 'title': pl[1], 'line': len(source) + 1, 'comment': ''}
                cur['networks'].append(cur_net)
                source.append(f'NETWORK {pl[0]}' + (f'   // {pl[1]}' if pl[1] else ''))
                y_prev = y + 10
            elif kind == 'tblhdr' and cur:
                cur['_offsets'] = pl
                if cur['lang'] == 'DB':
                    dbs.setdefault(cur['num'], {'name': cur['name'], 'fields': []})['optimized'] = not pl
            elif kind == 'sec' and cur:
                cur['_sec'] = pl
            elif kind == 'ifc' and cur:
                nm_, typ_, ob_, obit_ = pl
                if cur['lang'] == 'DB' and not cur.get('_offsets', True):
                    dbs.setdefault(cur['num'], {'name': cur['name'], 'fields': []})['fields'].append(
                        {'name': nm_, 'type': typ_, 'offset': None})
                elif cur['lang'] == 'DB' and ob_ is not None:
                    dbs.setdefault(cur['num'], {'name': cur['name'], 'fields': []})['fields'].append(
                        {'name': nm_, 'type': typ_, 'offset': f'{ob_}.{obit_}'})
                elif not cur['networks'] and cur.get('_sec') in ('Input', 'Output', 'InOut'):
                    interfaces.setdefault(cur['id'], {})[nm_] = {'Input': 'VAR_INPUT', 'Output': 'VAR_OUTPUT',
                                                                'InOut': 'VAR_IN_OUT'}[cur['_sec']]
            elif kind == 'stl' and cur:
                stl_buf.append(pl)
                y_prev = y + 8
            else:
                y_prev = y
        if (pi + 1) % 50 == 0:
            print(f'  page {pi + 1}/{p_to}  blocks={len(blocks)} assigns={len(assigns)}', file=sys.stderr)
    flush_net(); flush_stl()
    if cur:
        cur['end'] = len(source)
    # --------------------------------------------------------------- STL networks through the STEP 7 STL parser
    sys.path.insert(0, str(Path(__file__).parent))
    import stlparse as sp

    class Syms:
        def resolve(self, name):
            ad = by_name.get(name)
            return (ad, None) if ad else (None, None)
    dbsym = {b['name']: b['num'] for b in blocks if b['id'].startswith('DB')}
    dblayout = {}
    for n_, d in dbs.items():
        lay = {}
        for f in d['fields']:
            if not f.get('offset'):
                continue
            b_, bit = f['offset'].split('.')
            lay[f['name']] = (int(b_), int(bit) if f['type'] == 'Bool' else None, f['type'].upper())
        dblayout[n_] = lay
    EN2DE = {'A': 'U', 'AN': 'UN', 'A(': 'U(', 'AN(': 'UN(', 'JC': 'SPB', 'JCN': 'SPBN', 'JU': 'SPA', 'JCB': 'SPBB',
             'JNB': 'SPBNB', 'JMZ': 'SPZ', 'JN': 'SPN', 'JP': 'SPP', 'JM': 'SPM', 'JZ': 'SPZ', 'BEC': 'BEB', 'BEU': 'BEA',
             'JL': 'SPL', 'LOOP': 'LOOP'}
    stl_temps = defaultdict(list)
    n_stl = 0
    for bid, nets in stl_nets.items():
        blk = next(b for b in blocks if b['id'] == bid)
        lines = [(0, 'FUNCTION X : VOID'), (0, 'BEGIN')]
        netmap = []
        for nno, title, rows in nets:
            lines.append((rows[0][0], 'NETWORK'))
            lines.append((rows[0][0], 'TITLE =' + title))
            netmap.append(nno)
            fixed = []
            in_call = False
            for ln, code in rows:
                code = re.sub(r'\s*//.*$', '', code).strip()
                if not code:
                    continue
                if re.match(r'^CALL\s', code):
                    if in_call:
                        fixed[-1] = (fixed[-1][0], fixed[-1][1].rstrip(',') + ')')
                    fixed.append((ln, code + ' ('))
                    in_call = True
                    continue
                mp_ = re.match(r'^([A-Za-z_][^:=]*?)\s*:=(.*)$', code) if in_call else None
                if mp_:
                    # parameter names may contain '/' or blanks ('ACC_1/100 SEC MAX 2SEC') – the STL parser wants a word
                    pn = re.sub(r'\W+', '_', mp_.group(1).strip())
                    fixed.append((ln, f'{pn} :={mp_.group(2).strip()},'))
                    continue
                if in_call:
                    if fixed[-1][1].endswith(' ('):
                        fixed[-1] = (fixed[-1][0], fixed[-1][1][:-2])
                    else:
                        fixed[-1] = (fixed[-1][0], fixed[-1][1].rstrip(',') + ')')
                    in_call = False
                fixed.append((ln, code))
            if in_call:
                fixed[-1] = (fixed[-1][0], fixed[-1][1][:-2] if fixed[-1][1].endswith(' (') else fixed[-1][1].rstrip(',') + ')')
            for ln, code in fixed:
                c = code
                if re.match(r'^CALL\s|^[A-Za-z_][\w ]*\s*:=', c):
                    lines.append((ln, re.sub(r'(:=\s*)%', r'\1', c)))
                    continue
                m = re.match(r'^([A-Za-z_]\w{0,3}:)?\s*(\S+)(.*)$', c)
                if m:
                    lab, op, rest = m.group(1) or '', m.group(2), m.group(3)
                    op = EN2DE.get(op, op)
                    rest = re.sub(r'(^|\s)%', r'\1', rest)
                    c = f'{lab} {op}{rest}'.strip()
                lines.append((ln, c))
        lines.append((0, 'END_FUNCTION'))
        stl_temps.setdefault(bid, [])
        try:
            ctx = sp.ParseCtx(Syms(), dbsym, dblayout, bid)
            nets_, asg, rd, wr, cls = sp.analyse_block({'id': bid, 'name': blk['name'], 'kind': 'FUNCTION', 'lines': lines}, ctx)
        except Exception as ex:
            print(f'  STL {bid}: {ex}', file=sys.stderr)
            continue
        for x in asg:
            if x.get('local'):
                x['block'] = bid
                stl_temps[bid].append(x)
                continue
            x['net'] = netmap[x['net'] - 1] if 0 < x['net'] <= len(netmap) else x['net']
            x['block'] = bid
            x['stl'] = True
            assigns.append(x)
            n_stl += 1
        for c in cls:
            c['caller'] = bid
            c['net'] = netmap[c['net'] - 1] if 0 < c['net'] <= len(netmap) else c['net']
            c['callee'] = c['callee'].strip('"')
            calls.append(c)
    print(f'  STL assignments: {n_stl}', file=sys.stderr)
    # --------------------------------------------------------------- cross references, call tree
    xr, xw = defaultdict(list), defaultdict(list)

    def leaves(e, acc):
        if not e or not isinstance(e, dict):
            return acc
        if e.get('t') == 'bit':
            acc.add(e['a'])
        if e.get('t') == 'cmp':
            for k in ('l', 'r'):
                v = e.get(k)
                if v and re.match(r'^(DB\d|[IQM][BWD]?\d|[TC]\d)', str(v)):
                    acc.add(v)
        for c in e.get('c', []):
            leaves(c, acc)
        leaves(e.get('e'), acc)
        return acc
    for x in assigns:
        xw[x['target']].append({'block': x['block'], 'net': x['net'], 'line': x['line'], 'kind': x['kind']})
        for l_ in leaves(x.get('expr'), set()) | set(s for s in x.get('src', []) if s):
            xr[l_].append({'block': x['block'], 'net': x['net'], 'line': x['line']})
    for c in calls:
        for v in c['params'].values():
            if v and re.match(r'^(DB\d|[IQM][BWD]?\d|[TC]\d)', v):
                xr[v].append({'block': c['caller'], 'net': c['net'], 'line': c['line']})
        for pe in (c.get('pin_exprs') or {}).values():
            for l_ in leaves(pe, set()):
                xr[l_].append({'block': c['caller'], 'net': c['net'], 'line': c['line']})
    ids = {b['id'] for b in blocks}
    name2id = {b['name']: b['id'] for b in blocks}
    for c in calls:
        cid = c['callee']
        if cid not in ids:
            cid = name2id.get(cid.strip('"'), cid)
        c['callee_id'] = cid
    # outputs / in-outs of calls written to real addresses (interfaces read from the block headers)
    have = {(x['block'], x['net'], x['target']) for x in assigns if x['kind'] == 'CALL_OUT'}
    for c in calls:
        itf = interfaces.get(c['callee_id'], {})
        for prm, v in c['params'].items():
            if itf.get(prm) not in ('VAR_OUTPUT', 'VAR_IN_OUT') or not isinstance(v, str):
                continue
            vv = v.strip()
            ad = by_name.get(vv.strip('"')) if vv.startswith('"') else norm(vv)
            if not ad or ad.startswith('#') or not re.match(r'^(DB\d|[IQM][BWD]?\d|[TC]\d)', ad):
                continue
            if (c['caller'], c['net'], ad) in have:
                continue
            assigns.append({'target': ad, 'kind': 'CALL_OUT', 'param': prm, 'callee': c['callee_id'], 'block': c['caller'],
                            'net': c['net'], 'line': c['line'], 'title': c.get('title', ''), 'expr': c.get('guard'),
                            'dead': c['caller'] in []})
    # outputs of a call written to a TEMP of the caller, then copied out ('A #LAMPADA_CICLO / = Q130.0')
    tmp_out = defaultdict(list)
    for c in calls:
        itf = interfaces.get(c['callee_id'], {})
        for prm, v in c['params'].items():
            if isinstance(v, str) and v.strip().startswith('#') and itf.get(prm) in ('VAR_OUTPUT', 'VAR_IN_OUT'):
                tmp_out[(c['caller'], v.strip())].append(c | {'_prm': prm})
    for x in assigns:
        e = x.get('expr') or {}
        if x['kind'] == '=' and e.get('t') == 'unk' and (x['block'], str(e.get('txt'))) in tmp_out:
            cs = [c for c in tmp_out[(x['block'], e['txt'])] if c['line'] <= x['line']]
            if cs:
                c = max(cs, key=lambda c: c['line'])
                x.update({'kind': 'CALL_OUT', 'param': c['_prm'], 'callee': c['callee_id'], 'via': e['txt'], 'expr': c.get('guard')})
    # substitute the callee logic into each call output (diagnosis can then see through FC101 etc.)
    def actual(v):
        if not isinstance(v, str):
            return None
        vv = v.strip()
        ad = by_name.get(vv.strip('"')) if vv.startswith('"') else norm(vv)
        if ad and re.match(r'^([IQM]\d+\.\d|DB\d+\.DBX\d+\.\d|[TC]\d+$)', ad):
            return {'t': 'bit', 'a': ad}
        if vv.upper() in ('TRUE', '1'):
            return {'t': 'const', 'v': 1}
        if vv.upper() in ('FALSE', '0'):
            return {'t': 'const', 'v': 0}
        return {'t': 'unk', 'txt': vv}

    def subst(e, pfx, pex, depth=0):
        if not isinstance(e, dict) or depth > 8:
            return e
        if e.get('t') in ('bit', 'unk'):
            nm = str(e.get('a') or e.get('txt') or '')
            if nm.startswith(pfx) and nm[len(pfx):] in pex:
                r = actual(pex[nm[len(pfx):]])
                if r is not None:
                    return r
            return e
        o = dict(e)
        if 'c' in e:
            o['c'] = [subst(y, pfx, pex, depth + 1) for y in e['c']]
        if isinstance(e.get('e'), dict):
            o['e'] = subst(e['e'], pfx, pex, depth + 1)
        return o
    local_by_blk = defaultdict(list)
    for x in assigns:
        if str(x['target']).startswith('#'):
            local_by_blk[x['block']].append(x)
    call_at = {(c['caller'], c['line']): c for c in calls}
    nsub = 0
    for x in assigns:
        if x['kind'] != 'CALL_OUT' or x.get('sub'):
            continue
        c = call_at.get((x['block'], x['line']))
        if not c:
            cs = [c for c in calls if c['caller'] == x['block'] and c['callee_id'] == x.get('callee') and c['net'] == x['net']]
            c = cs[0] if cs else None
        if not c:
            continue
        pfx = f"#{c['callee_id']}."
        subs = []
        for la in local_by_blk.get(c['callee_id'], []):
            if la['target'] in (pfx + x['param'], '#' + x['param']) and la['kind'] in ('=', 'S', 'R'):
                subs.append({'kind': la['kind'], 'expr': subst(la.get('expr'), pfx, c['params']),
                             'guard': subst(la.get('guard'), pfx, c['params']), 'callee_net': la['net'],
                             'callee_title': la.get('title', '')})
        # caller TEMPs passed as actuals ('A "SAUT1" / = #SELETTORE_AUTOMATICO' before the CALL): inline them
        tl = {}
        for la in sorted(local_by_blk.get(x['block'], []) + stl_temps.get(x['block'], []), key=lambda la: la['line']):
            if la['kind'] == '=' and la['line'] < c['line']:
                tl[la['target']] = la.get('expr')
        tpx = {k[1:]: k for k in tl}

        def inl(e, d=0):
            if not isinstance(e, dict) or d > 8:
                return e
            if e.get('t') == 'unk' and str(e.get('txt', '')) in tl and isinstance(tl[e['txt']], dict):
                return tl[e['txt']]
            o = dict(e)
            if 'c' in e:
                o['c'] = [inl(y, d + 1) for y in e['c']]
            if isinstance(e.get('e'), dict):
                o['e'] = inl(e['e'], d + 1)
            return o
        for sb in subs:
            sb['expr'] = inl(sb['expr'])
            sb['guard'] = inl(sb['guard'])
        if subs:
            x['sub'] = subs
            x['params'] = c['params']
            nsub += 1
    print(f'call outputs with callee logic: {nsub}')
    for b in blocks:
        b.pop('_sec', None)
        b.pop('_offsets', None)
    children = defaultdict(set)
    for c in calls:
        children[c['caller']].add(c['callee_id'])
    reach = set()
    stack = [b['id'] for b in blocks if b['id'].startswith('OB')]
    while stack:
        b = stack.pop()
        if b in reach:
            continue
        reach.add(b)
        stack += list(children.get(b, ()))
    for c in calls:
        if c.get('instance'):
            reach.add(c['instance'])
    not_called = sorted(b['id'] for b in blocks if b['id'] not in reach and not b['id'].startswith('DB'))
    for x in assigns:
        if x['block'] in not_called:
            x['dead'] = True
    model = {
        'source': {'pdf': Path(a.pdf).name, 'tags': Path(a.tags).name, 'format': 'TIA Portal printout (LAD rebuilt from vector graphics)',
                   'pages': p_to - p_from, 'awl_lines': len(source), 'greek_lost': 0},
        'hardware': {'header': {}, 'rack': [], 'dp_slaves': [], 'profinet': []},
        'symbols': symbols, 'ambiguous_symbols': {}, 'unresolved_operands': [],
        'blocks': [{k: v for k, v in b.items() if k != 'num'} for b in blocks],
        'calls': calls, 'assigns': assigns, 'xref_read': dict(xr), 'xref_write': dict(xw),
        'dbs': {str(k): v for k, v in dbs.items()}, 'udts': {}, 'alarm_locals': {}, 'interfaces': interfaces,
        'uploaded_source': False, 'reachable': sorted(reach), 'not_called': not_called,
    }
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(model, ensure_ascii=False), encoding='utf-8')
    (out.parent / 'source.awl.txt').write_text('\n'.join(source) + '\n', encoding='utf-8')
    unk = sum(1 for x in assigns if 'unk' in json.dumps(x.get('expr')))
    print(f'blocks={len(blocks)} networks={sum(len(b["networks"]) for b in blocks)} assigns={len(assigns)} calls={len(calls)} '
          f'symbols={len(symbols)} with_unknown={unk} not_called={len(not_called)}')


if __name__ == '__main__':
    main()
