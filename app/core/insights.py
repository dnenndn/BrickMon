"""Insights – what the logged data says about a machine (no AI needed; the AI assistant reads the same results).

Sections
  unused      I/O that never changed, outputs never switched, drives that never ran, alarms never seen,
              blocks never called, spare-marked I/O that is in fact used        -> candidates to remove / check
  monitor     signals that change just before stops, flickering sensors, chattering alarms -> new things to watch
  wear        cylinder movements getting slower                                  -> maintenance
  losses      availability and stop causes per shift, recurring alarm chains, pillar fill times per shift
Every item: {sev: info|warn, title, detail, addr?, action}
"""
import math
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime

from . import addr as A


def _name(eng, ad):
    s = eng.model.symbols.get(ad) or {}
    return s.get('name') or ''


def _lbl(eng, ad):
    n = _name(eng, ad)
    c = eng.model.comment(ad) if hasattr(eng.model, 'comment') else ''
    return f'{ad} "{n}"' + (f' ({c})' if c and c != n else '') if n else ad


def analyse(eng, days=14, min_days=None):
    t1 = time.time()
    t0 = t1 - days * 86400
    cfg = eng.cfg.get('insights', {})
    min_days = float(min_days if min_days is not None else cfg.get('min_days', 5))
    first = eng.hist.kv_get('first_seen') or t1
    cov_from = max(t0, first)
    cov_days = round((t1 - cov_from) / 86400, 2)
    enough = cov_days >= min_days
    db = eng.hist.reader()
    tags = {r[0]: r[1] for r in db.execute('SELECT id, addr FROM tags')}
    usage = {}
    for tag, n, on in db.execute('SELECT tag, COUNT(*), SUM(v) FROM events WHERE ts>=? GROUP BY tag', (cov_from,)):
        if tag in tags:
            usage[tags[tag]] = (n, on or 0)
    snap = eng.snap
    M = eng.M
    sections = []

    # ------------------------------------------------------------------ unused / removal candidates
    items = []
    io = [r for r in M.get('io', []) if r['addr'][0] in 'IQ']
    stuck_in1, stuck_in0, never_q, spare_used = [], [], [], []
    for r in io:
        ad = r['addr']
        v = snap.get(ad) if snap else None
        if v is None:
            continue
        n = usage.get(ad, (0, 0))[0]
        if r.get('spare') and n > 0:
            spare_used.append((ad, r, n))
        if n or not enough:
            continue
        if ad[0] == 'I':
            (stuck_in1 if v else stuck_in0).append(r)
        elif not v:
            never_q.append(r)
    by_byte = defaultdict(list)
    for r in stuck_in0 + never_q:
        p = A.parse(r['addr'])
        by_byte[(r['addr'][0], p.byte)].append(r)
    whole = {k for k, v in by_byte.items() if len(v) == 8}
    for (area, b) in sorted(whole):
        items.append({'sev': 'info', 'title': f'{area}B{b}: none of the 8 {"inputs" if area == "I" else "outputs"} changed in {cov_days:g} days',
                      'detail': 'Whole byte unused while monitored – spare module channels, or a function that is not used any more.',
                      'addr': f'{area}{b}.0', 'action': 'Check whether the module / function is still needed.'})
    for r in stuck_in0:
        p = A.parse(r['addr'])
        if ('I', p.byte) in whole:
            continue
        items.append({'sev': 'info', 'title': f'Input {_lbl(eng, r["addr"])} never switched on',
                      'detail': f'Always 0 for {cov_days:g} days.', 'addr': r['addr'],
                      'action': 'Unused, disconnected or a broken sensor – check before removing it from the program.'})
    for r in stuck_in1:
        items.append({'sev': 'warn' if any(k in (r.get('name', '') + r.get('comment', '')).upper() for k in ('EMER', 'SICUR', 'ARRET', 'BARR', 'TERM', 'THERM', 'PROT'))
                      else 'info', 'title': f'Input {_lbl(eng, r["addr"])} always ON',
                      'detail': f'Never went to 0 in {cov_days:g} days.', 'addr': r['addr'],
                      'action': 'Normal for supplies / healthy contacts; for a safety or position sensor check for a jumper or a stuck switch.'})
    for r in never_q:
        p = A.parse(r['addr'])
        if ('Q', p.byte) in whole:
            continue
        items.append({'sev': 'info', 'title': f'Output {_lbl(eng, r["addr"])} never switched on',
                      'detail': f'Off for {cov_days:g} days.', 'addr': r['addr'],
                      'action': 'Function not used (e.g. a format or option not produced) or spare – candidate to remove.'})
    for ad, r, n in spare_used:
        items.append({'sev': 'warn', 'title': f'{_lbl(eng, ad)} is marked spare but is in use',
                      'detail': f'{n} changes in {cov_days:g} days.', 'addr': ad,
                      'action': 'Update the symbol table / drawings so nobody reuses this channel.'})
    C = eng.counters
    for d in M.get('drives', []):
        if d.get('maybe_disabled') or d.get('kind') == 'hardwired':
            continue
        if enough and C.get(f'drv:{d["tag"]}:run_s', 0) == 0 and d['tag'] in eng.drive_live:
            items.append({'sev': 'info', 'title': f'Drive {d.get("name") or d["tag"]} never ran',
                          'detail': f'No running time recorded in {cov_days:g} days.', 'addr': d.get('fault_bit') or '',
                          'action': 'Spare / out of service drive – candidate to remove, or check why it is never used.'})
    al = {}
    for k, n, dur, short in db.execute('SELECT key, COUNT(*), SUM(COALESCE(end, ?) - start), '
                                       'SUM(CASE WHEN end IS NOT NULL AND end - start < 5 THEN 1 ELSE 0 END) '
                                       'FROM alarms WHERE start>=? GROUP BY key', (t1, cov_from)):
        al[k] = (n, dur or 0, short or 0)
    never = [d for k, d in eng.alarm_defs.items() if d.source == 'plc' and k not in al]
    if enough and never:
        items.append({'sev': 'info', 'title': f'{len(never)} PLC alarms never occurred in {cov_days:g} days',
                      'detail': '; '.join(d.text[:60] for d in never[:25]) + (' …' if len(never) > 25 else ''),
                      'action': 'Not a problem by itself – but an alarm that can never occur (sensor removed, function unused) is a candidate to remove.'})
    nc = list(eng.model.base.get('not_called', []) or M.get('not_called_blocks', []) or [])
    if nc:
        nc_txt = ', '.join(x if isinstance(x, str) else str(x.get('id', x)) for x in nc[:30])
        items.append({'sev': 'info', 'title': f'{len(nc)} program blocks are never called', 'detail': nc_txt,
                      'action': 'Dead code: remove from the PLC after checking nobody calls them from the HMI.'})
    for f in M.get('findings', []):
        if f.get('sev') in ('critical', 'warning') and any(w in f.get('title', '').lower() for w in ('disabled', 'dead', 'not used', 'never', 'uncalled', 'spare')):
            items.append({'sev': 'warn' if f['sev'] == 'critical' else 'info', 'title': f['title'], 'detail': (f.get('detail') or f.get('text') or '')[:400],
                          'action': 'From the program analysis.'})
    sections.append({'id': 'unused', 'title': 'Unused – candidates to remove or check', 'items': items})

    # ------------------------------------------------------------------ new things to monitor
    items = []
    alarm_addrs = {d.addr for d in eng.alarm_defs.values() if d.addr}
    stops = db.execute('SELECT id, grp, start, end, cause_text FROM stops WHERE start>=? ORDER BY start DESC LIMIT 400',
                       (cov_from,)).fetchall()
    hours = max(1.0, (t1 - cov_from) / 3600)
    if len(stops) >= 5:
        hit = Counter()
        dirn = defaultdict(Counter)
        inv = {v: k for k, v in tags.items()}
        for sid, grp, st, en, cause in stops:
            seen = set()
            for tag, v in db.execute('SELECT tag, v FROM events WHERE ts BETWEEN ? AND ?', (st - 30, st)):
                ad = tags.get(tag)
                if ad and ad not in seen and ad[0] in 'IQM':
                    seen.add(ad)
                    dirn[ad][v] += 1
            hit.update(seen)
        ns = len(stops)
        cands = []
        for ad, obs in hit.items():
            rate = usage.get(ad, (0, 0))[0] / hours
            p = 1 - math.exp(-rate * 30 / 3600)
            exp_ = max(p * ns, 0.05)
            lift = obs / exp_
            if obs >= 3 and obs / ns >= 0.15 and lift >= 3 and ad not in alarm_addrs:
                cands.append((lift, obs, ad))
        for lift, obs, ad in sorted(cands, reverse=True)[:12]:
            v = dirn[ad].most_common(1)[0][0]
            items.append({'sev': 'warn' if obs / ns >= 0.4 else 'info',
                          'title': f'{_lbl(eng, ad)} changes just before stops',
                          'detail': f'Went to {v} in the 30 s before {obs} of {ns} stops ({obs / ns:.0%}); {lift:.0f}× more often than by chance.',
                          'addr': ad, 'action': 'Candidate for a new alarm or early warning – check what this signal means for the stop.'})
    for ad, (n, on) in sorted(usage.items(), key=lambda x: -x[1][0])[:40]:
        if ad[0] == 'I' and n / hours > 600:
            items.append({'sev': 'warn', 'title': f'Input {_lbl(eng, ad)} switches {n / hours:.0f} times per hour',
                          'detail': 'Much faster than a machine cycle – typical for a flickering sensor, loose wire or bad reflector.',
                          'addr': ad, 'action': 'Check the sensor and its wiring; consider a flicker alarm.'})
    for ad in list(getattr(eng, 'noisy', {}))[:10]:
        if ad[0] == 'I' and not any(i.get('addr') == ad for i in items):
            items.append({'sev': 'info', 'title': f'Input {_lbl(eng, ad)} was too fast to log', 'addr': ad,
                          'detail': 'More than the logging limit per minute.', 'action': 'Check for flicker.'})
    for k, (n, dur, short) in sorted(al.items(), key=lambda x: -x[1][0]):
        d = eng.alarm_defs.get(k)
        perday = n / max(cov_days, 0.5)
        if n >= 10 and (perday >= 20 or short / n >= 0.6):
            items.append({'sev': 'warn', 'title': f'Alarm chatters: {(d.text if d else k)[:80]}',
                          'detail': f'{n} times in {cov_days:g} days ({perday:.0f}/day), {short} of them shorter than 5 s.',
                          'addr': d.addr if d else '', 'action': 'Add a delay / hysteresis in the PLC or fix the sensor; frequent short alarms hide real ones.'})
    sections.append({'id': 'monitor', 'title': 'New things to monitor', 'items': items})

    # ------------------------------------------------------------------ movements found in the data
    items = []
    from .movements import load_learned
    learned = load_learned(eng.cfg.get('var_dir', 'var'), eng.cfg.get('id', '')) if eng.cfg.get('id') else []
    watched = {c[k]['addr'] for c in M.get('cylinders', []) if c.get('confirmed') is not False
               for k in ('Q_UP', 'Q_DN') if c.get(k)}
    watched |= {m[k]['addr'] for m in learned for k in ('Q_UP', 'Q_DN') if m.get(k)}
    io_tags = {t: a for t, a in tags.items() if a[:1] in 'IQ' and '.' in a}
    if io_tags:
        t_from = max(cov_from, t1 - 7 * 86400)
        ev = [(ts, io_tags[tag], 1) for ts, tag in db.execute(
            'SELECT ts, tag FROM events WHERE ts>=? AND v=1 ORDER BY ts LIMIT 2000000', (t_from,)) if tag in io_tags]
        outs = {a for a in io_tags.values() if a[0] == 'Q'}
        ins = {a for a in io_tags.values() if a[0] == 'I'}
        for p in learn_pairs(ev, outs, ins, watched)[:40]:
            items.append({'sev': 'info', 'title': f'New movement: {_lbl(eng, p["valve"])} → {_lbl(eng, p["sensor"])}',
                          'detail': f'The sensor followed the valve in {p["share"]:.0%} of {p["n"]} cycles, median {p["median_s"]} s '
                                    f'(90 % within {p["p90_s"]} s).', 'addr': p['valve'],
                          'action': 'Confirm it to time this movement (alarms after a restart), or ignore it.',
                          'pair': dict(p, valve_name=_name(eng, p['valve']), sensor_name=_name(eng, p['sensor']))})
    sections.append({'id': 'movements_found', 'title': 'Movements found in the data', 'items': items})

    # ------------------------------------------------------------------ wear
    items = []
    cyl = defaultdict(list)
    for idx, dr, ts, tr in db.execute('SELECT idx, dir, ts, travel FROM cyl WHERE ts>=? ORDER BY ts', (cov_from,)):
        cyl[(idx, dr)].append(tr)
    names = {c['index']: c.get('name', '') for c in M.get('cylinders', [])}
    for (idx, dr), v in cyl.items():
        if len(v) < 40:
            continue
        q = max(10, len(v) // 4)
        a, b = statistics.median(v[:q]), statistics.median(v[-q:])
        if a > 0 and (b - a) / a >= 0.15:
            items.append({'sev': 'warn', 'title': f'Cylinder {idx} {names.get(idx, "")} {dr} is getting slower',
                          'detail': f'Median travel {a:.2f} s → {b:.2f} s (+{(b - a) / a:.0%}) over {cov_days:g} days.',
                          'action': 'Check air pressure, throttle valves, seals and guiding before it times out.'})
    for d in M.get('drives', []):
        k = f'drv:{d["tag"]}'
        rs = C.get(k + ':run_s', 0)
        if rs > 3600 and C.get(k + ':faults', 0) >= 3:
            items.append({'sev': 'warn', 'title': f'Drive {d.get("name") or d["tag"]}: {int(C[k + ":faults"])} faults',
                          'detail': f'{rs / 3600:.0f} h running, max current {C.get(k + ":max_i", 0):.0f}.',
                          'action': 'Look at the fault history of this drive.'})
    sections.append({'id': 'wear', 'title': 'Wear and drift', 'items': items})

    # ------------------------------------------------------------------ losses per shift
    items = []
    shift_of = {}

    def sname(ts):
        h = int(ts // 3600)
        if h not in shift_of:
            shift_of[h] = eng.current_shift(datetime.fromtimestamp(h * 3600 + 1800))['name']
        return shift_of[h]
    st_dur = defaultdict(lambda: defaultdict(float))
    for st, en, grp, state in db.execute('SELECT start, end, grp, state FROM states WHERE end>? AND start<?', (cov_from, t1)):
        a, b = max(st, cov_from), min(en or t1, t1)
        if b > a:
            st_dur[sname(a)][state] += b - a
    per_shift = {}
    for sh, d in st_dur.items():
        tot = sum(d.values())
        per_shift[sh] = round(100 * d.get('RUN', 0) / tot, 1) if tot else None
    causes = defaultdict(Counter)
    cdur = defaultdict(Counter)
    for sid, grp, st, en, cause in stops:
        causes[sname(st)][cause or '?'] += 1
        cdur[sname(st)][cause or '?'] += (en or t1) - st
    if per_shift:
        best = max(per_shift.items(), key=lambda x: x[1] or 0)
        worst = min(per_shift.items(), key=lambda x: x[1] or 0)
        items.append({'sev': 'warn' if best[1] and worst[1] is not None and best[1] - worst[1] >= 10 else 'info',
                      'title': 'Run time per shift: ' + ', '.join(f'{k} {v}%' for k, v in sorted(per_shift.items())),
                      'detail': f'Best {best[0]}, worst {worst[0]}. Top stop causes in {worst[0]}: ' +
                                '; '.join(f'{c[:60]} ({fmt_d(cdur[worst[0]][c])})' for c, _ in cdur[worst[0]].most_common(3)),
                      'action': 'Compare how the shifts start and run the line; the stop causes show where the time goes.'})
    rows = db.execute('SELECT key, text, start FROM alarms WHERE start>=? ORDER BY start', (cov_from,)).fetchall()
    pairs = Counter()
    ptxt = {}
    for i, (k, tx, st) in enumerate(rows):
        ptxt[k] = tx
        for k2, tx2, st2 in rows[i + 1:i + 6]:
            if st2 - st > 60:
                break
            if k2 != k:
                pairs[(k, k2)] += 1
                ptxt[k2] = tx2
    for (a_, b_), n in pairs.most_common(6):
        if n >= 3:
            items.append({'sev': 'info', 'title': f'Alarm chain ({n}×): {ptxt[a_][:50]} → {ptxt[b_][:50]}',
                          'detail': 'The second alarm follows the first within 60 s.',
                          'action': 'Treat the first one as the root cause; the second may be a consequence.'})
    try:
        pl = db.execute('SELECT start, end, layers, target, status FROM pillars WHERE start>=?', (cov_from,)).fetchall()
    except Exception:
        pl = []
    if pl:
        ps = defaultdict(list)
        bad = Counter()
        for st, en, ly, tg, status in pl:
            if status == 'complete' and en:
                ps[sname(st)].append(en - st)
            elif status in ('incomplete', 'abandoned'):
                bad[sname(st)] += 1
        txt = ', '.join(f'{k}: median {fmt_d(statistics.median(v))} ({len(v)})' for k, v in sorted(ps.items()))
        items.append({'sev': 'warn' if sum(bad.values()) else 'info',
                      'title': 'Pillar fill time per shift – ' + (txt or 'no complete pillars'),
                      'detail': ('Incomplete / abandoned pillars per shift: ' + ', '.join(f'{k} {v}' for k, v in bad.items()))
                      if bad else 'No incomplete or abandoned pillars.',
                      'action': 'A slower shift with the same recipe points to handling / waiting time, not the machine.'})
    sections.append({'id': 'losses', 'title': 'Losses and improvements', 'items': items})
    db.close()
    return {'machine': {'id': eng.cfg.get('id', ''), 'name': M.get('machine', {}).get('name', ''),
                        'description': M.get('machine', {}).get('description', '')},
            'period': {'from': t0, 'to': t1, 'days': days, 'monitored_days': cov_days, 'enough_data': enough,
                       'min_days': min_days},
            'counts': {s['id']: len(s['items']) for s in sections},
            'availability_per_shift': per_shift,
            'stops': len(stops), 'sections': sections, 'generated': t1}


def learn_pairs(events, outputs, inputs, watched, min_n=20, max_delay=15.0, min_share=0.8):
    """Valve → sensor pairs hidden in the data: after each rising edge of an unwatched output, the first input that
    rises within max_delay s. Proposed when the same input follows in >= min_share of >= min_n edges."""
    follow = defaultdict(list)            # valve -> [(sensor or None, delay)]
    pending = {}                          # valve -> time of its rising edge, waiting for the first input
    for ts, ad, v in events:
        if v != 1:
            continue
        if ad in outputs and ad not in watched:
            if ad in pending:
                follow[ad].append((None, None))
            pending[ad] = ts
        elif ad in inputs:
            for q, t0 in list(pending.items()):
                if 0 < ts - t0 <= max_delay:
                    follow[q].append((ad, ts - t0))
                    del pending[q]
                elif ts - t0 > max_delay:
                    follow[q].append((None, None))
                    del pending[q]
    for q in pending:
        follow[q].append((None, None))
    out = []
    for q, lst in follow.items():
        n = len(lst)
        if n < min_n:
            continue
        cnt = Counter(s for s, _ in lst if s)
        if not cnt:
            continue
        sensor, k = cnt.most_common(1)[0]
        if k / n < min_share:
            continue
        d = sorted(x for s_, x in lst if s_ == sensor)
        out.append({'valve': q, 'sensor': sensor, 'n': n, 'share': round(k / n, 2),
                    'median_s': round(statistics.median(d), 2), 'p90_s': round(d[int(0.9 * (len(d) - 1))], 2)})
    return sorted(out, key=lambda p: -p['n'])


def fmt_d(s):
    s = int(s or 0)
    return f'{s // 3600}h{s % 3600 // 60:02d}' if s >= 3600 else f'{s // 60}m{s % 60:02d}s'
