"""Clean PLC tag lists for every program, importable into TIA Portal (PLC tags .xlsx) and, for STEP 7 classic programs,
into the STEP 7 symbol table (.sdf).

For each program it merges:
  - the original symbol table (.sdf for STEP 7 classic, PLC tags .xlsx for TIA Portal);
  - what the program does with each address (model_base.json: reads / writes, blocks, the logic that sets a bit);
  - what BrickMon already knows (machine.json: alarm texts, cylinders, drives, counters, timers, kiln / dryer probes …).

and writes, per program, <name>_tags.xlsx with the sheets
  PLC Tags   exact TIA Portal import format (Name, Path, Data Type, Logical Address, Comment, Hmi …)
  Review     every tag: new name, original name, status, description, where it is used
  Blocks     blocks and data blocks of the symbol table (classic) – not part of a TIA tag table
  Read me
plus <name>_symbols.sdf for STEP 7 classic programs, and an overview workbook.

Status: kept · renamed (original name unreadable – characters lost in the export) · renamed (duplicate name) ·
NEW (deduced: used by the program but not in the symbol table) · not used (in the table, not found in the program).

    python export_tags.py --out ../docs/tags   (paths of the sources: see PROGRAMS below or --uploads)
"""
import argparse
import csv
import io
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parents[1]
MACH = ROOT / 'app' / 'machines'
TIA_HEAD = ['Name', 'Path', 'Data Type', 'Logical Address', 'Comment', 'Hmi Visible', 'Hmi Accessible', 'Hmi Writeable',
            'Typeobject ID', 'Version ID']
TYPE_TIA = {'BOOL': 'Bool', 'BYTE': 'Byte', 'WORD': 'Word', 'INT': 'Int', 'DWORD': 'DWord', 'DINT': 'DInt', 'REAL': 'Real',
            'TIMER': 'Timer', 'COUNTER': 'Counter', 'S5TIME': 'S5Time', 'TIME': 'Time', 'CHAR': 'Char', 'DATE': 'Date',
            'TIME_OF_DAY': 'Time_Of_Day'}
DE2EN = {'E': 'I', 'A': 'Q', 'EB': 'IB', 'AB': 'QB', 'EW': 'IW', 'AW': 'QW', 'ED': 'ID', 'AD': 'QD', 'PEW': 'PIW',
         'PAW': 'PQW', 'PEB': 'PIB', 'PAB': 'PQB', 'PED': 'PID', 'PAD': 'PQD', 'Z': 'C'}
EN2DE = {v: k for k, v in DE2EN.items()}
STOP = {'FOR', 'THE', 'OF', 'AT', 'IN', 'TO', 'A', 'AN', 'AND', 'ON', 'FROM', 'WITH', 'IS', 'BY', 'DE', 'LA', 'LE', 'DU',
        'DES', 'DEL', 'DI', 'DELLA', 'IL', 'EL', 'LOS', 'LAS', 'ET', 'E', 'Y'}
SAFETY = re.compile(r'secur|stop|safety|urgen|emergenc|e-?stop|arr[eê]t|barri|curtain|rideau|sicur|emerg|interlock|porte|door|gas|gaz|flame|flamm|llama', re.I)
GARBLED = re.compile('[�]|пїЅ|Ã.|Â')
AREAS = ('PIW', 'PQW', 'IW', 'QW', 'MW', 'MD', 'MB', 'IB', 'QB', 'ID', 'QD', 'I', 'Q', 'M', 'T', 'C')


def norm_addr(a):
    """'E       2.4' / '%I2.4' / 'PEW 256' -> 'I2.4' / 'PIW256' (English mnemonics, no spaces)."""
    a = (a or '').strip().lstrip('%').replace(' ', '')
    m = re.match(r'^([A-Z]+)(\d+(?:\.\d)?)$', a)
    if not m:
        return a
    area, num = m.groups()
    return DE2EN.get(area, area) + num


def area_of(a):
    m = re.match(r'^([A-Z]+)', a)
    return m.group(1) if m else ''


def addr_key(a):
    m = re.match(r'^([A-Z]+)(\d+)(?:\.(\d))?$', a)
    if not m:
        return (9, a, 0, 0)
    order = {'I': 0, 'IB': 0, 'IW': 0, 'ID': 0, 'PIW': 0, 'Q': 1, 'QB': 1, 'QW': 1, 'QD': 1, 'PQW': 1, 'M': 2, 'MB': 2,
             'MW': 2, 'MD': 2, 'T': 3, 'C': 4}
    return (order.get(m.group(1), 5), m.group(1)[-1:] if m.group(1) in ('IW', 'QW', 'MW', 'MD', 'MB') else '',
            int(m.group(2)), int(m.group(3) or 0))


def is_garbled(s):
    return bool(s) and bool(GARBLED.search(s))


def make_name(text, maxlen):
    words = [w for w in re.split(r'[^A-Za-z0-9]+', (text or '').upper()) if w and w not in STOP]
    out = ''
    for w in words:
        cand = (out + '_' + w) if out else w
        if len(cand) > maxlen:
            break
        out = cand
    if out and out[0].isdigit():
        return make_name('N ' + text, maxlen)
    return out


def type_of(addr, given=None):
    g = (given or '').strip().upper()
    if g:
        return TYPE_TIA.get(g, given.strip())
    ar = area_of(addr)
    if ar in ('I', 'Q', 'M'):
        return 'Bool'
    return {'IB': 'Byte', 'QB': 'Byte', 'MB': 'Byte', 'IW': 'Word', 'QW': 'Word', 'MW': 'Word', 'PIW': 'Word',
            'PQW': 'Word', 'ID': 'DWord', 'QD': 'DWord', 'MD': 'DWord', 'T': 'Timer', 'C': 'Counter'}.get(ar, 'Word')


# ------------------------------------------------------------------ readers
def read_sdf(path):
    raw = Path(path).read_bytes()
    try:
        txt = raw.decode('utf-8')
    except UnicodeDecodeError:
        txt = raw.decode('cp1252', errors='replace')
    tags, blocks = [], []
    for r in csv.reader(io.StringIO(txt)):
        if len(r) < 3:
            continue
        name, addr, typ = r[0].strip(), r[1].strip(), r[2].strip()
        cm = r[3].strip() if len(r) > 3 else ''
        if re.match(r'^(FC|FB|DB|OB|UDT|SFC|SFB|VAT)\s', addr):
            blocks.append({'name': name, 'block': re.sub(r'\s+', '', addr), 'type': re.sub(r'\s+', ' ', typ), 'comment': cm})
        else:
            tags.append({'name': name, 'addr': norm_addr(addr), 'type': typ, 'comment': cm})
    return tags, blocks


def read_tia(path):
    ws = openpyxl.load_workbook(path, read_only=True).worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    h = [str(x) for x in rows[0]]
    ix = {k: h.index(k) for k in ('Name', 'Path', 'Data Type', 'Logical Address', 'Comment') if k in h}
    tags = []
    for r in rows[1:]:
        if not r or not r[ix['Name']]:
            continue
        tags.append({'name': str(r[ix['Name']]).strip(), 'addr': norm_addr(str(r[ix['Logical Address']] or '')),
                     'type': str(r[ix['Data Type']] or ''), 'comment': str(r[ix.get('Comment', 0)] or '') if 'Comment' in ix else '',
                     'path': str(r[ix['Path']] or '') if 'Path' in ix else ''})
    return tags, []


def brickmon_knowledge(mach_dirs):
    """addr -> (name, description) from what BrickMon knows (English)."""
    k = {}

    def put(ad, name, desc):
        ad = norm_addr(ad or '')
        if re.match(r'^(I|Q|M|MW|MD|MB|IW|QW|PIW|T|C)\d', ad) and ad not in k and (name or desc):
            k[ad] = (name or '', desc or '')
    for d in mach_dirs:
        p = MACH / d / 'machine.json'
        if not p.exists():
            continue
        M = json.loads(p.read_text(encoding='utf-8'))
        for al in M.get('alarms', []):
            put(al.get('addr'), '', 'Alarm: ' + (al.get('text') or ''))
        for c in M.get('cylinders', []):
            for kk, what in (('Q_UP', 'command up/forward'), ('Q_DN', 'command down/back'), ('I_UP', 'end position up/forward'),
                             ('I_DN', 'end position down/back')):
                x = c.get(kk) or {}
                put(x.get('addr'), x.get('name'), f'{c.get("title", "")}: {what}')
        for dv in M.get('drives', []):
            for kk, what in (('run_bit', 'running'), ('fault_bit', 'fault'), ('ready_bit', 'ready'), ('fwd_q', 'run forward'),
                             ('rev_q', 'run reverse'), ('cfm_bit', 'run confirmation')):
                put(dv.get(kk), '', f'{dv.get("title") or dv.get("tag")}: {what}')
        for g in M.get('groups', []):
            put(g.get('auto_run'), '', f'{g.get("title")}: automatic running')
            put(g.get('manual_run'), '', f'{g.get("title")}: manual running')
            put(g.get('lamp'), '', f'{g.get("title")}: lamp')
        for c in (M.get('production') or {}).get('counters', []):
            put(c.get('addr'), '', f'Production: {c.get("label")}')
        for t in M.get('timers', []):
            put(t.get('timer'), '', (t.get('comment') or '').strip())
        P = M.get('pillars') or {}
        put(P.get('done'), '', 'Pillar finished / end of cycle')
        for x in M.get('io', []):
            if x.get('comment'):
                put(x['addr'], '', x['comment'].replace('…', ''))
    return k


def text_uses(txt_path, tags):
    """TIA printouts: how often a tag name or its address appears in the program text (FBD / SCL included)."""
    if not txt_path or not Path(txt_path).exists():
        return None
    t = Path(txt_path).read_text(encoding='utf-8', errors='replace')
    # FBD printouts wrap long names over two lines ("iQM_VT_FOCL_" / "IZQ"), so a tag counts as found when its
    # full name, the first 12 characters of it after a quote or a dot, or its absolute address appear
    adr = Counter(re.findall(r'%([IQM][WDB]?\d+(?:\.\d)?)', t))
    out = {}
    for x in tags:
        n = x['name']
        hit = t.count('"' + n + '"') + t.count('.' + n) + adr.get(x['addr'], 0)
        if not hit and len(n) > 12:
            hit = len(re.findall(r'[".]' + re.escape(n[:12]), t))
        out[n] = hit
    return out


# ------------------------------------------------------------------ build one program
def build(prog, out_dir):
    kind, name = prog['kind'], prog['name']
    tags, blocks = (read_sdf if kind == 'classic' else read_tia)(prog['symbols'])
    B = json.loads((MACH / prog['model'] / 'model_base.json').read_text(encoding='utf-8'))
    know = brickmon_knowledge(prog['machines'])
    reads = defaultdict(list)
    writes = defaultdict(list)
    for d, src in ((reads, B['xref_read']), (writes, B['xref_write'])):
        for ad, lst in src.items():
            d[norm_addr(ad)] += lst
    assigns = defaultdict(list)
    for a in B.get('assigns', []):
        if not a.get('dead') and a.get('target'):
            assigns[norm_addr(a['target'])].append(a)
    names_by_addr = {t['addr']: t['name'] for t in tags if not is_garbled(t['name'])}
    maxlen = 24 if kind == 'classic' else 60
    used_txt = text_uses(prog.get('text'), tags) if kind == 'tia' else None

    def readable_src(src):
        return re.sub(r'\b([IQM][WDB]?\d+(?:\.\d)?|T\d+|C\d+)\b',
                      lambda m: f'"{names_by_addr[m.group(1)]}"' if m.group(1) in names_by_addr else m.group(1), src or '')

    def usage(ad):
        r, w = reads.get(ad, []), writes.get(ad, [])
        bl = sorted({x['block'] for x in r + w}, key=lambda b: (re.sub(r'\d', '', b), int(re.sub(r'\D', '', b) or 0)))
        return len(r), len(w), ', '.join(bl[:8]) + (' …' if len(bl) > 8 else '')

    def logic_desc(ad):
        a = assigns.get(ad)
        if a:
            x = a[0]
            return f'set in {x["block"]} network {x["net"]}' + (f' ({x["title"]})' if x.get('title') else '') + \
                   (f': {readable_src(x["src"])[:160]}' if x.get('src') else '')
        r = reads.get(ad)
        if r:
            return f'read in {r[0]["block"]} network {r[0]["net"]}' + (f' ({r[0]["title"]})' if r[0].get('title') else '')
        return ''

    rows, seen = [], Counter()
    for t in tags:
        ad = t['addr']
        st, nm, orig = 'kept', t['name'], t['name']
        cm_ok = t['comment'] if not is_garbled(t['comment']) else ''
        kn = know.get(ad, ('', ''))
        desc = kn[1] or cm_ok
        if is_garbled(nm) or not nm:
            nm = make_name(cm_ok, maxlen) or make_name(kn[0] or kn[1], maxlen) or f'{ad.replace(".", "_")}'
            st = 'renamed (original name unreadable – characters lost in the export)'
        if kind == 'classic' and len(nm) > 24:
            nm, st = nm[:24], 'renamed (longer than 24 characters)'
        nr, nw, bl = usage(ad)
        tu = used_txt.get(t['name']) if used_txt is not None else None
        unused = (nr + nw == 0) if kind == 'classic' else (tu is not None and tu == 0 and nr + nw == 0)
        if unused and SAFETY.search(f'{t["name"]} {t["comment"]} {kn[1]}'):
            unused = 'check (safety)'
        rows.append({'addr': ad, 'name': nm, 'orig': orig, 'type': type_of(ad, t['type']), 'status': st,
                     'comment': cm_ok, 'desc': desc or (logic_desc(ad) if st != 'kept' else ''), 'reads': nr, 'writes': nw,
                     'blocks': bl, 'unused': unused, 'source': 'symbol table', 'path': t.get('path') or ''})
    known = {r['addr'] for r in rows}
    # deduced: used by the program, not in the symbol table
    for ad in sorted(set(reads) | set(writes), key=addr_key):
        if ad in known or not re.match(r'^(I|Q|M|MW|MD|MB|IW|QW|PIW|PQW|T|C)\d+(\.\d)?$', ad):
            continue
        if area_of(ad) in ('MW', 'MD', 'MB') and any(r['addr'].startswith(('M' + ad[2:].split('.')[0] + '.')) for r in rows) \
                and False:
            continue
        kn = know.get(ad, ('', ''))
        ld = logic_desc(ad)
        desc = kn[1] or ld
        nm = make_name(kn[0], maxlen) or make_name(kn[1], maxlen)
        if not nm:
            blk = (assigns.get(ad) or writes.get(ad) or reads.get(ad) or [{'block': ''}])[0]['block']
            nm = f'{ad.replace(".", "_")}_{blk}'[:maxlen] if blk else ad.replace('.', '_')
        nr, nw, bl = usage(ad)
        rows.append({'addr': ad, 'name': nm, 'orig': '', 'type': type_of(ad), 'status': 'NEW (deduced from the program)',
                     'comment': '', 'desc': desc, 'reads': nr, 'writes': nw, 'blocks': bl, 'unused': False,
                     'source': 'BrickMon' if kn[1] else 'program logic', 'path': 'BrickMon deduced'})
    # unique names (case-insensitive, as in STEP 7 / TIA)
    for r in sorted(rows, key=lambda r: (r['status'] != 'kept', addr_key(r['addr']))):
        base, n = r['name'], 1
        while r['name'].upper() in seen:
            n += 1
            suf = f'_{n}'
            r['name'] = base[:maxlen - len(suf)] + suf
            if r['status'] == 'kept':
                r['status'] = 'renamed (duplicate name)'
        seen[r['name'].upper()] += 1
    rows.sort(key=lambda r: addr_key(r['addr']))
    # ---------------- write xlsx
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'PLC Tags'
    ws.append(TIA_HEAD)
    path = prog.get('path', 'BrickMon clean tags')
    for r in rows:
        cm = (r['desc'] or r['comment'] or '')[:500]
        ws.append([r['name'], r['path'] or path, r['type'], '%' + r['addr'], cm, 'True', 'True', 'True', '', ''])
    rv = wb.create_sheet('Review')
    head = ['Address', 'Clean name', 'Original name', 'Data type', 'Status', 'Description (English where known)',
            'Original comment', 'Used: reads', 'Used: writes', 'Blocks', 'Not used in the program', 'Source']
    rv.append(head)
    fills = {'kept': None, 'NEW': PatternFill('solid', fgColor='E5F4E4'), 'renamed': PatternFill('solid', fgColor='F9EEDA'),
             'unused': PatternFill('solid', fgColor='F0EFEC')}
    for r in rows:
        rv.append([r['addr'], r['name'], r['orig'], r['type'], r['status'], r['desc'], r['comment'], r['reads'], r['writes'],
                   r['blocks'], ('yes' if r['unused'] is True else r['unused'] or ''), r['source']])
        f = fills['NEW'] if r['status'].startswith('NEW') else fills['renamed'] if r['status'].startswith('renamed') else \
            fills['unused'] if r['unused'] else None
        if f:
            for c in rv[rv.max_row]:
                c.fill = f
    if blocks:
        bs = wb.create_sheet('Blocks')
        bs.append(['Block', 'Symbol', 'Type', 'Comment', 'Status'])
        for b in blocks:
            bs.append([b['block'], b['name'] if not is_garbled(b['name']) else '', b['type'], b['comment'] if not is_garbled(b['comment']) else '',
                       'name unreadable' if is_garbled(b['name']) else ''])
    for sh in wb.worksheets:
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.freeze_panes = 'A2'
        sh.auto_filter.ref = sh.dimensions
        for i, col in enumerate(sh.iter_cols(min_row=1, max_row=min(sh.max_row, 300)), 1):
            w = max(len(str(c.value or '')) for c in col)
            sh.column_dimensions[get_column_letter(i)].width = min(60, max(9, w + 2))
    cnt = Counter(r['status'].split(' (')[0] for r in rows)
    rd = wb.create_sheet('Read me')
    for line in [
        f'{prog["title"]} – clean PLC tag list made by BrickMon from the program you sent',
        '',
        'Sheet "PLC Tags": TIA Portal import format. TIA Portal → PLC tags → right-click a tag table → Import (or the "Import"',
        '  button in the tag table) → choose this file. Existing tags with the same name or address are reported by TIA.',
        f'  {"STEP 7 classic: import the .sdf file in the Symbol Editor (Symbol Table → Import)." if kind == "classic" else ""}',
        'Sheet "Review": every tag with its original name, what changed and where the program uses it.',
        '  green = NEW: used by the program but missing from the symbol table (name deduced from the logic / BrickMon);',
        '  orange = renamed: the original name could not be read (characters lost when the program was exported) or was',
        '  duplicated; grey = in the symbol table but not found in the program (probably unused – check before deleting).',
        '  "check (safety)" = not found but safety / gas / door related: never delete without the responsible engineer.',
        '  TIA: original tags keep their tag table (Path); NEW tags go to a table "BrickMon deduced".',
        '',
        f'Tags: {len(rows)} – kept {cnt.get("kept", 0)}, renamed {cnt.get("renamed", 0)}, NEW {cnt.get("NEW", 0)}, '
        f'not used {sum(1 for r in rows if r["unused"])}.',
        'Names of NEW tags built from the program are a proposal: "M45_3_FC20" = M45.3 set in FC20 – rename freely.',
        'Nothing here is written to the PLC; BrickMon only reads.',
    ]:
        rd.append([line])
    rd.column_dimensions['A'].width = 130
    wb.move_sheet('Read me', offset=-len(wb.worksheets) + 1)
    out = Path(out_dir) / f'{name}_tags.xlsx'
    wb.save(out)
    files = [out]
    if kind == 'classic':
        sdf = Path(out_dir) / f'{name}_symbols.sdf'
        with open(sdf, 'w', encoding='cp1252', errors='replace', newline='') as f:
            for r in rows:
                m = re.match(r'^([A-Z]+)(\d+(?:\.\d)?)$', r['addr'])
                de = EN2DE.get(m.group(1), m.group(1)) if m else r['addr']
                ad = f'{de:<4}{m.group(2):>8}' if m else r['addr']
                typ = {'Bool': 'BOOL', 'Word': 'WORD', 'Int': 'INT', 'DWord': 'DWORD', 'DInt': 'DINT', 'Real': 'REAL',
                       'Timer': 'TIMER', 'Counter': 'COUNTER', 'S5Time': 'S5TIME', 'Byte': 'BYTE'}.get(r['type'], r['type'].upper())
                cm = (r['desc'] or r['comment'] or '')[:80]
                f.write(f'"{r["name"]:<24}","{ad:<12}","{typ:<10}","{cm:<80}"\r\n')
            for b in blocks:
                if not is_garbled(b['name']) and b['name']:
                    num = re.sub(r'\D', '', b['block'])
                    kd = re.sub(r'\d', '', b['block'])
                    f.write(f'"{b["name"][:24]:<24}","{kd + " " + num:<12}","{b["type"][:10]:<10}","{b["comment"][:80]:<80}"\r\n')
        files.append(sdf)
    return {'program': prog['title'], 'kind': 'STEP 7 classic' if kind == 'classic' else 'TIA Portal', 'tags': len(rows),
            'kept': cnt.get('kept', 0), 'renamed': cnt.get('renamed', 0), 'new': cnt.get('NEW', 0),
            'unused': sum(1 for r in rows if r['unused']), 'files': [p.name for p in files]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--uploads', default='/mnt/user-data/uploads')
    ap.add_argument('--texts', default='/home/claude/work/tags/txt')
    ap.add_argument('--out', default=str(ROOT / 'docs' / 'tags'))
    a = ap.parse_args()
    U, T = Path(a.uploads), Path(a.texts)
    progs = [
        {'name': 'SABO', 'title': 'SABO packing line (STEP 7, CPU 315-2 PN/DP)', 'kind': 'classic',
         'symbols': U / '509bf6c7-sabo2.sdf', 'model': 'SABO', 'machines': ['SABO']},
        {'name': 'B2_Dechargeur', 'title': 'B2 Déchargeur (STEP 7, CPU 315-2 PN/DP)', 'kind': 'classic',
         'symbols': U / 'b8e22a43-dechB2.sdf', 'model': 'B2/dechargeur', 'machines': ['B2/dechargeur']},
        {'name': 'B2_Mouleuse', 'title': 'B2 Mouleuse (STEP 7, CPU 314C-2 DP)', 'kind': 'classic',
         'symbols': U / 'f2c93298-moul.sdf', 'model': 'B2/mouleuse', 'machines': ['B2/mouleuse']},
        {'name': 'B3_Dechargeur', 'title': 'B3 Déchargeur (TIA Portal, CPU 1516-3 PN/DP)', 'kind': 'tia',
         'symbols': U / 'bb48f864-PLCTags.xlsx', 'model': 'B3/dechargeur', 'machines': ['B3/dechargeur'],
         'text': T / 'b3.txt', 'path': 'Table de variables standard'},
        {'name': 'Four1', 'title': 'Four1 gas kiln (TIA Portal, 10.100.42.1)', 'kind': 'tia',
         'symbols': U / '72f87aca-PLCTagsfour1.xlsx', 'model': 'FOUR1', 'machines': ['FOUR1'], 'text': T / 'four1.txt'},
        {'name': 'Four2', 'title': 'Four2 gas kiln (TIA Portal, 10.100.41.1)', 'kind': 'tia',
         'symbols': U / 'e3180874-PLCTagsfour2.xlsx', 'model': 'FOUR2', 'machines': ['FOUR2'], 'text': T / 'four2.txt'},
        {'name': 'Dryers_B1_B2_B3', 'title': 'Dryers B1, B2, B3 (TIA Portal, 10.100.43.1)', 'kind': 'tia',
         'symbols': U / 'ee245c98-PLCTagsSechoir.xlsx', 'model': 'DRY_B1', 'machines': ['DRY_B1', 'DRY_B2', 'DRY_B3'],
         'text': T / 'dryers.txt'},
    ]
    for p in progs:      # TIA: keep the path (tag table name) of the original file
        if p['kind'] == 'tia' and 'path' not in p:
            t, _ = read_tia(p['symbols'])
            p['path'] = Counter(x.get('path') for x in t).most_common(1)[0][0] or 'Default tag table'
    Path(a.out).mkdir(parents=True, exist_ok=True)
    summary = [build(p, a.out) for p in progs]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Overview'
    ws.append(['Program', 'Software', 'Tags', 'Kept', 'Renamed', 'NEW (deduced)', 'Not used', 'Files'])
    for s in summary:
        ws.append([s['program'], s['kind'], s['tags'], s['kept'], s['renamed'], s['new'], s['unused'], ', '.join(s['files'])])
    for c in ws[1]:
        c.font = Font(bold=True)
    for i, wdt in enumerate([46, 16, 8, 8, 10, 14, 10, 60], 1):
        ws.column_dimensions[get_column_letter(i)].width = wdt
    wb.save(Path(a.out) / '00_Overview.xlsx')
    for s in summary:
        print(s)


if __name__ == '__main__':
    main()
