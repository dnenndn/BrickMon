"""Shrink a BrickMon database file: switch it to incremental auto-vacuum (so later purges give space back to the disk)
and rebuild it once. BrickMon must be stopped while this runs (it can take a few minutes on a multi-GB file).

    python -m core.compact var\\B2_DECH.db            (from the app folder)   or   compact_db.bat
"""
import os
import sqlite3
import sys
import time


def compact(path):
    path = str(path)
    before = os.path.getsize(path)
    t0 = time.time()
    c = sqlite3.connect(path, timeout=60)
    c.execute('PRAGMA journal_mode=DELETE')
    c.execute('PRAGMA auto_vacuum=INCREMENTAL')
    c.execute('VACUUM')
    av = c.execute('PRAGMA auto_vacuum').fetchone()[0]
    c.execute('PRAGMA journal_mode=WAL')
    c.close()
    return {'file': path, 'before_mb': round(before / 1e6, 1), 'after_mb': round(os.path.getsize(path) / 1e6, 1),
            'seconds': round(time.time() - t0), 'auto_vacuum': av}


if __name__ == '__main__':
    for f in sys.argv[1:]:
        print(compact(f))
