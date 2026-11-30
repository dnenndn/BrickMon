import sys, glob, json, re, os
from collections import Counter
d = sys.argv[1]; out = sys.argv[2]
texts, count, first, last = {}, Counter(), {}, {}
for f in sorted(glob.glob(os.path.join(d, '*.alh'))):
    raw = open(f, 'rb').read()
    try:
        txt = raw.decode('utf-16')
    except Exception:
        txt = raw.decode('latin-1')
    day = '20' + os.path.basename(f)[2:4] + '-' + os.path.basename(f)[4:6] + '-' + os.path.basename(f)[6:8]
    for line in txt.splitlines():
        p = line.split('|')
        if len(p) < 7:
            continue
        tag = next((x for x in p if re.match(r'S[0-3]_ALR_BIT\[\d+\]', x)), None)
        if not tag:
            continue
        i = p.index(tag)
        msg = next((x for x in p[i + 1:] if re.match(r'S[0-3_]_?\d{3}', x.strip())), '')
        if msg:
            texts[tag] = msg.strip()
        if p[6] == '1' or (len(p) > 6 and p[6].strip() == '1'):
            count[tag] += 1
            first.setdefault(tag, day); last[tag] = day
json.dump({'texts': texts, 'count': count, 'first': first, 'last': last}, open(out, 'w'), ensure_ascii=False, indent=1)
print(len(texts), sum(count.values()), Counter(re.sub(r'\[.*', '', k) for k in count))
