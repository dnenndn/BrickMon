"""Movements learned from the data and confirmed by an engineer (stored per machine in app/var)."""
import json
from pathlib import Path


def _path(var_dir, machine_id):
    return Path(var_dir) / f'{machine_id}_movements.json'


def load_learned(var_dir, machine_id):
    p = _path(var_dir, machine_id)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []


def save_learned(var_dir, machine_id, items):
    p = _path(var_dir, machine_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(p)


def merge(cylinders, learned):
    """Add confirmed learned movements whose valve is not watched yet; indexes continue after the highest one."""
    watched = {c[k]['addr'] for c in cylinders for k in ('Q_UP', 'Q_DN') if c.get(k)}
    nxt = max([c['index'] for c in cylinders] + [-1]) + 1
    out = list(cylinders)
    for m in learned:
        if m.get('ignored') or not m.get('confirmed', True):
            continue
        valves = {m[k]['addr'] for k in ('Q_UP', 'Q_DN') if m.get(k)}
        if not valves:
            continue
        # a confirmed learned pair settles an unconfirmed movement (e.g. names and PLC program disagreed)
        old = next((i for i, c in enumerate(out) if c.get('confirmed') is False and
                    valves & {c[k]['addr'] for k in ('Q_UP', 'Q_DN') if c.get(k)}), None)
        if old is not None:
            out[old] = dict(m, index=out[old]['index'], source='learned', confirmed=True)
            continue
        if valves & watched:
            continue
        out.append(dict(m, index=nxt, source='learned'))
        watched |= valves
        nxt += 1
    return out
