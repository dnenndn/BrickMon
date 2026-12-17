"""Shrink a BrickMon machine database right away (stop the BrickMon service first).

  python tools/db_shrink.py --db app/var/COSMEC.db --events-days 14 --skip M500-M599 I3.0
  python tools/db_shrink.py --db app/var/COSMEC.db --report            # only show what fills it

Deletes bit-change events older than --events-days and the events of the --skip signals (same syntax as
[machines.logging] event_skip), then VACUUMs the file so the space goes back to the disk. Trends, alarms,
production, pillars and reports are not touched. A copy <db>.bak is made first unless --no-backup.
"""
import argparse
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from core.engine import Engine  # noqa: E402


class _Rules:
    _skip_rules = None
    skip_event = Engine.skip_event

    def __init__(self, skip):
        self.cfg = {'logging': {'event_skip': skip}}


def report(db):
    mb = Path(db.execute('PRAGMA database_list').fetchone()[2]).stat().st_size / 1e6
    print(f'file {mb:.1f} MB')
    for t in ('events', 'trend', 'alarms', 'production'):
        print(f'  {t:11} {db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]:>12,} rows')
    since = time.time() - 86400
    rows = db.execute('SELECT t.addr, t.name, COUNT(*) c FROM events e JOIN tags t ON t.id=e.tag WHERE e.ts>=? '
                      'GROUP BY e.tag ORDER BY c DESC LIMIT 25', (since,)).fetchall()
    print('bits writing the most events in the last 24 h:')
    for a, n, c in rows:
        print(f'  {a:14} {c:>9,}  {n or ""}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', required=True)
    ap.add_argument('--events-days', type=float)
    ap.add_argument('--skip', nargs='*', default=[])
    ap.add_argument('--report', action='store_true')
    ap.add_argument('--no-backup', action='store_true')
    a = ap.parse_args()
    db = sqlite3.connect(a.db)
    if a.report or (a.events_days is None and not a.skip):
        report(db)
        return
    if not a.no_backup:
        shutil.copy2(a.db, a.db + '.bak')
        print('backup', a.db + '.bak')
    n = 0
    if a.events_days is not None:
        n += db.execute('DELETE FROM events WHERE ts < ?', (time.time() - a.events_days * 86400,)).rowcount
    if a.skip:
        r = _Rules(a.skip)
        ids = []
        for i, ad in db.execute('SELECT id, addr FROM tags').fetchall():
            try:
                if ad and r.skip_event(ad):
                    ids.append(i)
            except (ValueError, IndexError):
                pass                                   # a trend key, not a bit address
        for i in ids:
            n += db.execute('DELETE FROM events WHERE tag = ?', (i,)).rowcount
    db.commit()
    print(f'{n:,} events deleted, compacting…')
    db.execute('VACUUM')
    db.close()
    print(f'done: {Path(a.db).stat().st_size / 1e6:.1f} MB')


if __name__ == '__main__':
    main()
