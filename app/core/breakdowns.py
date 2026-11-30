"""Breakdown explanation: one plain-language explanation per stop, built only from recorded facts.

Used live (fault stops longer than [breakdowns] live_after_min) and in the shift report. No AI here: the report
may add an AI paragraph through the AI_NOTES hook (set by brickmon.py when the assistant is enabled).
"""
import threading
import time

AI_NOTES = None          # callable(machine: str, groups: list[dict]) -> {key: text}; set by brickmon.py

ADVICE = {
    'movement': ['air pressure of the zone', 'the valve {valve}', 'the end sensor {sensor} (dirty, moved, cable)',
                 'mechanical binding of the movement'],
    'drive': ['the drive display / fault code', 'motor and load (blocked chain or roller?)', 'drive cooling and fuses'],
    'bus': ['the PROFIBUS / PROFINET station named in the alarm (power, connector, terminating resistor)'],
    'supply': ['the power supply / fuse named in the alarm'],
    'sensor': ['the inputs listed as missing (sensor dirty, misaligned or cable)', 'Diagnose → "Where is the machine stuck?"'],
    'plc_alarm': ['alarm bit {alarm}', 'the first signal that changed: {first}', 'Diagnose → the alarm address shows the live logic'],
    'manual': ['nothing to repair – ask the operator why the machine was put in MANUAL'],
    'other': ['the alarm list and the flight recording of this stop'],
}


def cause_type(cause_key, kind, movement):
    k = (cause_key or '').upper()
    if movement or k.startswith('CYL'):
        return 'movement'
    if k.startswith('DRV'):
        return 'drive'
    if k.startswith(('DP', 'PN')):
        return 'bus'
    if k.startswith('PWR'):
        return 'supply'
    if (kind or '') == 'manual':
        return 'manual'
    if not k and 'no alarm' in (kind or ''):
        return 'sensor'
    if k:
        return 'plc_alarm'
    return 'other'


def _hm(ts):
    return time.strftime('%H:%M', time.localtime(ts))


def _check(ct, movement, advice, alarm=None, first=None):
    lines = list((advice or {}).get(ct) or [])
    custom = bool(lines)
    if not custom:
        lines = list(ADVICE.get(ct, ADVICE['other']))
    mv = movement or {}
    out = []
    for ln in lines:
        if '{valve}' in ln or '{sensor}' in ln:
            if not mv:
                continue
            ln = ln.format(valve=mv.get('valve') or '?', sensor=mv.get('sensor') or '?')
        if '{alarm}' in ln:
            if not (alarm or {}).get('addr'):
                continue
            ln = ln.format(alarm=alarm['addr']) + (f' – condition: {alarm["hint"]}' if alarm.get('hint') else '')
        if '{first}' in ln:
            if not first:
                continue
            ln = ln.format(first=first[0])
        out.append(ln)
    if custom and mv:       # an override replaces the generic advice; the addresses are still given
        if mv.get('valve'):
            out.append(f'valve {mv["valve"]}')
        if mv.get('sensor'):
            out.append(f'end sensor {mv["sensor"]}')
    return out


def explain(stop, facts, now, advice=None, days=7):
    mv = facts.get('movement')
    kind = stop.get('kind') or ''
    ct = cause_type(stop.get('cause_key'), kind, mv)
    end = stop.get('end')
    dur_s = max(0, (end or now) - stop['start'])
    dur = f'{round(dur_s)} s' if dur_s < 60 else f'{round(dur_s / 60)} min'
    head = (f'{facts.get("machine", "")} – {facts.get("group", "")} stopped {_hm(stop["start"])} '
            f'({dur} so far).' if end is None else
            f'{facts.get("machine", "")} – {facts.get("group", "")} stopped {_hm(stop["start"])} (lasted {dur}).')
    ctext = (stop.get('cause_text') or '').strip()
    first = facts.get('first_out') or []
    if mv:
        norm = f', normal {mv["baseline"]:.1f} s' if mv.get('baseline') else ''
        lim = f', limit {mv["limit"]:g} s' if mv.get('limit') else ''
        el = f'{mv["elapsed"]:.1f} s' if mv.get('elapsed') is not None else ''
        detail = ', '.join(x for x in (el, norm.lstrip(', '), lim.lstrip(', ')) if x)
        cause = (f'{mv["name"]} {mv.get("dir", "")} did not reach its end sensor {mv.get("sensor")}'
                 + (f' ({detail})' if detail else '') + (' – BrickMon time-out' if mv.get('timed_out') else ''))
        cs = f'Cause: {cause}.'
    elif ct == 'manual':
        cause = 'Stopped by the operator (MANUAL) – no fault'
        cs = cause + '.'
    elif ct == 'sensor' or (not stop.get('cause_key') and kind != 'fault'):
        cause = ctext or 'No alarm and no missing input found'
        cs = (f'No alarm. {ctext.removeprefix("No alarm. ")}.' if ctext else 'No alarm and no missing input found.')
    else:
        cause = ctext or stop.get('cause_key') or 'unknown'
        cs = f'Cause: {cause}.' + (f' First signal: {first[0]}.' if first else '')
    hist = facts.get('history') or {'n': 1, 'min': 0}
    hs = (f'Same cause {hist["n"]}× in {days:g} days, {hist["min"]:g} min lost.' if hist.get('n', 0) > 1
          else f'First time in {days:g} days.')
    also = facts.get('also') or []
    check = _check(ct, mv, advice, facts.get('alarm'), first)
    parts = [head, cs, hs]
    if also:
        parts.append('Also stopped: ' + ', '.join(also) + '.')
    if check:
        parts.append('Check first: ' + '; '.join(check) + '.')
    return {'cause_type': ct, 'cause_key': stop.get('cause_key') or '', 'cause': cause, 'check': check,
            'history': hist, 'movement': mv, 'first_out': first, 'also': also, 'text': ' '.join(parts),
            'fault': kind == 'fault', 'stop_id': stop.get('id'), 'grp': stop.get('grp'), 'start': stop['start'],
            'group': facts.get('group', '')}


def history(db, cause_key, cause_text, now, days):
    since = now - days * 86400
    if cause_key:
        rows = db.execute('SELECT start, end FROM stops WHERE cause_key=? AND start>=?', (cause_key, since)).fetchall()
    else:
        rows = db.execute("SELECT start, end FROM stops WHERE (cause_key IS NULL OR cause_key='') AND cause_text=? "
                          'AND start>=?', (cause_text or '', since)).fetchall()
    tot = sum(max(0, (r[1] or now) - r[0]) for r in rows)
    return {'n': len(rows), 'min': round(tot / 60, 1)}


def group_for_report(items):
    g = {}
    for it in items:
        k = it.get('cause_key') or it.get('cause') or '?'
        x = g.setdefault(k, {'key': k, 'cause': it.get('cause'), 'cause_type': it.get('cause_type'), 'n': 0, 'min': 0.0,
                             'longest': it, 'check': it.get('check', []), 'items': []})
        x['n'] += 1
        x['min'] += (it.get('dur') or 0) / 60
        x['items'].append(it)
        if (it.get('dur') or 0) > (x['longest'].get('dur') or 0):
            x['longest'] = it
    out = sorted(g.values(), key=lambda r: -r['min'])
    for r in out:
        r['min'] = round(r['min'], 1)
    return out


def add_ai_notes(res, machine, enabled, timeout_s=60):
    """Ask the AI for a short note per cause group (top 5). Never raises; the report goes out without notes on failure."""
    bd = res.get('breakdowns')
    if not bd or not bd.get('groups') or not enabled or AI_NOTES is None:
        return
    top = bd['groups'][:5]
    facts = [{'key': g['key'], 'cause': g['cause'], 'n': g['n'], 'min': g['min'], 'text': g['longest'].get('text'),
              'check': g['check']} for g in top]
    box = {}

    def run():
        try:
            box['r'] = AI_NOTES(machine, facts)
        except Exception as e:  # noqa: BLE001 - any failure only removes the notes
            box['e'] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        bd['ai'] = f'AI notes unavailable this time (no answer within {timeout_s:g} s)'
        return
    if 'e' in box:
        bd['ai'] = f'AI notes unavailable this time ({str(box["e"])[:120]})'
        return
    notes = box.get('r') or {}
    for g in top:
        if notes.get(g['key']):
            g['ai'] = str(notes[g['key']])[:600]
    bd['ai'] = 'ok'
