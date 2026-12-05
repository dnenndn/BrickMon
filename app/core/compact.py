"""Shrink a BrickMon database file: switch it to incremental auto-vacuum (so later purges give space back to the disk)
and rebuild it once. BrickMon must be stopped while this runs (it can take a few minutes on a multi-GB file).

    python -m core.compact var\\B2_DECH.db            (from the app folder)   or   compact_db.bat
"""
import os
import sqlite3
import sys
import time


def drop_flashing(path, per_min=30, min_rows=1000, wait_s=60):
    """Delete from the event log the bits that changed more than per_min times per minute on average (flashing lamps,
    clock pulses) – they fill the database and say nothing."""
    c = sqlite3.connect(str(path), timeout=wait_s)
    rows = c.execute('SELECT tag, COUNT(*), MIN(ts), MAX(ts) FROM events GROUP BY tag').fetchall()
    names = dict(c.execute('SELECT id, addr FROM tags').fetchall())
    drop = [t for t, n, a, b in rows if n >= min_rows and n / max(60.0, b - a) * 60 > per_min]
    for t in drop:
        c.execute('DELETE FROM events WHERE tag=?', (t,))
    c.commit()
    c.close()
    return {'dropped': sorted(names.get(t, str(t)) for t in drop)}


def compact(path, flashing_per_min=30, wait_s=60):
    path = str(path)
    before = os.path.getsize(path)
    t0 = time.time()
    try:
        dropped = drop_flashing(path, flashing_per_min, wait_s=wait_s)['dropped'] if flashing_per_min else []
    except sqlite3.OperationalError as e:
        if 'locked' in str(e):
            raise
        dropped = []
    except sqlite3.Error:                          # not a BrickMon history file (outbox …)
        dropped = []
    c = sqlite3.connect(path, timeout=wait_s)
    c.execute('PRAGMA journal_mode=DELETE')
    c.execute('PRAGMA auto_vacuum=INCREMENTAL')
    c.execute('VACUUM')
    av = c.execute('PRAGMA auto_vacuum').fetchone()[0]
    c.execute('PRAGMA journal_mode=WAL')
    c.close()
    return {'file': path, 'before_mb': round(before / 1e6, 1), 'after_mb': round(os.path.getsize(path) / 1e6, 1),
            'seconds': round(time.time() - t0), 'auto_vacuum': av, 'flashing_bits_removed': dropped}


def main(files, wait_s=60):
    """Compact each file; a file still used by a running BrickMon is reported and skipped. Exit code 1 if any was."""
    rc = 0
    for f in files:
        try:
            print(compact(f, wait_s=wait_s))
        except sqlite3.OperationalError as e:
            if 'locked' not in str(e) and 'busy' not in str(e):
                raise
            rc = 1
            print(f'{f}: still in use – BrickMon (or another program) is still running on it. Skipped.')
    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
