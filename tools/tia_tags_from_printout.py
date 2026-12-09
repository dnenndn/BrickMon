#!/usr/bin/env python3
"""PLC tag table rebuilt from a TIA Portal program printout, when the tag table export is missing (COSMEC).

Every operand in the printout is drawn as "%ADDR" with its tag name in quotes under it (long names wrapped over two or
three lines). This collects all of them, joins the wrapped names (no space after '.', '_', '-', '/', '(' or before a
digit) and keeps the most frequent spelling per address. Output: PLCTags.xlsx in the TIA export layout (no comments),
for tia_pdf_model.py --tags.

    python tia_tags_from_printout.py --pdf program.pdf --out PLCTags_from_printout.xlsx
"""
import re, collections, openpyxl
import argparse, subprocess
ap = argparse.ArgumentParser()
ap.add_argument('--pdf', required=True)
ap.add_argument('--out', required=True)
a = ap.parse_args()
L = subprocess.run(['pdftotext', a.pdf, '-'], capture_output=True, text=True, check=True).stdout.split('\n')
ADDR = re.compile(r'^%((?:[IQM][BWD]?\d+(?:\.\d)?)|(?:DB\d+\.DB[XBWD]\d+(?:\.\d)?)|(?:[TC]\d+)|(?:P?[IQ]W\d+))$')
cand = collections.defaultdict(collections.Counter)
for i, l in enumerate(L):
    m = ADDR.match(l.strip())
    if not m or i + 1 >= len(L) or not L[i + 1].startswith('"'):
        continue
    parts, j = [], i + 1
    while j < len(L) and j < i + 6:
        parts.append(L[j])
        if L[j].rstrip().endswith('"') and (len(parts) > 1 or len(L[j].strip()) > 1):
            break
        j += 1
    s = parts[0]
    for p in parts[1:]:
        s += ('' if re.search(r'[._\-/(]$', s) or re.match(r'^[0-9.)_]', p) else ' ') + p
    s = s.strip().strip('"').strip()
    if s:
        cand[m.group(1)][s] += 1
def typ(a):
    if re.match(r'^[IQM]\d', a) or re.match(r'^DB\d+\.DBX', a): return 'Bool'
    if re.match(r'^[TC]\d', a): return 'Timer' if a[0] == 'T' else 'Counter'
    if 'DBD' in a or re.match(r'^[IQM]D', a): return 'DInt'
    if 'DBB' in a or re.match(r'^[IQM]B', a): return 'Byte'
    return 'Int'
wb = openpyxl.Workbook(); ws = wb.active
ws.append(['Name', 'Path', 'Data Type', 'Logical Address', 'Comment'])
names = collections.Counter()
n = 0
for ad, c in sorted(cand.items()):
    if ad.startswith('DB'):
        continue   # DB members are not PLC tags
    name = c.most_common(1)[0][0]
    ws.append([name, 'from printout', typ(ad), '%' + ad, '']); n += 1
wb.save(a.out)
print(n, 'tags;', sum(1 for a in cand if a.startswith('DB')), 'DB operands seen')
