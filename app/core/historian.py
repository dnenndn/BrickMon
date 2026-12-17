"""SQLite storage: event log (bit changes), trends, alarms, incidents (flight recorder),
production, group states, stops, maintenance counters, reports, audit."""
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
PRAGMA auto_vacuum=INCREMENTAL;
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS tags(id INTEGER PRIMARY KEY, addr TEXT UNIQUE, name TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS events(ts REAL, tag INTEGER, v INTEGER);
CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ev_tag ON events(tag, ts);
CREATE TABLE IF NOT EXISTS trend(ts REAL, tag INTEGER, v REAL);
CREATE INDEX IF NOT EXISTS tr_tag ON trend(tag, ts);
CREATE TABLE IF NOT EXISTS alarms(id INTEGER PRIMARY KEY, key TEXT, source TEXT, no INTEGER, text TEXT, severity TEXT,
  area TEXT, start REAL, end REAL, ack REAL, ack_by TEXT, incident INTEGER, details TEXT);
CREATE INDEX IF NOT EXISTS al_start ON alarms(start);
CREATE INDEX IF NOT EXISTS al_key ON alarms(key, start);
CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY, ts REAL, alarm_key TEXT, title TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS production(ts REAL, line TEXT, item TEXT, n INTEGER, format TEXT, cycle_s REAL);
CREATE INDEX IF NOT EXISTS pr_ts ON production(ts);
CREATE TABLE IF NOT EXISTS states(start REAL, end REAL, grp INTEGER, state TEXT);
CREATE INDEX IF NOT EXISTS st_start ON states(start);
CREATE TABLE IF NOT EXISTS stops(id INTEGER PRIMARY KEY, grp INTEGER, start REAL, end REAL, kind TEXT, cause_key TEXT, cause_text TEXT);
CREATE INDEX IF NOT EXISTS sp_start ON stops(start);
CREATE TABLE IF NOT EXISTS breakdowns(stop_id INTEGER PRIMARY KEY, data TEXT, announced REAL, ended_sent REAL);
CREATE TABLE IF NOT EXISTS counters(key TEXT PRIMARY KEY, value REAL, updated REAL);
CREATE TABLE IF NOT EXISTS cyl(ts REAL, idx INTEGER, dir TEXT, travel REAL);
CREATE INDEX IF NOT EXISTS cyl_idx ON cyl(idx, ts);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, start REAL, end REAL, label TEXT, html TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS audit(ts REAL, user TEXT, action TEXT, addr TEXT, value TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS notes(ts REAL, user TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


def trend_should_store(last, now, v, band=None, rel=0.005, abs_=0.1, min_s=5, max_s=300):
    """Store a trend point? last = (ts, value) of the last stored point or None.
    band: configured deadband for this value (None = automatic: rel × |value|, at least abs_).
    A change bigger than the band is stored at most every min_s seconds (a step of 5 bands at once);
    a value that does not move is stored every max_s seconds (heartbeat)."""
    if last is None:
        return True
    dt = now - last[0]
    if dt >= max_s:
        return True
    b = band if band is not None else max(abs_, rel * abs(last[1]))
    d = abs(v - last[1])
    return d > 5 * b or (d > b and dt >= min_s)


class Historian:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = self._conn()
        self.db.executescript(SCHEMA)
        self.tag_ids = {r[1]: r[0] for r in self.db.execute('SELECT id, addr FROM tags')}
        self.pending_events = []
        self.pending_trend = []

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        c.execute('PRAGMA synchronous=NORMAL')
        return c

    def reader(self):
        c = sqlite3.connect(f'file:{self.path}?mode=ro', uri=True, timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        return c

    def tag_id(self, addr, name='', kind=''):
        i = self.tag_ids.get(addr)
        if i is None:
            with self.lock:
                cur = self.db.execute('INSERT OR IGNORE INTO tags(addr,name,kind) VALUES(?,?,?)', (addr, name, kind))
                i = cur.lastrowid or self.db.execute('SELECT id FROM tags WHERE addr=?', (addr,)).fetchone()[0]
                self.tag_ids[addr] = i
        return i

    # ---------------------------------------------------------------- buffered writes
    def event(self, ts, addr, v):
        self.pending_events.append((ts, self.tag_id(addr), int(v)))

    def trend(self, ts, addr, v):
        self.pending_trend.append((ts, self.tag_id(addr), float(v)))

    def flush(self):
        with self.lock:
            if self.pending_events:
                self.db.executemany('INSERT INTO events VALUES(?,?,?)', self.pending_events)
                self.pending_events = []
            if self.pending_trend:
                self.db.executemany('INSERT INTO trend VALUES(?,?,?)', self.pending_trend)
                self.pending_trend = []
            self.db.commit()

    def execute(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    # ---------------------------------------------------------------- counters
    def load_counters(self):
        return {k: v for k, v in self.db.execute('SELECT key, value FROM counters')}

    def save_counters(self, d):
        now = time.time()
        with self.lock:
            self.db.executemany('INSERT INTO counters(key,value,updated) VALUES(?,?,?) '
                                'ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated',
                                [(k, v, now) for k, v in d.items()])
            self.db.commit()

    def size_info(self):
        """File size and rows per big table (System page)."""
        out = {'path': self.path, 'mb': 0.0, 'tables': {}}
        for suf in ('', '-wal'):
            try:
                out['mb'] += os.path.getsize(self.path + suf) / 1e6
            except OSError:
                pass
        out['mb'] = round(out['mb'], 1)
        with self.lock:
            for t in ('events', 'trend', 'alarms', 'production', 'pillars', 'states'):
                try:
                    out['tables'][t] = self.db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                except sqlite3.Error:
                    pass
            out['auto_vacuum'] = self.db.execute('PRAGMA auto_vacuum').fetchone()[0]
            fr = self.db.execute('PRAGMA freelist_count').fetchone()[0]
            ps = self.db.execute('PRAGMA page_size').fetchone()[0]
            out['free_mb'] = round(fr * ps / 1e6, 1)
        return out

    def table_mb(self):
        """Space per table and index in MB (dbstat when SQLite has it, else empty)."""
        try:
            with self.lock:
                rows = self.db.execute('SELECT name, SUM(pgsize) FROM dbstat GROUP BY name').fetchall()
        except sqlite3.Error:
            return {}
        idx = {'ev_ts': 'events', 'ev_tag': 'events', 'tr_tag': 'trend', 'al_start': 'alarms', 'al_key': 'alarms',
               'pr_ts': 'production', 'st_start': 'states', 'sp_start': 'stops', 'cyl_idx': 'cyl'}
        out = {}
        for n, b in rows:
            t = idx.get(n, n)
            out[t] = out.get(t, 0) + (b or 0) / 1e6
        return {k: round(v, 1) for k, v in sorted(out.items(), key=lambda x: -x[1]) if v >= 0.05}

    def top_event_tags(self, since, limit=25):
        """Bits writing the most events since `since`: [(addr, name, count)]."""
        with self.lock:
            return self.db.execute('SELECT t.addr, t.name, COUNT(*) c FROM events e JOIN tags t ON t.id = e.tag '
                                   'WHERE e.ts >= ? GROUP BY e.tag ORDER BY c DESC LIMIT ?', (since, limit)).fetchall()

    def kv_get(self, k, default=None):
        r = self.db.execute('SELECT v FROM kv WHERE k=?', (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, k, v):
        self.execute('INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v', (k, json.dumps(v)))

    def purge(self, days_events, days_trend, thin_after_days=7):
        """Delete old rows, thin trends older than thin_after_days to one point per tag and minute (one day at a time,
        so the database is never locked long) and give the freed pages back to the disk."""
        now = time.time()
        with self.lock:
            self.db.execute('DELETE FROM events WHERE ts < ?', (now - days_events * 86400,))
            self.db.execute('DELETE FROM trend WHERE ts < ?', (now - days_trend * 86400,))
            self.db.execute('DELETE FROM cyl WHERE ts < ?', (now - max(days_trend, 180) * 86400,))
            self.db.commit()
        if thin_after_days:
            cut = now - thin_after_days * 86400
            done = float(self.kv_get('trend_thinned_until', 0) or 0)
            if not done:
                r = self.db.execute('SELECT MIN(ts) FROM trend').fetchone()
                done = (r[0] - 1) if r and r[0] else cut
            for _ in range(10):                  # at most 10 days per call (catch-up on an old database)
                if done >= cut:
                    break
                end = min(cut, done + 86400)
                with self.lock:
                    self.db.execute('DELETE FROM trend WHERE ts >= ? AND ts < ? AND rowid NOT IN (SELECT MIN(rowid) FROM '
                                    'trend WHERE ts >= ? AND ts < ? GROUP BY tag, CAST(ts / 60 AS INTEGER))',
                                    (done, end, done, end))
                    self.db.commit()
                done = end
                self.kv_set('trend_thinned_until', done)
        with self.lock:
            try:
                self.db.execute('PRAGMA incremental_vacuum(20000)')     # ~80 MB of free pages per call
                self.db.commit()
            except sqlite3.Error:
                pass
