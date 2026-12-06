"""Notifications: Telegram bot, e-mail (SMTP), generic webhook (Teams/Slack) and WhatsApp (core/whatsapp.py, via Kapso)."""
import base64
import json
import logging
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

log = logging.getLogger('notify')
WHATSAPP = None      # core.whatsapp.WhatsApp, set by brickmon.py when [whatsapp] is configured


class Notifier:
    TELEGRAM_DEFAULT = ['pillar', 'breakdown', 'not_running']

    def __init__(self, cfg):
        from core.outbox import Outbox
        self.cfg = cfg or {}
        from core.notify_settings import TelegramSettings
        self.settings = TelegramSettings(self.cfg.get('settings_path'), self.cfg.get('telegram_alerts', self.TELEGRAM_DEFAULT))
        self.sent = []  # recent log for UI
        self.rate = {}
        self.outbox = Outbox(self.cfg.get('outbox_path') or ':memory:')
        self.wake = threading.Event()
        if self.cfg.get('start_worker', True):
            threading.Thread(target=self._worker, daemon=True, name='notifier').start()

    # routing ------------------------------------------------------------
    @staticmethod
    def category(key, severity):
        k = key or ''
        if k.startswith('KPUSHSET'):
            return 'push_setting'
        if k.startswith(('HDW:', 'HPID:', 'HHZ:', 'HACT:', 'HOC:', 'HFZ:', 'HJP:', 'HBLO:')) or k in ('HFROZEN', 'HPUSH'):
            return 'health'
        if k.startswith('PILLAR'):
            return 'pillar'
        if severity == 'breakdown':
            return 'breakdown'
        if k.startswith('NOTRUN'):
            return 'not_running'
        return severity

    def channels_for(self, kind, key, severity, category=None):
        if kind == 'report':
            chans = list(self.cfg.get('report_channels', ['email', 'telegram']))
            if 'telegram' in chans and not self.settings.enabled(category or 'shift_report'):
                chans.remove('telegram')
            return chans
        chans = list(self.cfg.get('alert_channels', ['telegram', 'email']))
        if severity == 'warning':
            chans = list(self.cfg.get('warning_channels', ['telegram']))
        if 'telegram' not in chans and self.category(key, severity) in ('push_setting', 'health') and \
                self.settings.enabled(self.category(key, severity)):
            chans.append('telegram')
        if 'telegram' in chans and key != 'TEST' and not self.settings.enabled(self.category(key, severity)):
            chans.remove('telegram')
        return chans

    def _enqueue(self, kind, chans, payload):
        tg, em, wh = self.cfg.get('telegram', {}), self.cfg.get('email', {}), self.cfg.get('webhook', {})
        queued = []
        if 'telegram' in chans and tg.get('bot_token'):
            for chat in tg.get('chat_ids', []):
                self.outbox.add(kind, 'telegram', chat, payload)
            if tg.get('chat_ids'):
                queued.append('telegram')
        if 'email' in chans and em.get('smtp_host') and em.get('to'):
            self.outbox.add(kind, 'email', '', payload)
            queued.append('email')
        if 'webhook' in chans and wh.get('url'):
            self.outbox.add(kind, 'webhook', '', payload)
            queued.append('webhook')
        self._log(kind, payload.get('title', ''), queued)
        self.wake.set()

    # public -------------------------------------------------------------
    def alert(self, title, body, severity='critical', key=None):
        from core import i18n
        title, body = i18n.tr(title), i18n.tr_lines(body)
        rl = float(self.cfg.get('repeat_suppress_min', 10)) * 60
        if key:
            last = self.rate.get(key, 0)
            if time.time() - last < rl:
                return
            self.rate[key] = time.time()
        try:
            self._enqueue('alert', self.channels_for('alert', key, severity),
                          {'title': title, 'body': body, 'severity': severity, 'key': key})
        except Exception as e:
            log.warning('outbox: %s', e)
        if WHATSAPP is not None:
            try:
                WHATSAPP.dispatch('alert', title, body, severity, self.cfg.get('machine_id'), self.cfg.get('machine_name', ''), key)
            except Exception as e:
                log.warning('WhatsApp: %s', e)

    def report(self, title, html, text, attachments=None, wa_kind='report'):
        from core import i18n
        title = i18n.tr(title)
        att = [(n, base64.b64encode(d).decode('ascii'), m) for n, d, m in (attachments or [])]
        try:
            self._enqueue('report', self.channels_for('report', None, 'info',
                                                      category='weekly_ai' if wa_kind == 'weekly' else 'shift_report'),
                          {'title': title, 'html': html, 'text': text, 'attachments': att})
        except Exception as e:
            log.warning('outbox: %s', e)
        if WHATSAPP is not None and wa_kind:
            try:
                WHATSAPP.dispatch(wa_kind, title, text, 'info', self.cfg.get('machine_id') if wa_kind == 'report' else None,
                                  self.cfg.get('machine_name', ''))
            except Exception as e:
                log.warning('WhatsApp: %s', e)

    # sending --------------------------------------------------------------
    def _senders(self):
        def tg(chat, p, late):
            pre = late + '\n' if late else ''
            if 'html' in p:
                self._telegram_to(chat, f'{pre}📊 {p["title"]}\n{(p.get("text") or "")[:3500]}')
            else:
                self._telegram_to(chat, f'{pre}{self._icon(p.get("severity"))} {p["title"]}\n{p.get("body", "")}')

        def em(_, p, late):
            pre = late + '\n\n' if late else ''
            if 'html' in p:
                att = [(n, base64.b64decode(d), m) for n, d, m in p.get('attachments', [])]
                self._email(p['title'], pre + (p.get('text') or ''), p.get('html'), att)
            else:
                self._email(f'[{self.cfg.get("site", "Packing line")}] {p["title"]}', pre + p.get('body', ''), None)

        def wh(_, p, late):
            self._webhook({'title': p['title'], 'text': p.get('body') or p.get('text', ''),
                           'severity': p.get('severity', 'info'), 'late': late})
        return {'telegram': tg, 'email': em, 'webhook': wh}

    def flush(self, now=None):
        """Send whatever is due now (the worker calls this; tests call it directly)."""
        return self.outbox.run_once(self._senders(), now, retry_s=float(self.cfg.get('outbox_retry_s', 60)),
                                    alert_max_h=float(self.cfg.get('outbox_alert_max_h', 48)))

    def _worker(self):
        last_purge = 0
        while True:
            self.wake.wait(5)
            self.wake.clear()
            try:
                r = self.flush()
                if r['failed']:
                    self._log('error', f'{r["failed"]} message(s) not sent – will retry ({self.outbox.pending()} waiting)', [])
                if r['expired']:
                    log.warning('outbox: %s alert(s) older than %s h dropped', r['expired'], self.cfg.get('outbox_alert_max_h', 48))
                if time.time() - last_purge > 86400:
                    self.outbox.purge()
                    last_purge = time.time()
            except Exception as e:  # never kill the worker
                log.warning('notification failed: %s', e)

    def _log(self, kind, title, chans):
        self.sent.append({'ts': time.time(), 'kind': kind, 'title': title, 'channels': chans})
        self.sent = self.sent[-200:]

    @staticmethod
    def _icon(sev):
        return {'critical': '🔴', 'warning': '🟠', 'info': '🔵', 'breakdown': '🛠'}.get(sev, '⚪')

    def _telegram(self, text):
        for chat in self.cfg.get('telegram', {}).get('chat_ids', []):
            self._telegram_to(chat, text)

    def _opener(self):
        """[notify] proxy = "http://host:port" when this PC reaches the internet only through a proxy (a Windows service
        does not see the browser's proxy settings)."""
        px = self.cfg.get('proxy')
        if px:
            return urllib.request.build_opener(urllib.request.ProxyHandler({'http': px, 'https': px}))
        return urllib.request.build_opener()

    def _telegram_to(self, chat, text):
        token = self.cfg.get('telegram', {}).get('bot_token')
        if not token:
            raise RuntimeError('Telegram bot_token not set')
        data = urllib.parse.urlencode({'chat_id': chat, 'text': text[:4000]}).encode()
        try:
            self._opener().open(f'https://api.telegram.org/bot{token}/sendMessage', data=data, timeout=15).read()
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read().decode('utf-8', 'replace')).get('description')
            except Exception:
                why = None
            raise RuntimeError(f'Telegram {e.code}: {why or e.reason} (chat {chat})') from None

    def _email(self, subject, text, html=None, attachments=None):
        em = self.cfg.get('email', {})
        if not em.get('smtp_host') or not em.get('to'):
            return
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = em.get('from', em.get('user', 'brickmon@localhost'))
        msg['To'] = ', '.join(em['to'])
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype='html')
        for name, data, mime in (attachments or []):
            maintype, subtype = mime.split('/')
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
        port = int(em.get('smtp_port', 587))
        if port == 465:
            s = smtplib.SMTP_SSL(em['smtp_host'], port, context=ssl.create_default_context(), timeout=30)
        else:
            s = smtplib.SMTP(em['smtp_host'], port, timeout=30)
            if em.get('starttls', True):
                s.starttls(context=ssl.create_default_context())
        if em.get('user'):
            s.login(em['user'], em.get('password', ''))
        s.send_message(msg)
        s.quit()

    def _webhook(self, payload):
        url = self.cfg.get('webhook', {}).get('url')
        if not url:
            return
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
        self._opener().open(req, timeout=15).read()
