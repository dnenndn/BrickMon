"""Shrink a BrickMon database file: switch it to incremental auto-vacuum (so later purges give space back to the disk)
and rebuild it once. BrickMon must be stopped while this runs (it can take a few minutes on a multi-GB file).

    python -m core.compact var\\B2_DECH.db            (from the app folder)   or   compact_db.bat
"""
import os
import sqlite3
import sys
import time


def drop_flashing(path, per_min=30, min_rows=1000):
    """Delete from the event log the bits that changed more than per_min times per minute on average (flashing lamps,
    clock pulses) – they fill the database and say nothing."""
    c = sqlite3.connect(str(path), timeout=60)
    rows = c.execute('SELECT tag, COUNT(*), MIN(ts), MAX(ts) FROM events GROUP BY tag').fetchall()
    names = dict(c.execute('SELECT id, addr FROM tags').fetchall())
    drop = [t for t, n, a, b in rows if n >= min_rows and n / max(60.0, b - a) * 60 > per_min]
    for t in drop:
        c.execute('DELETE FROM events WHERE tag=?', (t,))
    c.commit()
    c.close()
    return {'dropped': sorted(names.get(t, str(t)) for t in drop)}


def compact(path, flashing_per_min=30):
    path = str(path)
    before = os.path.getsize(path)
    t0 = time.time()
    try:
        dropped = drop_flashing(path, flashing_per_min)['dropped'] if flashing_per_min else []
    except sqlite3.Error:                          # not a BrickMon history file (outbox …)
        dropped = []
    c = sqlite3.connect(path, timeout=60)
    c.execute('PRAGMA journal_mode=DELETE')
    c.execute('PRAGMA auto_vacuum=INCREMENTAL')
    c.execute('VACUUM')
    av = c.execute('PRAGMA auto_vacuum').fetchone()[0]
    c.execute('PRAGMA journal_mode=WAL')
    c.close()
    return {'file': path, 'before_mb': round(before / 1e6, 1), 'after_mb': round(os.path.getsize(path) / 1e6, 1),
            'seconds': round(time.time() - t0), 'auto_vacuum': av, 'flashing_bits_removed': dropped}


if __name__ == '__main__':
    for f in sys.argv[1:]:
        print(compact(f))
