"""Shift / period reports: production, availability, stops (Pareto), alarms, maintenance, energy."""
import fnmatch
import html
import json
import statistics
import time
from collections import defaultdict
from datetime import datetime

from core import i18n as I18N


def _fmt_dur(s):
    s = int(s or 0)
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f'{h}h{m:02d}' if h else f'{m}m{s:02d}s'


def pm_items(counters, cfg_pm, kv_get):
    out = []
    for rule in cfg_pm:
        for k, v in counters.items():
            if not fnmatch.fnmatch(k, rule['counter']):
                continue
            last = kv_get(f'pm_last:{k}', 0) or 0
            used = v - last
            every = rule['every']
            pct = used / every * 100 if every else 0
            if pct >= rule.get('show_from_pct', 80):
                out.append({'counter': k, 'task': rule['task'], 'unit': rule.get('unit', ''),
                            'used': round(used / rule.get('div', 1), 1), 'every': round(every / rule.get('div', 1), 1),
                            'pct': round(pct), 'due': pct >= 100})
    out.sort(key=lambda r: -r['pct'])
    return out


def thirds(pcs, tot):
    """COSMEC: kiln cars shown as '7 1/3' from the stacks unloaded (3 stacks per car)."""
    out = {}
    for c in pcs:
        if c.get('thirds_of'):
            n = int(tot.get(c['thirds_of'], 0) or 0)
            per = int(c.get('per_wagon', 3))
            w, r_ = divmod(n, per)
            out[c['key']] = {'text': (f'{w} {r_}/{per}' if w else f'{r_}/{per}') if r_ else str(w), 'parts': n, 'per': per}
    return out


def pieces(cfg, tot):
    """COSMEC: pieces taken from the kiln cars (stacks × pieces per stack) against pieces leaving in packs (packs ×
    pieces per pack); the difference is what was lost (broken, rejected) – plus or minus what is still on the line
    between the unloading and the packing at the start and end of the period."""
    if not cfg:
        return None
    n_st = tot.get(cfg.get('stacks_key', 'car_stacks'), 0) or 0
    n_pk = tot.get(cfg.get('packs_key', 'packs'), 0) or 0
    pin = int(n_st * int(cfg.get('per_stack', 1080)))
    pout = int(n_pk * int(cfg.get('per_pack', 152)))
    lost = pin - pout
    return {'in': pin, 'out': pout, 'lost': lost, 'lost_pct': round(100 * lost / pin, 1) if pin else None,
            'stacks': n_st, 'packs': n_pk, 'per_stack': int(cfg.get('per_stack', 1080)),
            'per_pack': int(cfg.get('per_pack', 152)), 'per_car': int(cfg.get('per_stack', 1080)) * 3}


def compute(engine, start, end, breakdowns=True):
    hist = engine.hist
    M = engine.M
    db = hist.reader()
    res = {'start': start, 'end': end, 'generated': time.time()}
    dur = max(1, end - start)
    # production -----------------------------------------------------------
    prod = db.execute('SELECT ts, line, item, n, format, cycle_s FROM production WHERE ts>=? AND ts<? ORDER BY ts',
                      (start, end)).fetchall()
    tot = defaultdict(int)
    hourly = defaultdict(lambda: defaultdict(int))
    fmt = defaultdict(lambda: defaultdict(int))
    cyc = defaultdict(list)
    for r in prod:
        tot[r['item']] += r['n']
        hourly[int((r['ts'] - start) // 3600)][r['item']] += r['n']
        fmt[r['item']][r['format'] or '?'] += r['n']
        if r['cycle_s'] and r['cycle_s'] < 3600:
            cyc[r['item']].append(r['cycle_s'])
    res['production'] = dict(tot)
    Pm = M['production']
    pcs = engine.prod_counters()
    # tiles: not the helper counters (hidden) nor the checks that have their own comparison table
    res['counter_defs'] = [{'key': c['key'], 'label': c.get('label', c['key'])} for c in pcs
                           if not c.get('hidden') and not c.get('compare')]
    res['thirds'] = thirds(pcs, tot)
    res['cycle_charts'] = [c['key'] for c in pcs if c.get('cycle_chart')]
    res['pieces'] = pieces(engine.cfg.get('pieces'), tot)
    checks = {}
    for c in pcs:            # independent checks: bits counted by BrickMon against the PLC counter
        if not c.get('compare'):
            continue
        g = checks.setdefault(c.get('group') or c['key'], {'key': c.get('group') or c['key'], 'labels': [], 'brickmon': 0,
                                                           'compare': c['compare'], 'per': c.get('compare_per', 1)})
        g['labels'].append(c.get('label', c['key']))
        g['brickmon'] += int(tot.get(c['key'], 0))
    for g in checks.values():
        g['plc'] = round(tot.get(g['compare'], 0) / (g['per'] or 1), 1)
        g['diff'] = round(g['brickmon'] - g['plc'], 1)
        g['ok'] = abs(g['diff']) <= max(1, 0.02 * max(g['plc'], g['brickmon']))
    res['checks'] = list(checks.values())
    res['primary'] = Pm.get('primary') or ['pallets_l1', 'pallets_l2']
    res['kpi_label'] = Pm.get('kpi_label', 'Pallets')
    res['machine'] = M.get('machine', {})
    res['hourly'] = {h: dict(v) for h, v in sorted(hourly.items())}
    res['formats'] = {k: dict(v) for k, v in fmt.items()}
    res['cycle'] = {k: {'median': round(statistics.median(v), 1), 'p90': round(sorted(v)[int(len(v) * 0.9) - 1], 1) if len(v) > 1 else v[0],
                        'best': round(min(v), 1)} for k, v in cyc.items() if v}
    # group states -----------------------------------------------------------
    st = defaultdict(lambda: defaultdict(float))
    for r in db.execute('SELECT start, end, grp, state FROM states WHERE end>? AND start<?', (start, end)):
        st[r['grp']][r['state']] += min(end, r['end']) - max(start, r['start'])
    now = time.time()
    for g, s0 in engine.group_state.items():
        since = engine.group_state_since.get(g)
        if since and since < end:
            st[g][s0] += min(end, now) - max(start, since)
    groups = []
    for g in engine.groups():
        d = st.get(g['n'], {})
        known = sum(d.values()) or 1
        groups.append({'n': g['n'], 'area': g['area'], 'states': {k: round(v) for k, v in d.items()},
                       'availability': round(100 * d.get('RUN', 0) / known, 1)})
    res['groups'] = groups
    # stops -----------------------------------------------------------
    stops = db.execute('SELECT * FROM stops WHERE start>=? AND start<? ORDER BY start', (start, end)).fetchall()
    pareto = defaultdict(lambda: {'n': 0, 'dur': 0.0})
    per_grp = defaultdict(lambda: {'n': 0, 'dur': 0.0, 'fault_n': 0, 'fault_dur': 0.0})
    stop_list = []
    for s in stops:
        if s['kind'] == 'follows':          # stopped together with the lead group: counted once, with the lead
            continue
        e = s['end'] or min(end, now)
        d = max(0, e - s['start'])
        cause = s['cause_text'] or s['kind']
        pareto[cause]['n'] += 1
        pareto[cause]['dur'] += d
        pg = per_grp[s['grp']]
        pg['n'] += 1; pg['dur'] += d
        if s['kind'] == 'fault':
            pg['fault_n'] += 1; pg['fault_dur'] += d
        stop_list.append({'id': s['id'], 'grp': s['grp'], 'start': s['start'], 'dur': d, 'kind': s['kind'], 'cause': cause})
    res['pareto'] = sorted([{'cause': k, **v} for k, v in pareto.items()], key=lambda r: -r['dur'])[:15]
    for g in groups:
        pg = per_grp.get(g['n'], {'n': 0, 'dur': 0, 'fault_n': 0, 'fault_dur': 0})
        run = g['states'].get('RUN', 0)
        g['stops'] = pg['n']
        try:
            mr = db.execute('SELECT COUNT(*), COALESCE(SUM(dur), 0) FROM micro_stops WHERE grp=? AND ts>=? AND ts<?',
                            (g['n'], start, end)).fetchone()
        except Exception:
            mr = (0, 0)
        g['micro_stops'], g['micro_s'] = int(mr[0]), round(mr[1])
        g['stop_time'] = round(pg['dur'])
        g['mtbf_min'] = round(run / pg['fault_n'] / 60, 1) if pg['fault_n'] else None
        g['mttr_min'] = round(pg['fault_dur'] / pg['fault_n'] / 60, 1) if pg['fault_n'] else None
    res['stops'] = stop_list[-200:]
    res['power_events'] = [ev for ev in (hist.kv_get('power_events') or []) if start <= ev['start'] < end]
    if breakdowns:            # the web page does not show them: only the printed / sent reports
        res['breakdowns'] = _breakdowns(engine, db, stop_list, now)
    if getattr(engine, 'kiln', None) is not None:
        try:
            res['kiln'] = engine.kiln.summary(start, end)
        except Exception:
            res['kiln'] = None
    if getattr(engine, 'health', None) is not None:
        try:
            res['health'] = engine.health.summary(start, end)
        except Exception:
            res['health'] = None
    if getattr(engine, 'dryer', None) is not None:
        try:
            res['dryer'] = engine.dryer.summary(start, end)
        except Exception:
            res['dryer'] = None
    # alarms -----------------------------------------------------------
    al = db.execute('SELECT key, text, severity, area, start, end FROM alarms WHERE start<? AND (end IS NULL OR end>?)',
                    (end, start)).fetchall()
    agg = defaultdict(lambda: {'n': 0, 'dur': 0.0, 'text': '', 'severity': '', 'area': ''})
    for a in al:
        e = a['end'] or min(end, now)
        x = agg[a['key']]
        x['n'] += 1 if a['start'] >= start else 0
        x['dur'] += max(0, min(e, end) - max(a['start'], start))
        x['text'], x['severity'], x['area'] = a['text'], a['severity'], a['area']
    res['alarms'] = sorted([{'key': k, **v} for k, v in agg.items()], key=lambda r: (-r['n'], -r['dur']))[:40]
    res['alarm_total'] = sum(v['n'] for v in agg.values())
    res['alarm_critical'] = sum(v['n'] for v in agg.values() if v['severity'] == 'critical')
    # counters deltas (maintenance) -----------------------------------------
    c_start = hist.kv_get(f'cnt@{int(start)}') or {}
    c_now = dict(engine.counters)

    have = bool(c_start) or hist.kv_get(f'cnt@{int(start)}') is not None

    def delta(k):
        return c_now.get(k, 0) - c_start.get(k, 0) if have else None
    drives = []
    for d in M['drives']:
        if d.get('maybe_disabled'):
            continue
        k = f'drv:{d["tag"]}'
        rs = delta(k + ':run_s')
        drives.append({'tag': d['tag'], 'name': d['name'], 'run_h_shift': round(rs / 3600, 2) if rs is not None else None,
                       'starts_shift': delta(k + ':starts'), 'run_h_total': round(c_now.get(k + ':run_s', 0) / 3600, 1),
                       'max_current': c_now.get(k + ':max_i'), 'faults_shift': delta(k + ':faults')})
    res['drives'] = drives
    robots = []
    for r in M['robots']:
        if not r.get('active', True):
            continue
        k = f'rob:{r["n"]}'
        robots.append({'n': r['n'], 'name': r['name'], 'cycles': delta(k + ':cycles'), 'faults': delta(k + ':faults'),
                       'fault_min': round((delta(k + ':fault_s') or 0) / 60, 1),
                       'run_h': round((delta(k + ':run_s') or 0) / 3600, 2)})
    cyc_on = set(engine.counter_names()) if hasattr(engine, 'counter_names') else None
    for k in sorted(c_now):
        if k.startswith('cyc:') and (cyc_on is None or k[4:] in cyc_on):
            robots.append({'n': k, 'name': k[4:].replace('_', ' '), 'cycles': delta(k), 'faults': None, 'fault_min': 0, 'run_h': None})
    res['robots'] = robots
    cyl = []
    rows = db.execute('SELECT idx, dir, COUNT(*) n, AVG(travel) a, MAX(travel) mx FROM cyl WHERE ts>=? AND ts<? GROUP BY idx, dir',
                      (start, end)).fetchall()
    cmap = {c['index']: c for c in M['cylinders']}
    for r in rows:
        c = cmap.get(r['idx'], {})
        base = c_now.get(f'cyl:{r["idx"]}:{r["dir"].lower()}:baseline')
        to = c.get('timeout_s')
        cyl.append({'idx': r['idx'], 'dir': r['dir'], 'name': c.get('name', ''), 'n': r['n'], 'avg': round(r['a'], 2),
                    'max': round(r['mx'], 2), 'baseline': round(base, 2) if base else None, 'timeout': to,
                    'pct_timeout': round(100 * r['a'] / to) if to else None,
                    'drift_pct': round(100 * (r['a'] - base) / base) if base else None})
    cyl.sort(key=lambda r: -(r['pct_timeout'] or 0))
    res['cylinders'] = cyl
    e_kwh = delta('energy.kWh')
    res['energy_kwh'] = round(e_kwh, 1) if e_kwh is not None and engine.energy_valid else None
    pallets = sum(tot.get(k, 0) for k in res['primary'])
    res['kwh_per_pallet'] = round(res['energy_kwh'] / pallets, 2) if res['energy_kwh'] and pallets else None
    # inputs never actuated during RUN (possible stuck/failed sensors)
    silent = []
    if have:
        for k, v in c_start.items():
            if not isinstance(v, (int, float)):
                continue
            if k.startswith('in:') and k.endswith(':ops') and v > 50 and c_now.get(k, 0) == v:
                ad = k.split(':')[1]
                silent.append({'addr': ad, 'name': engine.model.sym(ad), 'comment': engine.model.comment(ad),
                               'lifetime_ops': int(v)})
    res['silent_inputs'] = silent[:40] if any(g['states'].get('RUN', 0) > 1800 for g in groups) else []
    res['pm'] = pm_items(c_now, engine.cfg.get('maintenance', {}).get('pm', []), hist.kv_get)[:30]
    res['notes'] = [dict(r) for r in db.execute('SELECT * FROM notes WHERE ts>=? AND ts<? ORDER BY ts', (start, end))]
    res['active_now'] = engine.active_list()[:30]
    try:
        res['pillars'] = engine.pillars.query(start, end) if getattr(engine, 'pillars', None) else None
        res['wagons_split'] = engine.pillars.wagons(start, end, res['pillars']) if res['pillars'] else None
    except Exception:
        res['pillars'] = None
        res['wagons_split'] = None
    db.close()
    return res


# ---------------------------------------------------------------------------- rendering
def _bar_svg(hourly, keys, w=640, h=160):
    hours = sorted(hourly)
    if not hours:
        return '<p class="muted">No production recorded.</p>'
    n = max(hours) + 1
    mx = max([sum(hourly[x].get(k, 0) for k in keys) for x in hours] + [1])
    bw = w / n
    pal = ['#2f6fdb', '#19a974', '#e08a00', '#8e44ad']
    colors = {k: pal[i % len(pal)] for i, k in enumerate(keys)}
    out = [f'<svg width="{w}" height="{h + 20}" viewBox="0 0 {w} {h + 20}" xmlns="http://www.w3.org/2000/svg" font-family="Arial" font-size="10">']
    for i in range(n):
        y = h
        for k in keys:
            v = hourly.get(i, {}).get(k, 0)
            bh = v / mx * (h - 10)
            if v:
                out.append(f'<rect x="{i * bw + 2:.1f}" y="{y - bh:.1f}" width="{bw - 4:.1f}" height="{bh:.1f}" fill="{colors.get(k, "#888")}"/>')
            y -= bh
        tot = sum(hourly.get(i, {}).get(k, 0) for k in keys)
        if tot:
            out.append(f'<text x="{i * bw + bw / 2:.1f}" y="{y - 2:.1f}" text-anchor="middle">{tot}</text>')
        out.append(f'<text x="{i * bw + bw / 2:.1f}" y="{h + 14}" text-anchor="middle" fill="#666">+{i}h</text>')
    out.append('</svg>')
    return ''.join(out)


PCAT = {'full': ('#17a35b', 'Filled completely within the same shift'),
        'carried_in': ('#3b8ee0', 'Half-filled at the shift start, finished in this shift'),
        'carried_out': ('#e39b16', 'Half-filled at the end of the shift (continued next shift)'),
        'open': ('#8a94a6', 'Being filled now'),
        'near': ('#7a5af5', 'Pushed 1–2 layers short (8/10, 9/10) – counted as finished'),
        'incomplete': ('#c2399b', 'Pushed with missing layers'),
        'abandoned': ('#d93636', 'Left unfinished – a new one was started')}
PBEFORE = '#a9cdf3'


def pillar_svg(d, w=940, h=260):
    it = d['items']
    if not it:
        return '<p class="muted">No pillars in this shift.</p>'
    L, R, T, B, n = 44, 8, 16, 36, len(it)
    raw = max([1] + [p['fill_s'] / 60 for p in it]) * 1.1
    stp = next((v for v in (0.5, 1, 2, 5, 10, 15, 30, 60, 120) if raw / v <= 6), 240)
    mx = -(-raw // stp) * stp
    step = (w - L - R) / n
    bw = max(2, min(30, step * 0.72))

    def y(v):
        return T + (h - T - B) * (1 - v / mx)
    g = []
    for k_ in range(int(round(mx / stp)) + 1):
        v = round(k_ * stp, 1)
        g.append(f'<line x1="{L}" x2="{w - R}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#e2e6ee"/>'
                 f'<text x="{L - 5}" y="{y(v) + 4:.1f}" text-anchor="end" font-size="10" fill="#6b7385">{v:g}</text>')
    every = max(1, -(-n // 14))
    for i, p in enumerate(it):
        x = L + step * i + (step - bw) / 2
        col = PCAT[p['category']][0]
        tot = p['fill_s'] / 60
        inw = min(tot, p['fill_in_window_s'] / 60)
        if tot - inw > 0.05:
            g.append(f'<rect x="{x:.1f}" y="{y(tot):.1f}" width="{bw:.1f}" height="{y(inw) - y(tot):.1f}" fill="{PBEFORE}"/>')
        g.append(f'<rect x="{x:.1f}" y="{y(inw):.1f}" width="{bw:.1f}" height="{max(1, y(0) - y(inw)):.1f}" fill="{col}"/>')
        short = p['target'] and p['layers'] < p['target']
        if short or bw >= 16:
            g.append(f'<text x="{x + bw / 2:.1f}" y="{y(tot) - 3:.1f}" text-anchor="middle" font-size="9" '
                     f'fill="{"#d93636" if short else "#6b7385"}">{p["layers"]}/{p["target"] or "?"}</text>')
        if p.get('cross_at'):
            cy = y(min(tot, (p['cross_at'] - p['start']) / 60))
            g.append(f'<line x1="{x - 3:.1f}" x2="{x + bw + 3:.1f}" y1="{cy:.1f}" y2="{cy:.1f}" stroke="#14213d" stroke-width="1.5" stroke-dasharray="3 2"/>')
        if i % every == 0:
            g.append(f'<text x="{x + bw / 2:.1f}" y="{h - B + 13}" text-anchor="middle" font-size="9" fill="#6b7385">'
                     f'{datetime.fromtimestamp(p["end"] or p["start"]):%H:%M}</text>')
    g.append(f'<line x1="{L}" x2="{w - R}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="#6b7385"/>'
             f'<text x="12" y="{T + (h - T - B) / 2}" transform="rotate(-90 12 {T + (h - T - B) / 2})" text-anchor="middle" '
             f'font-size="10" fill="#6b7385">minutes to fill</text>')
    return f'<svg viewBox="0 0 {w} {h}" width="100%" xmlns="http://www.w3.org/2000/svg">{"".join(g)}</svg>'


def _slots_txt(sl):
    """[{'wagon':0,'slot':2},{'wagon':0,'slot':3}] or [2, 3] -> '2 + 3'"""
    if not sl:
        return '–'
    return ' + '.join(str(s['slot'] if isinstance(s, dict) else s) for s in sl)


def shift_start_position(pd, start):
    """Text: on which position of the wagon the shift started (recorded at the shift change, else from the first
    pillar of the shift)."""
    rec = (pd.get('shifts') or {}).get(int(start)) or {}
    w = rec.get('begin_wagon')
    pw = (w or {}).get('per_wagon') or 3
    if w and w.get('slots'):
        sl = w['slots']
        how = ''
    else:
        first = next((p for p in sorted(pd.get('items') or [], key=lambda p: p['start'])
                      if p.get('wagon_slots') and (p.get('end') or 0) >= start), None)
        if not first:
            return ''
        sl = first['wagon_slots']
        how = ' (from the first pillar of the shift)'
    word = 'Positions' if len(sl) > 1 else 'Position'
    return f'Shift started on the wagon at: {word} {_slots_txt(sl)} of {pw}{how}'


def pillar_table(pd):
    """Every pillar finished in the window, with its finish time and its position on the wagon."""
    items = [p for p in pd.get('items') or [] if p.get('end') and p.get('category') != 'carried_out']
    if not items:
        return ''
    rows = []
    for i, p in enumerate(sorted(items, key=lambda p: p['end']), 1):
        cls = (' class="num warn"' if p.get('category') == 'near' else ' class="num bad"'
               if p['status'] in ('incomplete', 'abandoned') else ' class="num"')
        rows.append(f'<tr><td class="num">{i}</td><td>{datetime.fromtimestamp(p["start"]):%H:%M:%S}</td>'
                    f'<td><b>{datetime.fromtimestamp(p["end"]):%H:%M:%S}</b></td><td>{_slots_txt(p.get("wagon_slots"))}</td>'
                    f'<td{cls}>{p["layers"]}/{p["target"] or "?"}</td><td class="num">{_fmt_dur(p.get("fill_s"))}</td>'
                    f'<td>{html.escape(PCAT.get(p.get("category"), ("", p["status"]))[1])}</td></tr>')
    return ('<h3>Pillars finished in this shift</h3><table><tr><th class="num">#</th><th>Started</th><th>Finished</th>'
            '<th>Position on the wagon</th><th class="num">Layers</th><th class="num">Fill time</th><th>Status</th></tr>'
            + ''.join(rows) + '</table>')


def _breakdowns(engine, db, stop_list, now):
    """Stored explanation per stop (built now for stops recorded before the feature existed), grouped by cause."""
    from core import breakdowns as BD
    thr = float((engine.cfg.get('breakdowns') or {}).get('live_after_min', 10)) * 60
    items = []
    for s in stop_list:
        r = db.execute('SELECT data FROM breakdowns WHERE stop_id=?', (s['id'],)).fetchone()
        data = json.loads(r[0]) if r and r[0] else None
        if data is None or s['dur'] and not data.get('text', '').count('lasted'):
            try:
                data = engine.explain_stop(s['id'], now) or data
            except Exception:
                data = data or None
        if not data:
            continue
        items.append(dict(data, dur=s['dur'], id=s['id']))
    groups = BD.group_for_report(items)
    return {'groups': groups, 'long': [i for i in items if i['dur'] >= thr], 'ai': None, 'threshold_min': thr / 60}


def render_html(res, title, site=''):
    import re as _re

    def e(x):
        return html.escape(_re.sub('\ufffd+', '…', str(x if x is not None else '')))
    st = datetime.fromtimestamp(res['start'])
    en = datetime.fromtimestamp(res['end'])
    P = res['production']
    css = """body{font-family:Segoe UI,Arial,sans-serif;color:#1d2433;max-width:980px;margin:20px auto;padding:0 16px}
h1{font-size:22px;margin-bottom:2px}h2{font-size:16px;margin:26px 0 8px;border-bottom:2px solid #e3e7ef;padding-bottom:4px}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{padding:5px 8px;border-bottom:1px solid #eceff4;text-align:left}
th{background:#f5f7fb;font-weight:600}.kpis{display:flex;gap:10px;flex-wrap:wrap}.kpi{background:#f5f7fb;border-radius:8px;padding:10px 14px;min-width:120px}
.kpi b{display:block;font-size:22px}.muted{color:#6b7385}.bad{color:#c62828;font-weight:600}.warn{color:#b26a00;font-weight:600}.ok{color:#1b7f4b}
.num{text-align:right}"""
    out = [f'<!doctype html><html lang="{I18N.lang()}"><head><meta charset="utf-8"><title>{e(title)}</title><style>{css}</style></head><body>']
    out.append(f'<h1>{e(title)}</h1><div class="muted">{e(site)} · {I18N.date_long(st)} {st:%H:%M} → {en:%H:%M} · generated {datetime.fromtimestamp(res["generated"]):%H:%M}</div>')
    prim = res.get('primary') or ['pallets_l1', 'pallets_l2']
    cdefs = res.get('counter_defs') or [{'key': k, 'label': k} for k in ('pallets_l1', 'pallets_l2', 'wagons')]
    pal = sum(P.get(k, 0) for k in prim)
    av = [g['availability'] for g in res['groups'] if g['states']]
    kl = res.get('kpi_label', 'Pallets')
    kp = [(f'{kl} total', pal)] if len(prim) > 1 else []
    ws = res.get('wagons_split')
    th = res.get('thirds') or {}
    kp += [('Kiln wagons (finished pillars ÷ 3)', ws['text'], f'{ws["detail"]} · {ws["pillars"]} pillars') if ws and c['key'] == 'wagons'
           else (c['label'], th[c['key']]['text'], f'{th[c["key"]]["parts"]} stacks') if c['key'] in th
           else (c['label'], P.get(c['key'], 0)) for c in cdefs]
    pz = res.get('pieces')
    if pz:
        kp += [('Pieces lost', f'{pz["lost"]} ({pz["lost_pct"] if pz["lost_pct"] is not None else "–"} %)',
                f'{pz["in"]} in − {pz["out"]} packed')]
    kp += [('Avg availability', f'{sum(av) / len(av):.0f} %' if av else '–'),
           ('Alarms (critical)', f'{res["alarm_total"]} ({res["alarm_critical"]})')]
    if res.get('energy_kwh') is not None:
        kp += [('Energy', f'{res["energy_kwh"]} kWh'), (f'kWh / {kl.lower().rstrip("s")}', res.get('kwh_per_pallet') or '–')]
    out.append('<div class="kpis" style="margin-top:14px">')
    for lab, val, *sub in kp:
        out.append(f'<div class="kpi"><span class="muted">{e(lab)}</span><b>{e(val)}</b>'
                   + (f'<span class="muted">{e(sub[0])}</span>' if sub else '') + '</div>')
    out.append('</div>')
    out.append('<h2>Production per hour</h2>' + _bar_svg(res['hourly'], prim))
    colors = ['#2f6fdb', '#19a974', '#e08a00', '#8e44ad']
    lab = {c['key']: c['label'] for c in cdefs}
    out.append('<p class="muted">' + ' &nbsp; '.join(f'<span style="color:{colors[i % 4]}">■</span> {e(lab.get(k, k))}'
                                                   for i, k in enumerate(prim)) + '</p>')
    if res['cycle']:
        out.append('<table><tr><th>Item</th><th class="num">Median cycle (s)</th><th class="num">P90 (s)</th><th class="num">Best (s)</th></tr>')
        for k, v in res['cycle'].items():
            out.append(f'<tr><td>{e(k)}</td><td class="num">{v["median"]}</td><td class="num">{v["p90"]}</td><td class="num">{v["best"]}</td></tr>')
        out.append('</table>')
    if res['formats']:
        out.append('<h2>Production per format (recipe)</h2><table><tr><th>Item</th><th>Format</th><th class="num">Count</th></tr>')
        for k, d in res['formats'].items():
            for f, n in d.items():
                out.append(f'<tr><td>{e(k)}</td><td>{e(f)}</td><td class="num">{n}</td></tr>')
        out.append('</table>')
    pd = res.get('pillars')
    if pd:
        c = pd.get('counts', {})
        out.append(f'<h2>Pillars ({e(pd["unit"])}{" = " + str(pd["per_unit"]) + " pillars" if pd["per_unit"] > 1 else ""})</h2>')
        out.append('<div class="kpis">' + ''.join(f'<div class="kpi"><span class="muted">{e(a)}</span><b>{e(b)}</b></div>' for a, b in (
            ('Pillars finished', pd['pillars_complete']), (f'{pd["unit"].capitalize()}s filled in the shift', c.get('full', 0)),
            ('Half-filled at start / end', f'{c.get("carried_in", 0)} / {c.get("carried_out", 0) + c.get("open", 0)}'),
            ('Pushed 1–2 layers short (counted)', c.get('near', 0)),
            ('Incomplete / abandoned', f'{c.get("incomplete", 0)} / {c.get("abandoned", 0)}'),
            ('Median fill time', _fmt_dur(pd['median_fill_s']) if pd.get('median_fill_s') else '–'))) + '</div>')
        pos = shift_start_position(pd, res['start'])
        if pos:
            out.append(f'<p><b>{e(pos)}</b></p>')
        out.append(pillar_svg(pd))
        out.append('<p class="muted">' + ' &nbsp; '.join(f'<span style="color:{v[0]}">■</span> {e(v[1])}' for v in PCAT.values())
                   + f' &nbsp; <span style="color:{PBEFORE}">■</span> time spent before this shift &nbsp; ┄ shift change</p>')
        for ts, v in sorted(pd.get('shifts', {}).items()):
            def stx(x, w_):
                return (f'{w_} a {pd["unit"]} at {x["layers"]}/{x["target"] or "?"} layers (started '
                        f'{datetime.fromtimestamp(x["since"]):%d/%m %H:%M})') if x else f'{w_} no {pd["unit"]} in progress'
            out.append(f'<p>Shift began {e(stx(v.get("begin"), "with")) if "begin" in v else "– not recorded"}; '
                       f'ended {e(stx(v.get("end"), "with")) if "end" in v else "– not yet"}.</p>')
        out.append(pillar_table(pd))
        bad = [p for p in pd['items'] if p['category'] in ('incomplete', 'abandoned')]
        if bad:
            out.append('<table><tr><th>Start</th><th>End</th><th class="num">Layers</th><th>Problem</th></tr>' + ''.join(
                f'<tr><td>{datetime.fromtimestamp(p["start"]):%H:%M}</td><td>{datetime.fromtimestamp(p["end"]):%H:%M}</td>'
                f'<td class="num bad">{p["layers"]}/{p["target"] or "?"}</td><td>{e(PCAT[p["category"]][1])}</td></tr>' for p in bad)
                + '</table>')
    out.append('<h2>Availability per group</h2><table><tr><th>Group</th><th class="num">Run</th><th class="num">Fault</th>'
               '<th class="num">Manual</th><th class="num">Stopped</th><th class="num">Avail.</th><th class="num">Stops</th>'
               '<th class="num">MTBF (min)</th><th class="num">MTTR (min)</th>'
               + ('<th class="num">Micro-stops</th>' if any(g.get('micro_stops') for g in res['groups']) else '') + '</tr>')
    micro = any(g.get('micro_stops') for g in res['groups'])
    for g in res['groups']:
        s = g['states']
        cls = 'ok' if g['availability'] >= 85 else 'warn' if g['availability'] >= 60 else 'bad'
        out.append(f'<tr><td>{g["n"]} · {e(g["area"])}</td><td class="num">{_fmt_dur(s.get("RUN"))}</td>'
                   f'<td class="num">{_fmt_dur(s.get("FAULT"))}</td><td class="num">{_fmt_dur(s.get("MANUAL"))}</td>'
                   f'<td class="num">{_fmt_dur(s.get("STOPPED", 0) + s.get("STARTING", 0))}</td>'
                   f'<td class="num {cls}">{g["availability"]} %</td><td class="num">{g.get("stops", 0)}</td>'
                   f'<td class="num">{g.get("mtbf_min") or "–"}</td><td class="num">{g.get("mttr_min") or "–"}</td>'
                   + (f'<td class="num">{g.get("micro_stops", 0)} ({_fmt_dur(g.get("micro_s", 0))})</td>' if micro else '')
                   + '</tr>')
    out.append('</table>')
    if res.get('power_events'):
        out.append('<h2>Plant power events</h2><p class="muted">Several machines lost their CPU, a phase or a supply at '
                   'the same time: their stops are counted as power cut, not as breakdowns.</p><table><tr><th>Time</th>'
                   '<th>Machines</th></tr>' + ''.join(
                       f'<tr><td>{datetime.fromtimestamp(ev["start"]):%d/%m %H:%M:%S}</td><td>'
                       + '; '.join(f'{e(m)}: {e(", ".join(t))}' for m, t in sorted(ev['machines'].items())) + '</td></tr>'
                       for ev in res['power_events']) + '</table>')
    out.append('<h2>Downtime Pareto (by cause)</h2>')
    if res['pareto']:
        out.append('<table><tr><th>Cause</th><th class="num">Stops</th><th class="num">Duration</th></tr>')
        for p in res['pareto']:
            out.append(f'<tr><td>{e(p["cause"])}</td><td class="num">{p["n"]}</td><td class="num">{_fmt_dur(p["dur"])}</td></tr>')
        out.append('</table>')
    else:
        out.append('<p class="muted">No stops recorded.</p>')
    hl = res.get('health')
    ef = (hl or {}).get('efficiency') or {}
    if hl and (any(a['travel_pct'] or a['moves'] for a in hl['actuators']) or hl['jumpy_probes'] or ef.get('value')
               or any(b['lockouts'] or b['ignitions'] for b in hl.get('burners', []))):
        out.append('<h2>Equipment health</h2>')
        if ef.get('value'):
            col = '#c0392b' if ef['high'] else 'inherit'
            out.append(f'<p><b>Gas efficiency</b>: {ef["value"]} {e(ef["unit"])}'
                       + (f' – usual {ef["normal"]} (last 30 days): <b style="color:{col}">{ef["pct"]:+d} %</b>' if ef.get('normal') else
                          ' (usual value: needs 5 comparable periods of history)')
                       + ('. Much higher than usual: check burners (combustion air, flame), dampers, door / car seals and '
                          'the gas meter.' if ef['high'] else '') + '</p>')
        bs = [b for b in hl.get('burners', []) if b['lockouts'] or b['ignitions']]
        if bs:
            out.append('<p><b>Burners</b> – ignitions and lock-outs</p><table><tr><th>Burner</th><th class="num">Ignitions</th>'
                       '<th class="num">Lock-outs</th></tr>' + ''.join(
                           f'<tr><td>{e(b["label"])}</td><td class="num">{b["ignitions"]}</td><td class="num">'
                           f'{b["lockouts"]}</td></tr>' for b in bs) + '</table>')
        acts = [a for a in hl['actuators'] if a['travel_pct'] or a['moves']]
        if acts:
            out.append('<p><b>Gas servos and dampers</b> – distance travelled (sum of position changes, %) and motor moves; '
                       'a value much higher than usual means hunting regulation and faster wear.</p><table><tr><th>Actuator</th>'
                       '<th class="num">Travel %</th><th class="num">Moves</th><th class="num">Motor min</th></tr>')
            for a in acts:
                out.append(f'<tr><td>{e(a["label"])}</td><td class="num">{a["travel_pct"]}</td><td class="num">{a["moves"]}</td>'
                           f'<td class="num">{a["motor_min"]}</td></tr>')
            out.append('</table>')
        if hl['jumpy_probes']:
            out.append('<p><b>Probes with jumps</b> (sudden changes – loose wire, thermocouple or transmitter)</p><table>'
                       '<tr><th>Probe</th><th class="num">Jumps</th></tr>' +
                       ''.join(f'<tr><td>{e(p["label"])}</td><td class="num">{p["jumps"]}</td></tr>' for p in hl['jumpy_probes'][:15])
                       + '</table>')
    dr = res.get('dryer')
    if dr:
        out.append('<h2>Dryer</h2><table>'
                   f'<tr><td>Running (all fans on, burners allowed)</td><td class="num">{_fmt_dur(dr["run_min"] * 60) if dr["run_min"] else "0"}</td></tr>'
                   f'<tr><td>Gas</td><td class="num">{dr["gas_m3"]} m³</td></tr>'
                   f'<tr><td>Gas per running hour</td><td class="num">{dr["gas_m3_per_h"] if dr["gas_m3_per_h"] is not None else "–"} m³/h</td></tr></table>')
        out.append('<p><b>Burner firing</b> (air veins)</p><table><tr><th>Air vein</th><th class="num">Firing</th></tr>'
                   + ''.join(f'<tr><td>{e(v["label"])}</td><td class="num">{_fmt_dur(v["fire_min"] * 60) if v["fire_min"] else "0"}</td></tr>'
                             for v in dr['veins']) + '</table>')
        if dr['probes']:
            out.append('<p><b>Probes outside their limits or with reading errors</b></p><table><tr><th>Probe</th>'
                       '<th class="num">Minutes outside limits</th><th class="num">Reading errors</th></tr>')
            for p in dr['probes'][:15]:
                out.append(f'<tr><td>{e(p["label"])}</td><td class="num">{p["out_min"]}</td><td class="num">{p["errors"]}</td></tr>')
            out.append('</table>')
    kl = res.get('kiln')
    if kl:
        out.append('<h2>Kiln</h2><table>')
        out.append(f'<tr><td>Kiln cars in (door PH1 after 3 pushes)</td><td class="num">{kl["wagons"]}</td></tr>'
                   f'<tr><td>Kiln cars out (door PH4 after 2 pushes)</td><td class="num">{kl.get("wagons_out", 0)}</td></tr>'
                   f'<tr><td>Pushes</td><td class="num">{kl["pushes"]}</td></tr>'
                   f'<tr><td>Average interval between pushes / PLC target</td><td class="num">'
                   f'{_fmt_dur(kl["push_avg_s"]) if kl["push_avg_s"] else "–"} / {_fmt_dur(kl["push_target_s"]) if kl["push_target_s"] else "–"}</td></tr>'
                   f'<tr><td>Late pushes (more than 20 % + 1 min over the target)</td><td class="num">{kl["late_pushes"]}</td></tr>'
                   f'<tr><td>Longest interval</td><td class="num">{_fmt_dur(kl["push_max_s"]) if kl["push_max_s"] else "–"}</td></tr>'
                   f'<tr><td>Gas</td><td class="num">{kl["gas_m3"]} m³</td></tr>'
                   f'<tr><td>Gas per kiln car</td><td class="num">{kl["gas_m3_per_wagon"] if kl["gas_m3_per_wagon"] is not None else "–"} m³</td></tr></table>')
        bs = [b for b in kl['burners'] if b['stage_pct'] or b['gas_on_h']]
        if bs:
            out.append('<p><b>Burners</b> (share of time per stage: 0 below ignition, 1 continuous, 2–4 pulsing, 5 stopped hot)</p>'
                       '<table><tr><th>Burner</th><th class="num">Gas on h</th><th class="num">Pulses</th>'
                       + ''.join(f'<th class="num">S{i}</th>' for i in range(6)) + '</tr>')
            for b in bs:
                out.append(f'<tr><td>{e(b["label"])}</td><td class="num">{b["gas_on_h"]}</td><td class="num">{b["pulses"]}</td>'
                           + ''.join(f'<td class="num">{b["stage_pct"].get(i, 0) if b["stage_pct"] else ""}%</td>' for i in range(6)) + '</tr>')
            out.append('</table>')
        if kl['probes']:
            out.append('<p><b>Probes outside their limits or with reading errors</b></p><table><tr><th>Probe</th>'
                       '<th class="num">Minutes outside limits</th><th class="num">Reading errors</th></tr>')
            for p in kl['probes'][:15]:
                out.append(f'<tr><td>{e(p["label"])}</td><td class="num">{p["out_min"]}</td><td class="num">{p["errors"]}</td></tr>')
            out.append('</table>')
        dr_ = [d for d in kl.get('doors', []) if any(d[m] for m in ('open_auto', 'open_manual', 'close_auto', 'close_manual'))]
        if dr_:
            out.append('<p><b>Kiln doors</b> – openings and closings in this period (auto = during an automatic push sequence; '
                       'state from the door-closed limit switches)</p><table>'
                       '<tr><th>Door</th><th class="num">Opened auto</th><th class="num">Opened manual</th>'
                       '<th class="num">Closed auto</th><th class="num">Closed manual</th></tr>' + ''.join(
                           f'<tr><td>{e(d["label"])}</td><td class="num">{d["open_auto"]}</td><td class="num">{d["open_manual"]}</td>'
                           f'<td class="num">{d["close_auto"]}</td><td class="num">{d["close_manual"]}</td></tr>' for d in dr_)
                       + '</table>')
    bd = res.get('breakdowns') or {}
    if bd.get('groups'):
        out.append('<h2>Breakdowns explained</h2>')
        if bd.get('ai') and bd['ai'] != 'ok':
            out.append(f'<p class="muted">{e(bd["ai"])}</p>')
        out.append('<table><tr><th>Cause</th><th class="num">Stops</th><th class="num">Minutes</th><th>Explanation (longest stop)</th></tr>')
        for g in bd['groups'][:15]:
            ai = (f'<br><span class="badge">AI</span> {e(g["ai"])}' if g.get('ai') else '')
            out.append(f'<tr><td>{e(g["cause"])}</td><td class="num">{g["n"]}</td><td class="num">{g["min"]:g}</td>'
                       f'<td class="small">{e(g["longest"].get("text", ""))}{ai}</td></tr>')
        out.append('</table>')
        if bd.get('long'):
            out.append(f'<p><b>Stops of {bd.get("threshold_min", 10):g} min or more</b></p><ul>')
            for i in bd['long']:
                out.append(f'<li class="small">{e(i.get("text", ""))}</li>')
            out.append('</ul>')
    out.append('<h2>Most frequent alarms</h2>')
    if res['alarms']:
        out.append('<table><tr><th>Alarm</th><th>Area</th><th class="num">Count</th><th class="num">Active time</th></tr>')
        for a in res['alarms'][:20]:
            cls = 'bad' if a['severity'] == 'critical' else 'warn' if a['severity'] == 'warning' else ''
            out.append(f'<tr><td class="{cls}">{e(a["text"])}</td><td>{e(a["area"])}</td><td class="num">{a["n"]}</td>'
                       f'<td class="num">{_fmt_dur(a["dur"])}</td></tr>')
        out.append('</table>')
    else:
        out.append('<p class="muted">No alarms.</p>')
    out.append('<h2>Maintenance</h2>')
    slow = [c for c in res['cylinders'] if (c['pct_timeout'] or 0) >= 60 or (c['drift_pct'] or 0) >= 30]
    if slow:
        out.append('<p><b>Cylinders getting slow</b> (air leak, dirty valve, worn seals or reed switch out of place):</p>'
                   '<table><tr><th>Cylinder</th><th>Dir</th><th class="num">Moves</th><th class="num">Avg (s)</th>'
                   '<th class="num">Baseline (s)</th><th class="num">% of timeout</th></tr>')
        for c in slow[:15]:
            cls = 'bad' if (c['pct_timeout'] or 0) >= 85 else 'warn'
            out.append(f'<tr><td>{c["idx"]} · {e(c["name"])}</td><td>{c["dir"]}</td><td class="num">{c["n"]}</td>'
                       f'<td class="num">{c["avg"]}</td><td class="num">{c["baseline"] or "–"}</td>'
                       f'<td class="num {cls}">{c["pct_timeout"] or "–"} %</td></tr>')
        out.append('</table>')
    else:
        out.append('<p class="ok">All supervised cylinders within normal travel time.</p>')
    rb = [r for r in res['robots'] if r['cycles'] is not None]
    if rb:
        out.append('<table><tr><th>Robot</th><th class="num">Cycles</th><th class="num">Faults</th><th class="num">Fault time (min)</th></tr>')
        for r in res['robots']:
            out.append(f'<tr><td>{e(r["name"])}</td><td class="num">{r["cycles"] if r["cycles"] is not None else "–"}</td>'
                       f'<td class="num">{r["faults"] if r["faults"] is not None else "–"}</td><td class="num">{r["fault_min"]}</td></tr>')
        out.append('</table>')
    dfault = [d for d in res['drives'] if d.get('faults_shift')]
    if dfault:
        out.append('<p><b>Drives with faults this shift:</b> ' + ', '.join(f'{e(d["tag"])} ({int(d["faults_shift"])})' for d in dfault) + '</p>')
    if res.get('silent_inputs'):
        out.append('<p><b>Sensors that did not switch at all this shift</b> although they normally do (check sensor / wiring):</p><table>'
                   '<tr><th>Input</th><th>Description</th></tr>')
        for s in res['silent_inputs'][:20]:
            out.append(f'<tr><td>{e(s["addr"])}</td><td>{e(s["comment"] or s["name"])}</td></tr>')
        out.append('</table>')
    if res['pm']:
        out.append('<p><b>Preventive maintenance due / coming due</b></p><table><tr><th>Task</th><th>Item</th><th class="num">Used</th><th class="num">Interval</th><th class="num">%</th></tr>')
        for p in res['pm']:
            cls = 'bad' if p['due'] else 'warn'
            out.append(f'<tr><td>{e(p["task"])}</td><td>{e(p["counter"])}</td><td class="num">{p["used"]} {e(p["unit"])}</td>'
                       f'<td class="num">{p["every"]} {e(p["unit"])}</td><td class="num {cls}">{p["pct"]} %</td></tr>')
        out.append('</table>')
    if res['notes']:
        out.append('<h2>Operator notes</h2><ul>' + ''.join(
            f'<li>{datetime.fromtimestamp(n["ts"]):%H:%M} {e(n["user"])}: {e(n["text"])}</li>' for n in res['notes']) + '</ul>')
    if res['active_now']:
        out.append('<h2>Still active at report time</h2><ul>' + ''.join(f'<li>{e(a["text"])}</li>' for a in res['active_now']) + '</ul>')
    out.append('</body></html>')
    return I18N.tr_html(''.join(out))


def _wtxt(res, c):
    """'11 1/3 (1/3 + 10 + 1/3)' for the kiln wagons of a machine with pillar tracking, else ''."""
    th = (res.get('thirds') or {}).get(c['key'])
    if th:
        return th['text']
    ws = res.get('wagons_split')
    if not ws or c['key'] != 'wagons':
        return ''
    return ws['text'] + (f' ({ws["detail"]})' if ws['detail'] != ws['text'] else '')


def _wlabel(res, c):
    return 'Kiln wagons (finished pillars ÷ 3)' if _wtxt(res, c) else c['label']


def render_text(res, title):
    import re as _re
    P = res['production']
    cdefs = res.get('counter_defs') or [{'key': k, 'label': k} for k in ('pallets_l1', 'pallets_l2', 'wagons')]
    lines = [title,
             ' | '.join(f'{_wlabel(res, c)} {_wtxt(res, c) or P.get(c["key"], 0)}' for c in cdefs),
             'Availability: ' + ', '.join(f'G{g["n"]} {g["availability"]}%' for g in res['groups'] if g['states']),
             f'Alarms: {res["alarm_total"]} (critical {res["alarm_critical"]})']
    pz = res.get('pieces')
    if pz:
        lines.append(f'Pieces: {pz["in"]} unloaded ({pz["stacks"]} stacks × {pz["per_stack"]}) − {pz["out"]} packed '
                     f'({pz["packs"]} packs × {pz["per_pack"]}) = {pz["lost"]} lost'
                     + (f' ({pz["lost_pct"]} %)' if pz['lost_pct'] is not None else ''))
    kl = res.get('kiln')
    if kl:
        lines.append(f'Kiln: {kl["wagons"]} cars in, {kl.get("wagons_out", 0)} out, {kl["late_pushes"]} late pushes, gas {kl["gas_m3"]} m³'
                     + (f' ({kl["gas_m3_per_wagon"]} m³/car)' if kl['gas_m3_per_wagon'] is not None else ''))
        ds = [d for d in kl.get('doors', []) if any(d[m] for m in ('open_auto', 'open_manual', 'close_auto', 'close_manual'))]
        if ds:
            lines.append('Doors: ' + '; '.join(
                f'{d["label"]} opened {d["open_auto"] + d["open_manual"]} ({d["open_auto"]} auto, {d["open_manual"]} manual), '
                f'closed {d["close_auto"] + d["close_manual"]}' for d in ds))
    ef = (res.get('health') or {}).get('efficiency') or {}
    if ef.get('high'):
        lines.append(f'Health: gas {ef["pct"]} % above the usual {ef["normal"]} {ef["unit"]} – check burners, dampers, seals')
    dr = res.get('dryer')
    if dr:
        lines.append(f'Dryer: gas {dr["gas_m3"]} m³, running {dr["run_min"]} min'
                     + (f', {len(dr["probes"])} probe(s) out of limits / in error' if dr['probes'] else ''))
    bd = res.get('breakdowns') or {}
    for g in (bd.get('groups') or [])[:3]:
        lines.append(f'Breakdown: {str(g["cause"])[:60]} – {g["n"]}× {g["min"]:g} min. Check: {"; ".join(g["check"][:2])}')
    if res['pareto']:
        lines.append('Top downtime: ' + '; '.join(f'{p["cause"][:60]} ({_fmt_dur(p["dur"])})' for p in res['pareto'][:3]))
    if res.get('energy_kwh') is not None:
        lines.append(f'Energy: {res["energy_kwh"]} kWh ({res.get("kwh_per_pallet") or "–"} kWh/{res.get("kpi_label", "pallet").lower().rstrip("s")})')
    pd = res.get('pillars')
    if pd:
        c = pd.get('counts', {})
        lines.append(f'Pillars: {pd["pillars_complete"]} finished · filled in shift {c.get("full", 0)} · carried in/out '
                     f'{c.get("carried_in", 0)}/{c.get("carried_out", 0) + c.get("open", 0)} · 1–2 layers short (counted) {c.get("near", 0)} · incomplete {c.get("incomplete", 0)} · '
                     f'abandoned {c.get("abandoned", 0)}' + (f' · median fill {_fmt_dur(pd["median_fill_s"])}' if pd.get('median_fill_s') else ''))
        pos = shift_start_position(pd, res['start'])
        if pos:
            lines.append(pos)
    due = [p for p in res['pm'] if p['due']]
    if due:
        lines.append('PM due: ' + '; '.join(f'{p["task"]} {p["counter"]}' for p in due[:5]))
    return I18N.tr_lines(_re.sub('\ufffd+', '…', '\n'.join(lines)))
