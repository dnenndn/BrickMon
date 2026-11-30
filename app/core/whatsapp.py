"""WhatsApp channel through Kapso (official WhatsApp Cloud API partner).

Sends   alarms, pillar alerts, shift reports and the weekly AI analysis to the people listed in [whatsapp] recipients,
        each with his own choice of messages and machines.
Reads   the messages people send to the BrickMon number (polling Kapso every few seconds – no public web address
        needed – or Kapso's webhook if one is set up) and answers commands: status, alarms, pillar, report, mute …;
        anything else goes to the AI assistant when it is switched on.

Cost: WhatsApp only lets a business send free text to someone who wrote to it in the last 24 h ("service window").
Outside the window BrickMon must use an approved template (charged per message by Meta). BrickMon tracks each
person's window and uses free text whenever it is open; a person who sends any message (e.g. "status") at the
start of the shift gets the whole day's alerts as free service messages (1,000 free per month and number).
"""
import hashlib
import hmac
import json
import logging
import queue
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

log = logging.getLogger('whatsapp')

SCHEMA = """
CREATE TABLE IF NOT EXISTS wa_log(id INTEGER PRIMARY KEY, ts REAL, phone TEXT, name TEXT, direction TEXT, kind TEXT,
    mode TEXT, text TEXT, status TEXT, error TEXT, msg_id TEXT);
CREATE INDEX IF NOT EXISTS wa_log_ts ON wa_log(ts);
CREATE TABLE IF NOT EXISTS wa_kv(k TEXT PRIMARY KEY, v TEXT);
"""
WINDOW_S = 23.5 * 3600          # keep a margin on Meta's 24 h service window
ICON = {'critical': '🔴', 'warning': '🟠', 'info': '🔵', 'breakdown': '🛠'}

HELP = ("*BrickMon* – send one of these:\n"
        "• *status* (or *status B3*) – machines, alarms, production, current pillar\n"
        "• *alarms* B2 – active alarms\n"
        "• *pillar* B3 – current pillar: layer and place on the wagon\n"
        "• *report* B2 – this shift so far\n"
        "• *post* – last shift's production, ready to forward to the group (*post now* = this shift so far)\n"
        "• *mute 2h* / *unmute* – pause your alerts\n"
        "• anything else: a question for the AI assistant{ai}")


def digits(p):
    return re.sub(r'\D', '', str(p or ''))


def one_line(s, n=900):
    """Template parameters may not contain new lines, tabs or more than 4 spaces in a row."""
    s = re.sub(r'[\r\n\t]+', ' · ', str(s or ''))
    s = re.sub(r' {4,}', '   ', s).strip(' ·')
    return (s[:n - 1] + '…') if len(s) > n else (s or '-')


class WhatsApp:
    def __init__(self, cfg, var_dir):
        self.full = cfg
        self.cfg = cfg.get('whatsapp', {})
        self.base = self.cfg.get('base_url', 'https://api.kapso.ai/meta/whatsapp/v24.0').rstrip('/')
        self.db = sqlite3.connect(Path(var_dir) / 'whatsapp.db', check_same_thread=False, timeout=30)
        self.db.executescript(SCHEMA)
        self.db.commit()
        self.lock = threading.Lock()
        self.q = queue.Queue()
        self.machines = {}               # id -> machine context (set by brickmon.py)
        self.assistant = None
        self.window = {k[3:]: float(v) for k, v in self.db.execute("SELECT k, v FROM wa_kv WHERE k LIKE 'in:%'")}
        self.muted = {k[5:]: float(v) for k, v in self.db.execute("SELECT k, v FROM wa_kv WHERE k LIKE 'mute:%'")}
        self.seen = set()
        self.started = time.time()
        self.last_poll_error = ''
        self.last_send_error = ''

    # ------------------------------------------------------------------ setup / status
    def enabled(self):
        return bool(self.cfg.get('enabled') and self.cfg.get('api_key') and self.cfg.get('phone_number_id'))

    def recipients(self):
        out = []
        for r in self.cfg.get('recipients', []):
            r = dict(r)
            r['phone'] = digits(r.get('phone'))
            r.setdefault('name', r['phone'])
            r.setdefault('alerts', ['critical', 'pillar', 'report'])
            r.setdefault('machines', ['*'])
            if r['phone']:
                out.append(r)
        return out

    def person(self, phone):
        phone = digits(phone)
        return next((r for r in self.recipients() if r['phone'] == phone), None)

    def window_open(self, phone):
        return time.time() - self.window.get(digits(phone), 0) < WINDOW_S

    def status(self):
        now = time.time()
        rows = self.db.execute('SELECT direction, mode, status, COUNT(*) FROM wa_log WHERE ts>=? GROUP BY direction, mode, status',
                               (now - 30 * 86400,)).fetchall()
        return {'enabled': self.enabled(), 'switched_on': bool(self.cfg.get('enabled')),
                'phone_number_id': self.cfg.get('phone_number_id', ''), 'commands': self.cfg.get('commands', True),
                'recipients': [{'name': r['name'], 'phone': '+' + r['phone'][:-4] + '····' if len(r['phone']) > 6 else r['phone'],
                                'alerts': r['alerts'], 'machines': r['machines'], 'window_open': self.window_open(r['phone']),
                                'window_until': self.window.get(r['phone'], 0) + WINDOW_S if self.window_open(r['phone']) else None,
                                'muted_until': self.muted.get(r['phone']) if self.muted.get(r['phone'], 0) > now else None}
                               for r in self.recipients()],
                'templates': {'alert': self.cfg.get('template_alert', {}), 'report': self.cfg.get('template_report', {})},
                'last_30_days': [{'direction': a, 'mode': b, 'status': c, 'n': n} for a, b, c, n in rows],
                'last_poll_error': self.last_poll_error, 'last_send_error': self.last_send_error,
                'recent': [dict(zip(('ts', 'name', 'direction', 'kind', 'mode', 'status', 'text', 'error'), r)) for r in self.db.execute(
                    'SELECT ts, name, direction, kind, mode, status, substr(text,1,160), error FROM wa_log ORDER BY id DESC LIMIT 25')]}

    def start(self):
        if not self.enabled():
            log.info('WhatsApp channel off ([whatsapp] enabled / api_key / phone_number_id)')
            return
        threading.Thread(target=self._sender, daemon=True, name='wa-send').start()
        threading.Thread(target=self._shift_poster, daemon=True, name='wa-post').start()
        if self.cfg.get('commands', True) and self.cfg.get('poll', True):
            threading.Thread(target=self._poller, daemon=True, name='wa-poll').start()
        log.info('WhatsApp channel on: %d recipient(s)', len(self.recipients()))

    # ------------------------------------------------------------------ Kapso HTTP
    def _http(self, method, path, body=None, params=None):
        url = f'{self.base}/{path.lstrip("/")}'
        if params:
            url += '?' + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            'X-API-Key': self.cfg['api_key'], 'Content-Type': 'application/json', 'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            txt = e.read().decode('utf-8', 'replace')[:500]
            raise RuntimeError(f'HTTP {e.code}: {txt}')

    def _send_now(self, phone, kind, text, template_params=None, name=''):
        """Free text inside the 24 h window, the approved template outside it."""
        pnid = self.cfg['phone_number_id']
        mode = 'text'
        tpl = self.cfg.get('template_report' if kind in ('report', 'weekly', 'group_post') else 'template_alert', {})
        if not self.window_open(phone) and kind != 'reply':     # a reply always answers a message that just came in
            if not tpl.get('name'):
                self._log(phone, name, 'out', kind, 'skipped', text, 'skipped',
                          'service window closed and no template configured – the person must write to the number first')
                return
            mode = 'template'
            body = {'messaging_product': 'whatsapp', 'to': phone, 'type': 'template',
                    'template': {'name': tpl['name'], 'language': {'code': tpl.get('language', 'en')},
                                 'components': [{'type': 'body', 'parameters': [
                                     {'type': 'text', 'text': one_line(p, 900 if i else 120)} for i, p in enumerate(template_params or [text])]}]}}
        else:
            body = {'messaging_product': 'whatsapp', 'to': phone, 'type': 'text',
                    'text': {'body': text[:4000], 'preview_url': False}}
        try:
            r = self._http('POST', f'{pnid}/messages', body)
            mid = ((r.get('messages') or [{}])[0]).get('id', '')
            self._log(phone, name, 'out', kind, mode, text, 'sent', '', mid)
            self.last_send_error = ''
        except Exception as e:
            self.last_send_error = str(e)
            self._log(phone, name, 'out', kind, mode, text, 'error', str(e))
            log.warning('WhatsApp send to %s failed: %s', name or phone, e)

    def _log(self, phone, name, direction, kind, mode, text, status, error='', mid=''):
        with self.lock:
            self.db.execute('INSERT INTO wa_log(ts,phone,name,direction,kind,mode,text,status,error,msg_id) VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (time.time(), phone, name, direction, kind, mode, text[:2000], status, error[:500], mid))
            self.db.execute('DELETE FROM wa_log WHERE ts < ?', (time.time() - 180 * 86400,))
            self.db.commit()

    def _kv(self, k, v):
        with self.lock:
            self.db.execute('INSERT OR REPLACE INTO wa_kv(k, v) VALUES(?, ?)', (k, str(v)))
            self.db.commit()

    def _sender(self):
        while True:
            phone, kind, text, params, name = self.q.get()
            try:
                self._send_now(phone, kind, text, params, name)
            except Exception:
                log.exception('WhatsApp sender')
            time.sleep(0.4)          # stay far below rate limits

    # ------------------------------------------------------------------ outgoing (called by the notifiers / AI)
    def dispatch(self, kind, title, body, severity='critical', machine_id=None, machine_name='', key=None):
        """kind: alert | report | weekly. Alerts are filtered by severity/category per person and by machine."""
        if not self.enabled():
            return
        cat = kind
        if kind == 'alert':
            cat = 'pillar' if (key or '').startswith('PILLAR') else severity
        now = time.time()
        for r in self.recipients():
            if cat not in r['alerts'] and not (kind == 'alert' and 'all' in r['alerts']):
                continue
            if machine_id and not self._wants_machine(r, machine_id):
                continue
            if kind == 'alert' and self.muted.get(r['phone'], 0) > now:
                continue
            if kind == 'alert':
                text = f'{ICON.get(severity, "⚪")} *{machine_name}*\n{title}\n{body}'.strip()
                params = [machine_name or 'BrickMon', f'{title} – {body}']
            else:
                body = body[len(title):].lstrip(' \n:–-') if body.startswith(title) else body
                text = f'📊 *{title}*\n{body}'[:3900]
                params = [title, body]
            self.q.put((r['phone'], kind, text, params, r['name']))

    def _wants_machine(self, r, mid):
        ms = [m.lower() for m in r.get('machines', ['*'])]
        if '*' in ms or mid.lower() in ms:
            return True
        m = self.machines.get(mid)
        return bool(m and (m.get('group') or '').lower() in ms)

    def send_test(self, phone=None):
        rs = [r for r in self.recipients() if not phone or r['phone'] == digits(phone)]
        for r in rs:
            self.q.put((r['phone'], 'test', '✅ BrickMon test message – WhatsApp alerts are working. Send *help* to see what you can ask.',
                        ['BrickMon', 'test message – WhatsApp alerts are working'], r['name']))
        return len(rs)

    # ------------------------------------------------------------------ production post for the WhatsApp group
    def group_text(self, r, which='previous'):
        from . import share
        ms = list(self.machines.values())
        t0, t1, label = share.shifts(ms, which)
        ids = None if '*' in r.get('machines', ['*']) else r['machines']
        return share.production_post(ms, t0, t1, label, ids), label

    def post_to(self, r, which='previous', template_ok=True):
        text, label = self.group_text(r, which)
        msg = text + '\n\n↪️ _Press and hold this message › Forward › choose the production group._'
        if self.window_open(r['phone']) or not template_ok:
            self.q.put((r['phone'], 'reply' if not template_ok else 'group_post', msg, None, r['name']))
        else:   # window closed: template with a short line, the person replies "post" to get the full text (free)
            first = ' · '.join(x.replace('*', '').strip('• ') for x in text.splitlines()[3:6] if x.strip())
            self.q.put((r['phone'], 'group_post', msg, [f'production {label}', first + ' – reply post for the text to forward'], r['name']))

    def _shift_poster(self):
        last = None
        while True:
            time.sleep(30)
            try:
                if not self.machines:
                    continue
                eng = next(iter(self.machines.values()))['engine']
                st = eng.shift['start']
                if last is None:
                    last = st
                    continue
                if st != last:
                    last = st
                    time.sleep(int(self.cfg.get('post_delay_s', 90)))      # let the last production pulses arrive
                    for r in self.recipients():
                        if 'group_post' in r['alerts']:
                            self.post_to(r, 'previous')
            except Exception:
                log.exception('shift production post')

    # ------------------------------------------------------------------ incoming
    def _poller(self):
        st = self.db.execute("SELECT v FROM wa_kv WHERE k='last_in_ts'").fetchone()
        last_ts = float(st[0]) if st else self.started - 3600
        first = True
        while True:
            try:
                r = self._http('GET', f'{self.cfg["phone_number_id"]}/messages',
                               params={'direction': 'inbound', 'limit': int(self.cfg.get('poll_limit', 30))})
                items = r.get('data', []) if isinstance(r, dict) else []
                self.last_poll_error = ''
                for m in sorted(items, key=lambda x: float(x.get('timestamp') or 0)):
                    ts = float(m.get('timestamp') or 0)
                    mid = m.get('id')
                    frm = digits(m.get('from') or (m.get('kapso') or {}).get('phone_number'))
                    if ts and frm:
                        if ts > self.window.get(frm, 0):
                            self.window[frm] = ts
                            self._kv('in:' + frm, ts)
                    if not mid or mid in self.seen:
                        continue
                    self.seen.add(mid)
                    if ts <= last_ts or (first and ts < self.started - 120):
                        continue          # already answered before a restart
                    last_ts = max(last_ts, ts)
                    self._kv('last_in_ts', last_ts)
                    self.handle_incoming(frm, _text_of(m), mid)
                first = False
                if len(self.seen) > 2000:
                    self.seen = set(list(self.seen)[-1000:])
            except Exception as e:
                self.last_poll_error = str(e)
                log.debug('WhatsApp poll: %s', e)
            time.sleep(float(self.cfg.get('poll_seconds', 10)))

    def webhook(self, raw, headers):
        """Kapso webhook (optional, needs a public address e.g. a Cloudflare tunnel)."""
        secret = self.cfg.get('webhook_secret', '')
        if secret:
            sig = headers.get('X-Webhook-Signature', '')
            good = [hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()]
            try:
                good.append(hmac.new(secret.encode(), json.dumps(json.loads(raw)).encode(), hashlib.sha256).hexdigest())
            except ValueError:
                pass
            if not any(hmac.compare_digest(sig, g) for g in good):
                return False
        if headers.get('X-Webhook-Event', 'whatsapp.message.received') != 'whatsapp.message.received':
            return True
        body = json.loads(raw or b'{}')
        for ev in (body.get('data', []) if body.get('batch') else [body]):
            m = ev.get('message', {})
            frm = digits(m.get('from') or (ev.get('conversation') or {}).get('phone_number'))
            mid = m.get('id')
            if not frm or mid in self.seen:
                continue
            self.seen.add(mid)
            self.window[frm] = time.time()          # delivered live: the 24 h window starts now
            self._kv('in:' + frm, self.window[frm])
            threading.Thread(target=self.handle_incoming, args=(frm, _text_of(m), mid), daemon=True).start()
        return True

    def handle_incoming(self, phone, text, mid=''):
        p = self.person(phone)
        self._log(phone, p['name'] if p else '?', 'in', 'command', 'text', text or '', 'received', '', mid or '')
        if not p:
            if self.cfg.get('reply_unknown', False):
                self.q.put((phone, 'reply', 'This number is not registered in BrickMon. Ask the maintenance engineer to add it.', None, '?'))
            return
        if not self.cfg.get('commands', True):
            return
        try:
            reply = self.command(p, (text or '').strip())
        except Exception as e:
            log.exception('WhatsApp command')
            reply = f'Sorry, that failed: {e}'
        if reply:
            for part in _split(reply):
                self.q.put((p['phone'], 'reply', part, None, p['name']))

    # ------------------------------------------------------------------ commands
    def _pick(self, words):
        ms = list(self.machines.values())
        sel = []
        for w in words:
            w = w.lower()
            for m in ms:
                if w in (m['id'].lower(), (m.get('group') or '').lower()) or (len(w) >= 3 and w in m['name'].lower()):
                    if m not in sel:
                        sel.append(m)
        return sel or ms

    def command(self, p, text):
        t = text.lower()
        words = re.findall(r'[\w›-]+', t)
        cmd = words[0] if words else ''
        args = words[1:]
        if cmd in ('help', 'aide', '?', 'menu', 'hi', 'hello', 'salut', 'bonjour') or not text:
            return HELP.format(ai=' (on)' if self.assistant and self.assistant.enabled() else ' (not switched on)')
        if cmd in ('mute', 'pause'):
            m = re.search(r'(\d+)\s*([hm]?)', t)
            secs = (int(m.group(1)) * (60 if m.group(2) == 'm' else 3600)) if m else 2 * 3600
            self.muted[p['phone']] = time.time() + secs
            self._kv('mute:' + p['phone'], self.muted[p['phone']])
            return f'🔕 Alerts paused until {datetime.fromtimestamp(self.muted[p["phone"]]):%H:%M}. Send *unmute* to resume.'
        if cmd in ('unmute', 'resume'):
            self.muted.pop(p['phone'], None)
            self._kv('mute:' + p['phone'], 0)
            return '🔔 Alerts resumed.'
        if cmd in ('status', 'etat', 'état', 's'):
            return '\n\n'.join(self._status(m) for m in self._pick(args))
        if cmd in ('alarms', 'alarm', 'alarmes', 'a'):
            return '\n\n'.join(self._alarms(m) for m in self._pick(args))
        if cmd in ('pillar', 'pile', 'layer', 'couche', 'p'):
            ms = [m for m in self._pick(args) if getattr(m['engine'], 'pillars', None) and m['engine'].pillars.enabled]
            out = [x for x in (self._pillar(m, full=True) for m in ms) if x]
            return '\n\n'.join(out) or 'No pillar tracking on these machines.'
        if cmd in ('post', 'share', 'production', 'prod', 'groupe', 'group'):
            text, _ = self.group_text(p, 'current' if any(a in ('now', 'current', 'maintenant') for a in args) else 'previous')
            return text + '\n\n↪️ _Press and hold this message › Forward › choose the production group._'
        if cmd in ('report', 'rapport', 'shift', 'r'):
            return '\n\n'.join(self._report(m) for m in self._pick(args))
        # free question -> AI assistant
        if self.assistant and self.assistant.enabled() and self.cfg.get('ai_questions', True):
            r = self.assistant.chat('wa-' + p['phone'], text[:2000] + '\n\n(Reply for WhatsApp on a phone: short, no tables, '
                                    'at most 15 lines, plain lists.)', user=p['name'])
            return _md_to_wa(r['answer'])
        return "I didn't understand. " + HELP.format(ai=' (not switched on)')

    def _status(self, m):
        eng = m['engine']
        st = eng.status
        con = '🟢 connected' if st.get('connected') else '🔴 PLC offline'
        act = eng.active_list()
        crit = sum(1 for a in act if a['severity'] == 'critical')
        lines = [f'*{m["name"]}* – {con}' + (f', CPU {st.get("cpu")}' if st.get('cpu') and st.get('cpu') != 'RUN' else '')]
        gs = [f'G{g["n"]} {eng.group_state.get(g["n"], "?")}' for g in eng.groups()]
        if gs:
            lines.append('Groups: ' + ', '.join(gs))
        prod = self._prod(m)
        if prod:
            lines.append(f'This shift ({eng.shift["name"]}): ' + ', '.join(f'{k} {v}' for k, v in prod))
        lines.append(f'Alarms: {len(act)} active ({crit} critical)' + (f' – top: {act[0]["text"][:80]}' if act else ''))
        pl = self._pillar(m)
        if pl:
            lines.append(pl)
        return '\n'.join(lines)

    def _prod(self, m):
        eng = m['engine']
        db = m['hist'].reader()
        try:
            got = {r[0]: r[1] for r in db.execute('SELECT item, SUM(n) FROM production WHERE ts>=? GROUP BY item', (eng.shift['start'],))}
        finally:
            db.close()
        return [(c.get('label', c['key']).split(' (')[0], int(got.get(c['key'], 0))) for c in eng.prod_counters()][:3]

    def _alarms(self, m):
        act = m['engine'].active_list()
        if not act:
            return f'*{m["name"]}*: no active alarms ✅'
        rows = [f'{ICON.get(a["severity"], "⚪")} {a["text"][:90]} ({_dur(time.time() - a["start"])})' for a in act[:12]]
        return f'*{m["name"]}* – {len(act)} active alarm(s):\n' + '\n'.join(rows) + ('\n…' if len(act) > 12 else '')

    def _pillar(self, m, full=False):
        pt = getattr(m['engine'], 'pillars', None)
        cur = pt.current() if pt and m['engine'].snap is not None else None
        if not cur:
            return '' if not full else f'*{m["name"]}*: no pillar tracking'
        s = f'Current {cur["unit"]}: layer {cur.get("layers")}/{cur.get("target") or "?"}'
        w = cur.get('wagon')
        if w and w.get('slots'):
            a = [str(x['slot']) for x in w['slots'] if x['wagon'] == 0]
            b = [str(x['slot']) for x in w['slots'] if x['wagon'] > 0]
            s += ' – pillar ' + ' & '.join(a) + f' of {w["per_wagon"]} on this wagon' if a else ''
            s += (' + pillar ' + ' & '.join(b) + ' of the next wagon') if b else ''
        if cur.get('eta_s'):
            s += f', done in ≈ {_dur(cur["eta_s"])}'
        return (f'*{m["name"]}*\n' + s) if full else s

    def _report(self, m):
        from . import report as R
        eng = m['engine']
        res = R.compute(eng, eng.shift['start'], time.time())
        return R.render_text(res, f'{m["name"]} – {eng.shift["name"]} so far')


# ---------------------------------------------------------------------- helpers
def _text_of(m):
    t = m.get('type')
    if t == 'text':
        return (m.get('text') or {}).get('body', '')
    if t == 'button':
        return (m.get('button') or {}).get('text', '')
    if t == 'interactive':
        i = m.get('interactive') or {}
        return ((i.get('button_reply') or i.get('list_reply') or {}).get('title', ''))
    return (m.get('kapso') or {}).get('content', '') or ''


def _dur(s):
    s = int(s or 0)
    return f'{s // 3600}h{s % 3600 // 60:02d}' if s >= 3600 else f'{s // 60}m{s % 60:02d}s' if s >= 60 else f'{s}s'


def _md_to_wa(md):
    s = re.sub(r'^#{1,6}\s*(.+)$', r'*\1*', md, flags=re.M)
    s = re.sub(r'\*\*(.+?)\*\*', r'*\1*', s)
    s = re.sub(r'^\s*[-*]\s+', '• ', s, flags=re.M)
    s = re.sub(r'`([^`]+)`', r'\1', s)
    return s


def _split(text, n=3800):
    parts = []
    while len(text) > n:
        cut = text.rfind('\n', 0, n)
        cut = cut if cut > n // 2 else n
        parts.append(text[:cut])
        text = text[cut:].lstrip('\n')
    return parts + [text] if text else parts
