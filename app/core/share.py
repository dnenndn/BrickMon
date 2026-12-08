"""Production summary written for a WhatsApp group (plain text with WhatsApp *bold*), for the whole plant.

BrickMon cannot post into an existing WhatsApp group itself (Meta's API does not allow it), so the text is
  * offered on the Plant page with a "Share on WhatsApp" button (opens WhatsApp with the text, you pick the group), and
  * sent at the end of every shift to the people with "group_post" in their WhatsApp alerts, ready to forward.
"""
import time
from datetime import datetime

from . import report as R


def shifts(machines, which='previous'):
    """(start, end, label) of the current or previous plant shift (shift times of the first machine)."""
    eng = machines[0]['engine']
    cur = eng.current_shift(datetime.now())
    if which == 'current':
        return cur['start'], time.time(), f'{cur["name"]} {datetime.fromtimestamp(cur["start"]):%d/%m} (so far)'
    prev = eng.current_shift(datetime.fromtimestamp(cur['start'] - 60))
    return prev['start'], prev['end'], f'{prev["name"]} {datetime.fromtimestamp(prev["start"]):%d/%m}'


def _fmt(s):
    s = int(s or 0)
    return f'{s // 3600}h{s % 3600 // 60:02d}' if s >= 3600 else f'{s // 60} min' if s >= 60 else f'{s} s'


def production_post(machines, t0, t1, label, ids=None):
    a, b = datetime.fromtimestamp(t0), datetime.fromtimestamp(t1)
    span = f'{a:%H:%M} → {b:%H:%M}' if a.date() == b.date() else f'{a:%d/%m %H:%M} → {b:%d/%m %H:%M}'
    lines = [f'🧱 *Production – {label}*', span, '']
    for m in machines:
        if ids and m['id'] not in ids and (m.get('group') or '') not in ids:
            continue
        eng = m['engine']
        try:
            res = R.compute(eng, t0, t1)
        except Exception as e:
            lines += [f'*{m["name"]}*: no data ({e})', '']
            continue
        P = res['production']
        cdefs = res.get('counter_defs') or []
        units = {c['key']: c.get('unit', '') for c in eng.prod_counters()}

        def v(c):
            from core.report import _wtxt
            if _wtxt(res, c):
                return f'*{_wtxt(res, c)}*'
            x = P.get(c['key'], 0)
            x = int(x) if isinstance(x, (int, float)) else x
            u = units.get(c['key'], '')
            return f'*{x}*' + (f' {u}' if u in ('min', 'h', 'kWh', 't') else '')
        vals = [f'{c["label"].split(" (")[0]}: {v(c)}' for c in cdefs[:3]]
        out = [f'*{m["name"]}*']
        if vals:
            out.append('• ' + ' · '.join(vals))
        pd = res.get('pillars')
        if pd:
            c = pd.get('counts', {})
            bad = c.get('incomplete', 0) + c.get('abandoned', 0)
            s = f'• Pillars finished: {pd.get("pillars_complete", 0)}'
            if pd.get('median_fill_s'):
                s += f' · median fill {_fmt(pd["median_fill_s"])}'
            if bad:
                s += f' · ⚠️ {bad} incomplete/abandoned'
            out.append(s)
        av = [g['availability'] for g in res.get('groups', []) if g.get('states')]
        s = f'• Availability: {sum(av) / len(av):.0f} %' if av else ''
        if res.get('pareto'):
            p = res['pareto'][0]
            s += (' · ' if s else '• ') + f'top stop: {p["cause"][:60]} ({_fmt(p["dur"])})'
        if s:
            out.append(s)
        if res.get('energy_kwh') is not None:
            out.append(f'• Energy: {res["energy_kwh"]} kWh')
        lines += out + ['']
    lines.append('_BrickMon_')
    return '\n'.join(lines)
