"""Outbox: every outgoing Telegram / e-mail / webhook message is stored on disk first and sent when possible.

One row per message × channel × target (Telegram chat), so a failure on one never re-sends the others.
Rows of one channel are sent oldest first; when one fails, the later rows of that channel wait (order kept)
and it is retried after retry_s. Alerts older than alert_max_h are dropped; reports never expire.
"""
import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

SCHEMA = """CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, channel TEXT, target TEXT,
payload TEXT, tries INTEGER DEFAULT 0, next_try REAL DEFAULT 0, sent REAL, status TEXT DEFAULT 'pending', error TEXT);
CREATE INDEX IF NOT EXISTS ob_pending ON outbox(status, channel, id);"""


def late_prefix(created, now):
    if now - created <= 120:
        return ''
    a, b = datetime.fromtimestamp(created), datetime.fromtimestamp(now)
    fa = '%H:%M' if a.date() == b.date() else '%d/%m %H:%M'
    return f'⏳ created {a.strftime(fa)}, sent {b.strftime("%H:%M")}'


class Outbox:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    def add(self, kind, channel, target, payload, ts=None):
        with self.lock:
            cur = self.db.execute('INSERT INTO outbox(ts,kind,channel,target,payload) VALUES(?,?,?,?,?)',
                                  (ts or time.time(), kind, channel, str(target), json.dumps(payload, default=str)))
            self.db.commit()
            return cur.lastrowid

    def pending(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM outbox WHERE status='pending'").fetchone()[0]

    def oldest_pending(self):
        with self.lock:
            r = self.db.execute("SELECT MIN(ts) FROM outbox WHERE status='pending'").fetchone()
        return r[0] if r else None

    def last_error(self):
        with self.lock:
            r = self.db.execute("SELECT channel, error, next_try, tries FROM outbox WHERE status='pending' AND error IS NOT NULL "
                                'ORDER BY id DESC LIMIT 1').fetchone()
        return {'channel': r[0], 'error': r[1], 'next_try': r[2], 'tries': r[3]} if r else None

    def run_once(self, senders, now=None, retry_s=60, alert_max_h=48):
        now = now or time.time()
        res = {'sent': 0, 'failed': 0, 'expired': 0}
        with self.lock:
            self.db.execute("UPDATE outbox SET status='expired' WHERE status='pending' AND kind='alert' AND ts<?",
                            (now - alert_max_h * 3600,))
            res['expired'] = self.db.execute('SELECT changes()').fetchone()[0]
            self.db.commit()
            rows = self.db.execute("SELECT id, ts, channel, target, payload, next_try FROM outbox WHERE status='pending' "
                                   'ORDER BY id').fetchall()
        blocked = set()
        for rid, ts, ch, target, payload, nxt in rows:
            key = (ch, target)
            if key in blocked:
                continue
            send = senders.get(ch)
            if send is None or nxt > now:
                blocked.add(key)        # keep the order: later rows of this channel/chat wait
                continue
            try:
                send(target, json.loads(payload), late_prefix(ts, now))
            except Exception as e:  # noqa: BLE001 - any failure: try again later
                blocked.add(key)
                res['failed'] += 1
                with self.lock:
                    self.db.execute('UPDATE outbox SET tries=tries+1, next_try=?, error=? WHERE id=?',
                                    (now + retry_s, str(e)[:300], rid))
                    self.db.commit()
                continue
            res['sent'] += 1
            with self.lock:
                self.db.execute("UPDATE outbox SET status='sent', sent=? WHERE id=?", (now, rid))
                self.db.commit()
        return res

    def purge(self, now=None, keep_days=14):
        with self.lock:
            self.db.execute("DELETE FROM outbox WHERE status!='pending' AND ts<?", ((now or time.time()) - keep_days * 86400,))
            self.db.commit()
