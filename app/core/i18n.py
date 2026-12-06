"""Language of the app. The program is written in English; texts are translated at the output (web page, reports,
Telegram) from app/i18n/<lang>.json:

    {"exact":     {"Pillars finished": "Piliers terminés", ...},
     "templates": {"Pushed with {}/{} layers": "Poussé avec {}/{} couches", ...}}

In a template every {} matches any text (that text is translated too, when it is known); the French side uses {} in
the same order, or {1} {2} … to change the order. Texts that are not in the file stay in English.
config.toml:  [ui] language = "fr"   ("en" = no translation)
"""
import html as _html
import json
import re
from pathlib import Path

DIR = Path(__file__).resolve().parents[1] / 'i18n'
SEPS = re.compile(r'( · | \| | – | — |; |\n|: )')
STRONG = re.compile(r'( · | \| |; |\n|\u00a0+ ?)')
WEAK = re.compile(r'( – | — |: |\. )')
ALLSEPS = re.compile(r'( · | \| |; |\n|\u00a0+ ?| – | — |: |\. )')
_state = {'lang': 'en', 'exact': {}, 'tpl': [], 'cache': {}, 'words': {}, 'wrx': None}


def load(lang='fr', path=None):
    lang = (lang or 'en').lower()[:2]
    _state.update(lang=lang, exact={}, tpl=[], cache={}, words={}, wrx=None)
    if lang == 'en':
        return data()
    p = Path(path) if path else DIR / f'{lang}.json'
    try:
        d = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return data()
    _state['exact'] = dict(d.get('exact') or {})
    _state['templates'] = dict(d.get('templates') or {})
    tpl = []
    for en, fr in _state['templates'].items():
        parts = en.split('{}')
        rx = '^' + '(.+?)'.join(re.escape(x) for x in parts) + '$'
        tpl.append((len(en.replace('{}', '')), re.compile(rx, re.S), fr, en, _seps(en.replace('{}', ''))))
    tpl.sort(key=lambda t: -t[0])
    _state['tpl'] = tpl
    w = {k.lower(): v for k, v in (d.get('words') or {}).items()}
    _state['words'] = w
    if w:
        alt = '|'.join(re.escape(k) for k in sorted(w, key=len, reverse=True))
        _state['wrx'] = re.compile(r'(?<![\w\-])(' + alt + r')(?![\w\-])', re.I)
    return data()


def _case(src, fr):
    if src.isupper() and any(c.isalpha() for c in src):
        return fr.upper()
    if src[:1].isupper():
        return fr[:1].upper() + fr[1:]
    return fr


def alarm_like(s):
    """Short texts or texts in capitals (PLC alarm texts) get the word-by-word translation; long English sentences
    would only become a mix of both languages."""
    letters = [c for c in s if c.isalpha()]
    return len(s.split()) <= 8 or (letters and sum(c.isupper() for c in letters) / len(letters) > 0.6)


def words(s):
    """Technical words and phrases (PLC alarm texts): None when nothing was replaced."""
    rx = _state['wrx']
    if rx is None:
        return None
    out = rx.sub(lambda m: _case(m.group(1), _state['words'][m.group(1).lower()]), s)
    return out if out != s else None


def data():
    return {'lang': _state['lang'], 'exact': _state['exact'], 'templates': _state.get('templates', {}),
            'words': _state['words']}


def lang():
    return _state['lang']


def _fill(fr, groups):
    if re.search(r'\{\d\}', fr):
        return re.sub(r'\{(\d)\}', lambda m: groups[int(m.group(1)) - 1] if int(m.group(1)) <= len(groups) else '', fr)
    it = iter(groups)
    return re.sub(r'\{\}', lambda m: next(it, ''), fr)


def _seps(x):
    return {m.group(1) for m in ALLSEPS.finditer(x)}


def _ok(groups, n, seps):
    """A template must not swallow a whole sentence: its {} may not span a separator (': ', ' · ', '. ' …) the
    template itself does not have, and a short template ('Fan {}') only takes a short word or number."""
    for g in groups:
        if not _seps(g) <= seps:
            return False
        if n < 10 and (' ' in g.strip() or len(g) > 14):
            return False
    return True


def _one(s, depth=0):
    """Translate one text without its surrounding blanks; None when unknown."""
    ex = _state['exact']
    if s in ex:
        return ex[s]
    k = s.rstrip('.:!')
    if k != s and k in ex:
        return ex[k] + s[len(k):]
    if depth > 2:
        return None
    for n, rx, fr, _en, has_sep in _state['tpl']:
        m = rx.match(s)
        if m and _ok(m.groups(), n, has_sep):
            return _fill(fr, [tr(g, depth + 1) for g in m.groups()])
    return None


def tr(s, depth=0):
    """Translate a text; parts separated by ' · ', ' | ', '; ', new lines (then ' – ', ': ') are translated one by one
    when the whole text is not known; a leading bullet or code ('· ', 'G2 ', 'A049 ') and a trailing ':' or '.' are
    kept aside."""
    if _state['lang'] == 'en' or not isinstance(s, str) or not s.strip():
        return s
    c = _state['cache'].get(s)
    if c is not None:
        return c
    lead = s[:len(s) - len(s.lstrip())]
    trail = s[len(s.rstrip()):]
    core = s.strip()
    out = _one(core, depth)
    if out is None:
        m = AFFIX.match(core)
        if m and m.group(2) and (m.group(1) or m.group(3)):
            inner = _one(m.group(2), depth)
            if inner is not None:
                out = m.group(1) + inner + m.group(3)
    if out is None:
        out = _full(core, depth)
    res = lead + (out if out is not None else core) + trail
    if len(_state['cache']) < 50000:
        _state['cache'][s] = res
    return res


AFFIX = re.compile(r'^((?:[·•–\-]\s*|[A-Z]{1,2}\d{1,4}\s+)?)(.*?)([\s.:]*)$', re.S)


def _full(core, depth):
    out = _one(core, depth)
    if out is None and depth < 4:
        for rx in (STRONG, WEAK):
            if rx.search(core):
                parts = rx.split(core)
                out = ''.join(p if i % 2 else tr(p, depth + 1) for i, p in enumerate(parts))
                if out == core:
                    out = None
                break
    if out is None and alarm_like(core):
        out = words(core)
    return out


def tr_html(doc):
    """Translate the text between the tags and the title / placeholder attributes of an HTML document."""
    if _state['lang'] == 'en':
        return doc

    def text(m):
        t = m.group(1)
        if not t.strip():
            return m.group(0)
        return '>' + _html.escape(tr(_html.unescape(t)), quote=False) + '<'

    def attr(m):
        return f'{m.group(1)}="{_html.escape(tr(_html.unescape(m.group(2))))}"'
    doc = re.sub(r'(title|placeholder|alt)="([^"]*)"', attr, doc)
    doc = re.sub(r'(?s)<style.*?</style>', lambda m: m.group(0).replace('>', '\x01'), doc)   # keep CSS untouched
    doc = re.sub(r'>([^<>]+)<', text, doc)
    return doc.replace('\x01', '>')


def tr_lines(text):
    if _state['lang'] == 'en' or not text:
        return text
    return '\n'.join(tr(x) for x in text.split('\n'))


DAYS = {'fr': ['lun.', 'mar.', 'mer.', 'jeu.', 'ven.', 'sam.', 'dim.']}
MONTHS = {'fr': ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.']}


def date_long(dt):
    """'Sun 06 Dec 2026' in the app's language."""
    if _state['lang'] in DAYS:
        return f'{DAYS[_state["lang"]][dt.weekday()]} {dt:%d} {MONTHS[_state["lang"]][dt.month - 1]} {dt:%Y}'
    return dt.strftime('%a %d %b %Y')
