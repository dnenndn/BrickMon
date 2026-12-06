"""List the English texts of the app that still need a French translation (app/i18n/fr.json).

Texts come from the web page (app.js / index.html literals, split at HTML tags; ${…} parts become pattern groups),
from the machine profiles (alarm texts, labels, titles, findings…) and from the Python modules that write texts
(report, alarms, insights…). Run, translate the missing ones into fr.json, run the tests.

    python i18n_extract.py --out missing.json
"""
import argparse
import glob
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'app'
WORD = re.compile(r'[A-Za-z]{2,}')
ENGLISH = re.compile(r'\b(the|and|of|no|not|is|in|to|on|at|with|for|from|by|per|a|an|all|or|all)\b|[a-z]{3,}', re.I)


def js_literals(src):
    out = []
    for m in re.finditer(r"'((?:[^'\\\n]|\\.)*)'|`((?:[^`\\]|\\.)*)`|\"((?:[^\"\\\n]|\\.)*)\"", src, re.S):
        out.append(m.group(1) if m.group(1) is not None else m.group(2) if m.group(2) is not None else m.group(3))
    return out


def segments(lit):
    """Split a literal at HTML tags and nested ${…} into text pieces; return exact strings and pattern keys."""
    # replace ${...} (balanced) by a marker
    s, out, depth, i = lit, [], 0, 0
    buf = ''
    while i < len(s):
        if s.startswith('${', i):
            j, d = i + 2, 1
            while j < len(s) and d:
                d += {'{': 1, '}': -1}.get(s[j], 0)
                j += 1
            buf += '\x00'
            i = j
            continue
        buf += s[i]
        i += 1
    for piece in re.split(r'<[^>]*>|\x00?\s*[·|→]\s*\x00?|\n', buf):
        p = piece.strip(' \t:;,.–-').strip()
        if re.search(r'^(INSERT|SELECT|UPDATE|DELETE|PRAGMA|ALTER|CREATE|ORDER BY|OR k|AND )|\?,\?', p):
            continue
        if p.count('\x00') > 3 or not WORD.search(p.replace('\x00', '')):
            continue
        if re.fullmatch(r'[\w.\-#/%\x00]+', p) and not re.search(r'[a-z]{3,}', p.replace('\x00', '')):
            continue
        if re.search(r'[{}=;]|=>|\bconst\b|\breturn\b|\.\w+\(|^[a-z]+[A-Z]\w*$|^/api|^#|\.(js|css|json|db|html)$', p):
            continue
        if not ENGLISH.search(p.replace('\x00', ' ')):
            continue
        out.append(p.replace('\x00', '{}'))
    return out


def machine_texts():
    T = set()
    keys = ('text', 'label', 'title', 'comment', 'note', 'what', 'finding', 'hint', 'desc', 'description', 'kpi_label', 'area')
    for f in glob.glob(str(APP / 'machines' / '**' / 'machine.json'), recursive=True):
        M = json.loads(Path(f).read_text(encoding='utf-8'))

        def walk(x, k=None):
            if isinstance(x, dict):
                for kk, v in x.items():
                    walk(v, kk)
            elif isinstance(x, list):
                for v in x:
                    walk(v, k)
            elif isinstance(x, str) and k in keys and WORD.search(x) and len(x) < 400:
                T.add(x.strip())
        for sec in ('alarms', 'groups', 'alarm_groups', 'production', 'findings', 'drives', 'cylinders', 'kiln', 'dryer',
                    'power_safety', 'extra_alarms', 'encoders', 'robots', 'timers'):
            walk(M.get(sec), None)
    return T


def py_texts():
    T = set()
    for f in ['core/report.py', 'core/pillars.py', 'core/kiln.py', 'core/dryer.py', 'core/health.py', 'core/engine.py',
              'core/movements.py', 'core/logic.py', 'core/share.py', 'core/force.py',
              'core/insights.py', 'core/breakdowns.py', 'core/notify.py', 'web/server.py']:
        p = APP / f
        if not p.exists():
            continue
        src = p.read_text(encoding='utf-8')
        for m in re.finditer(r"""(?<![\w])f?(['"])((?:(?!\1)[^\\\n]|\\.){3,})\1""", src):
            lit = re.sub(r'\{[^{}]*\}', '${x}', m.group(2))
            for s in segments(lit):
                T.add(s)
    return T


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='missing_fr.json')
    ap.add_argument('--all', action='store_true')
    a = ap.parse_args()
    S = set()
    for lit in js_literals((APP / 'web/static/app.js').read_text(encoding='utf-8')):
        S.update(segments(lit))
    html = (APP / 'web/static/index.html').read_text(encoding='utf-8')
    S.update(t.strip().replace('&amp;', '&') for t in re.findall(r'>([^<>]*[A-Za-z]{2}[^<>]*)<', html) if t.strip())
    S.update(re.findall(r'title="([^"]+)"', html))
    S |= {s.replace('${x}', '{}') for s in py_texts()}
    S |= machine_texts()
    fr = APP / 'i18n' / 'fr.json'
    have = json.loads(fr.read_text(encoding='utf-8')) if fr.exists() else {}
    known = set(have.get('exact', {})) | set(have.get('templates', {}))
    miss = sorted(s for s in S if a.all or s not in known)
    Path(a.out).write_text(json.dumps(miss, ensure_ascii=False, indent=0), encoding='utf-8')
    print(len(S), 'texts,', len(miss), 'missing ->', a.out)


if __name__ == '__main__':
    main()
