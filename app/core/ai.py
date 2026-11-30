"""AI assistant (Claude API) for the whole plant.

* Weekly report: reads the insights, production, stops, alarms and pillars of every machine and writes a plain-language
  analysis (what is unused, what to monitor, what to improve, what maintenance should check, questions for the team).
* Chat: answers questions about the machines. The model gets READ-ONLY tools (insights, production, alarms, stops,
  pillars, signal history, PLC program search and logic) – it cannot write to a PLC or change anything.

What is sent to Anthropic: summaries and the tool results it asks for (counts, alarm texts, stop causes, signal names,
pieces of PLC logic). Nothing is sent unless [ai] enabled = true and an API key is set.
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

from . import addr as A
from . import insights as INS

log = logging.getLogger('ai')

DEFAULT_MODEL = 'claude-sonnet-5-5'

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_reports(id INTEGER PRIMARY KEY, ts REAL, start REAL, end REAL, title TEXT, markdown TEXT,
    html TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER);
CREATE TABLE IF NOT EXISTS ai_chat(id INTEGER PRIMARY KEY, ts REAL, session TEXT, user TEXT, question TEXT, answer TEXT,
    tools TEXT, tokens_in INTEGER, tokens_out INTEGER);
CREATE TABLE IF NOT EXISTS ai_kv(k TEXT PRIMARY KEY, v TEXT);
"""

PLANT_CONTEXT = """You are the analysis assistant of BrickMon, the monitoring system of a brick factory.
Machines (each has its own Siemens PLC; BrickMon reads them read-only):
{machines}
Production words: a "pillar" (pile) is a stack of bricks built layer by layer by a gripper on the setting line;
a kiln wagon carries 3 pillars. B2 déchargeur: 1 push = 1 pillar, gripper only (robots out of service).
B3 déchargeur: 1 push = 2 pillars; its PLC counter DB190 adds 1 per 3 pushes (= 6 pillars = 2 wagons).
A B12 pillar has 10 layers. Shifts: {shifts}.
Current local time: {now}.
Rules: base every statement on data you were given or fetched with the tools, and say how long the data covers
(a few days of monitoring is not enough to call something unused). Quote PLC addresses and symbol names exactly.
Never suggest removing safety-related signals or alarms without a check by the responsible engineer; say so when it applies.
You cannot change anything in the plant. Be concise and practical: maintenance people and production managers read this.
Write in {language}."""


def md_to_html(md):
    """Small markdown renderer (headings, lists, bold/italic, code, tables, paragraphs)."""
    out, lst, tbl = [], None, []

    def inline(s):
        s = escape(s)
        s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
        s = re.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', s)
        s = re.sub(r'(?<!\*)\*([^*\s][^*]*)\*(?!\*)', r'<i>\1</i>', s)
        return s

    def flush_list():
        nonlocal lst
        if lst:
            out.append(f'</{lst}>')
            lst = None

    def flush_tbl():
        nonlocal tbl
        if tbl:
            rows = [r for r in tbl if not re.match(r'^\|?\s*:?-{2,}', r)]
            h = ''.join(f'<th>{inline(c.strip())}</th>' for c in rows[0].strip('|').split('|'))
            b = ''.join('<tr>' + ''.join(f'<td>{inline(c.strip())}</td>' for c in r.strip('|').split('|')) + '</tr>' for r in rows[1:])
            out.append(f'<table><tr>{h}</tr>{b}</table>')
            tbl = []
    for line in md.splitlines():
        s = line.rstrip()
        if s.startswith('|'):
            flush_list()
            tbl.append(s)
            continue
        flush_tbl()
        m = re.match(r'^(#{1,4})\s+(.*)', s)
        if m:
            flush_list()
            n = min(4, len(m.group(1)) + 1)
            out.append(f'<h{n}>{inline(m.group(2))}</h{n}>')
            continue
        m = re.match(r'^\s*([-*]|\d+\.)\s+(.*)', s)
        if m:
            kind = 'ol' if m.group(1)[0].isdigit() else 'ul'
            if lst != kind:
                flush_list()
                out.append(f'<{kind}>')
                lst = kind
            out.append(f'<li>{inline(m.group(2))}</li>')
            continue
        flush_list()
        if s.strip():
            out.append(f'<p>{inline(s)}</p>')
    flush_list()
    flush_tbl()
    return '\n'.join(out)


class Assistant:
    def __init__(self, machines, cfg, var_dir):
        self.machines = {m['id']: m for m in machines}
        self.cfg = cfg.get('ai', {})
        self.full_cfg = cfg
        self.path = Path(var_dir) / 'ai.db'
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.db.executescript(SCHEMA)
        self.db.commit()
        self.lock = threading.Lock()
        self.sessions = {}          # session id -> {'messages': [...], 'ts': last use}
        self._client = None
        self.busy = False
        self._next_try = None

    # ------------------------------------------------------------------ setup
    def api_key(self):
        return self.cfg.get('api_key') or os.environ.get('ANTHROPIC_API_KEY', '')

    def enabled(self):
        return bool(self.cfg.get('enabled', False) and self.api_key())

    def status(self):
        st = {'enabled': self.enabled(), 'configured': bool(self.api_key()), 'switched_on': bool(self.cfg.get('enabled', False)),
              'model': self.model(), 'weekly': self.weekly_cfg(), 'busy': self.busy}
        try:
            import anthropic  # noqa
            st['package'] = True
        except ImportError:
            st['package'] = False
        return st

    def model(self):
        return self.cfg.get('model', DEFAULT_MODEL)

    def weekly_cfg(self):
        w = self.cfg.get('weekly_report', {})
        return {'enabled': w.get('enabled', True), 'day': w.get('day', 'monday'), 'time': w.get('time', '07:30'),
                'send': w.get('send', True), 'days': int(w.get('days', 7))}

    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(api_key=self.api_key(), max_retries=3, timeout=180)
        return self._client

    def system_prompt(self):
        ms = '\n'.join(f'- {m["id"]}: {m["name"]} – {m["engine"].M.get("machine", {}).get("description", "")} '
                       f'(PLC {m["engine"].M.get("plc", {}).get("cpu", "")})' for m in self.machines.values())
        sh = self.full_cfg.get('shifts', {})
        shifts = ', '.join(f'{n} from {s}' for n, s in zip(sh.get('names', []), sh.get('starts', []))) or 'see config'
        return PLANT_CONTEXT.format(machines=ms, shifts=shifts, now=datetime.now().strftime('%A %Y-%m-%d %H:%M'),
                                    language=self.cfg.get('language', 'English'))

    # ------------------------------------------------------------------ read-only tools
    def tools(self):
        mid = {'type': 'string', 'description': 'machine id: ' + ', '.join(self.machines)}
        tfrom = {'type': 'string', 'description': 'start, ISO local time (YYYY-MM-DD HH:MM) or hours back like "24h"'}
        tto = {'type': 'string', 'description': 'end, ISO local time; default now'}
        return [
            {'name': 'get_insights', 'description': 'Analysis of the logged data of one machine: unused I/O, outputs never '
             'switched, drives never run, alarms never seen, dead blocks, signals that change just before stops, flickering '
             'sensors, chattering alarms, cylinders getting slower, run time per shift, alarm chains, pillar fill times.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'days': {'type': 'number', 'description': 'period, default 14'}},
                              'required': ['machine']}},
            {'name': 'get_production', 'description': 'Production summary of one machine for a period: counters, availability '
             'per group, MTBF/MTTR, downtime Pareto, top alarms, pillar summary.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'from': tfrom, 'to': tto}, 'required': ['machine', 'from']}},
            {'name': 'get_stops', 'description': 'List of stops of one machine (group, start, duration, cause).',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'from': tfrom, 'to': tto}, 'required': ['machine', 'from']}},
            {'name': 'get_alarms', 'description': 'Alarm occurrences of one machine, optionally filtered by text.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'from': tfrom, 'to': tto,
                                                               'text': {'type': 'string', 'description': 'filter (part of the alarm text)'}},
                              'required': ['machine', 'from']}},
            {'name': 'get_pillars', 'description': 'Pillars built in a period (start, end, layers vs recipe, status, shift change).',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'from': tfrom, 'to': tto}, 'required': ['machine', 'from']}},
            {'name': 'signal_history', 'description': 'Changes of one PLC bit (I/Q/M/DB bit) in a period, and its current value.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'address': {'type': 'string'}, 'from': tfrom, 'to': tto},
                              'required': ['machine', 'address', 'from']}},
            {'name': 'search_program', 'description': 'Search the PLC program of a machine: symbols, comments, blocks, addresses.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'query': {'type': 'string'}}, 'required': ['machine', 'query']}},
            {'name': 'explain_signal', 'description': 'PLC logic that writes an address, with live values and what is blocking it, '
             'traced down to physical inputs.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid, 'address': {'type': 'string'}}, 'required': ['machine', 'address']}},
            {'name': 'get_findings', 'description': 'Static findings from the analysis of the PLC program and hardware of a machine.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid}, 'required': ['machine']}},
            {'name': 'machine_status', 'description': 'Live status: connection, active alarms, group states, current shift production.',
             'input_schema': {'type': 'object', 'properties': {'machine': mid}, 'required': ['machine']}},
        ]

    @staticmethod
    def _ts(v, default):
        if v in (None, ''):
            return default
        if isinstance(v, (int, float)):
            return float(v)
        s = str(v).strip().lower()
        m = re.match(r'^(\d+(?:\.\d+)?)\s*([hd])$', s)
        if m:
            return time.time() - float(m.group(1)) * (3600 if m.group(2) == 'h' else 86400)
        try:
            return datetime.fromisoformat(str(v).strip().replace('T', ' ')).timestamp()
        except ValueError:
            return default

    def run_tool(self, name, a):
        m = self.machines.get(a.get('machine', ''))
        if not m:
            return {'error': f'unknown machine {a.get("machine")}; use one of {list(self.machines)}'}
        eng, hist, model = m['engine'], m['hist'], m['model']
        t1 = self._ts(a.get('to'), time.time())
        t0 = self._ts(a.get('from'), t1 - 86400)
        if name == 'get_insights':
            r = INS.analyse(eng, float(a.get('days') or 14))
            for s in r['sections']:
                s['items'] = s['items'][:25]
            return r
        if name == 'get_production':
            from . import report as R
            res = R.compute(eng, t0, t1)
            keep = ('production', 'counter_defs', 'groups', 'pareto', 'alarms', 'alarm_total', 'alarm_critical', 'cycle',
                    'energy_kwh', 'drives', 'cylinders', 'silent_inputs', 'pm')
            out = {k: res.get(k) for k in keep}
            out['stops_count'] = len(res.get('stops', []))
            pd = res.get('pillars')
            if pd:
                out['pillars'] = {k: pd.get(k) for k in ('unit', 'per_unit', 'counts', 'pillars_complete', 'median_fill_s', 'shifts')}
            return out
        db = hist.reader()
        try:
            if name == 'get_stops':
                rows = db.execute('SELECT grp, start, end, kind, cause_text FROM stops WHERE start>=? AND start<? ORDER BY start DESC LIMIT 150',
                                  (t0, t1)).fetchall()
                return [{'group': r[0], 'start': _iso(r[1]), 'duration_s': round((r[2] or time.time()) - r[1]), 'kind': r[3], 'cause': r[4]}
                        for r in rows]
            if name == 'get_alarms':
                q = 'SELECT key, text, severity, area, start, end FROM alarms WHERE start>=? AND start<?'
                args = [t0, t1]
                if a.get('text'):
                    q += ' AND text LIKE ?'
                    args.append(f'%{a["text"]}%')
                rows = db.execute(q + ' ORDER BY start DESC LIMIT 150', args).fetchall()
                return [{'key': r[0], 'text': r[1], 'severity': r[2], 'area': r[3], 'start': _iso(r[4]),
                         'duration_s': round((r[5] or time.time()) - r[4])} for r in rows]
            if name == 'signal_history':
                ad = A.parse(a.get('address', ''))
                if not ad:
                    return {'error': 'invalid address'}
                tag = db.execute('SELECT id FROM tags WHERE addr=?', (ad.text,)).fetchone()
                rows = db.execute('SELECT ts, v FROM events WHERE tag=? AND ts>=? AND ts<? ORDER BY ts DESC LIMIT 200',
                                  (tag[0], t0, t1)).fetchall() if tag else []
                n = db.execute('SELECT COUNT(*) FROM events WHERE tag=? AND ts>=? AND ts<?', (tag[0], t0, t1)).fetchone()[0] if tag else 0
                return {'address': ad.text, 'symbol': model.sym(ad.text), 'comment': model.comment(ad.text),
                        'current_value': eng.snap.get(ad.text) if eng.snap else None, 'changes_in_period': n,
                        'last_changes': [{'ts': _iso(r[0]), 'v': r[1]} for r in rows[:60]]}
        finally:
            db.close()
        if name == 'get_pillars':
            r = eng.pillars.query(t0, t1)
            if not r:
                return {'error': 'no pillar tracking on this machine'}
            r['items'] = [{k: (_iso(v) if k in ('start', 'end') and v else v) for k, v in p.items() if k != 'layer_ts'} for p in r['items'][-120:]]
            return r
        if name == 'search_program':
            return model.search(a.get('query', ''), limit=40)
        if name == 'explain_signal':
            ad = A.parse(a.get('address', ''))
            if not ad or eng.snap is None:
                return {'error': 'invalid address or no PLC data'}
            try:
                tr = model.trace(ad.text, eng.snap)
                why = model.why(ad.text, eng.snap)
            except Exception as e:
                return {'error': str(e)}
            src = []
            for w in model.writers.get(ad.text, [])[:3]:
                try:
                    src.append({'block': w['block'], 'network': w['net'], 'source': model.network_source(w['block'], w['net'])[:3000]})
                except Exception:
                    pass
            return {'why': _trim(why), 'trace': _trim(tr), 'source': src}
        if name == 'get_findings':
            return eng.M.get('findings', [])
        if name == 'machine_status':
            return {'connected': eng.status.get('connected'), 'cpu': eng.status.get('cpu'), 'shift': eng.shift,
                    'active_alarms': eng.active_list()[:30],
                    'groups': [{'n': g['n'], 'area': g['area'], 'state': eng.group_state.get(g['n'])} for g in eng.groups()]}
        return {'error': f'unknown tool {name}'}

    # ------------------------------------------------------------------ chat
    def chat(self, session, question, user='', max_rounds=10):
        if not self.enabled():
            raise RuntimeError('AI assistant is not configured: set [ai] enabled = true and api_key in config.toml')
        with self.lock:
            s = self.sessions.get(session)
            if not s or time.time() - s['ts'] > 4 * 3600:
                s = {'messages': [], 'ts': time.time()}
                self.sessions[session] = s
            for k in [k for k, v in self.sessions.items() if time.time() - v['ts'] > 8 * 3600]:
                self.sessions.pop(k, None)
        msgs = s['messages']
        n0 = len(msgs)
        msgs.append({'role': 'user', 'content': question})
        try:
            text, used, tin, tout = self._loop(msgs, max_rounds)
        except Exception:
            del msgs[n0:]          # leave the conversation as it was
            raise
        # keep the conversation short: last 24 messages, starting with a question
        while msgs and (len(msgs) > 24 or not (msgs[0]['role'] == 'user' and isinstance(msgs[0]['content'], str))):
            msgs.pop(0)
        s['ts'] = time.time()
        with self.lock:
            self.db.execute('INSERT INTO ai_chat(ts,session,user,question,answer,tools,tokens_in,tokens_out) VALUES(?,?,?,?,?,?,?,?)',
                            (time.time(), session, user, question, text, json.dumps(used), tin, tout))
            self.db.commit()
        return {'answer': text, 'html': md_to_html(text), 'tools': used, 'tokens': {'in': tin, 'out': tout}}

    def _loop(self, msgs, max_rounds):
        used, tin, tout = [], 0, 0
        text = ''
        for _ in range(max_rounds):
            r = self.client().messages.create(model=self.model(), max_tokens=int(self.cfg.get('max_tokens', 4000)),
                                              system=self.system_prompt(), tools=self.tools(), messages=msgs)
            tin += getattr(r.usage, 'input_tokens', 0)
            tout += getattr(r.usage, 'output_tokens', 0)
            content = [_block_dict(b) for b in r.content]
            msgs.append({'role': 'assistant', 'content': content})
            calls = [b for b in content if b['type'] == 'tool_use']
            text = '\n'.join(b['text'] for b in content if b['type'] == 'text').strip()
            if r.stop_reason != 'tool_use' or not calls:
                break
            results = []
            for c in calls:
                used.append({'tool': c['name'], 'input': c['input']})
                try:
                    res = self.run_tool(c['name'], c['input'])
                except Exception as e:
                    log.exception('tool %s', c['name'])
                    res = {'error': str(e)}
                results.append({'type': 'tool_result', 'tool_use_id': c['id'], 'content': _clip(json.dumps(res, default=str, ensure_ascii=False))})
            msgs.append({'role': 'user', 'content': results})
        else:
            # out of rounds while the model still wanted tools: close the open tool calls so the history stays valid
            if msgs[-1]['role'] == 'user' and isinstance(msgs[-1]['content'], list):
                msgs.append({'role': 'assistant', 'content': [{'type': 'text', 'text': text or '(stopped)'}]})
            text = text or 'I needed more steps than allowed for this question – please ask something narrower.'
        return text, used, tin, tout

    # ------------------------------------------------------------------ shift report: breakdown notes
    def breakdown_notes(self, machine, groups):
        """≤3 sentences per cause group, from the facts only (no tools). Returns {group key: text}."""
        prompt = (f'Machine: {machine}. These are the stop causes of one shift with the facts BrickMon recorded (JSON). '
                  'For each cause write at most 3 sentences: the likely technical reasons and what the maintenance team '
                  'should check, most likely first. Use only these facts and general knowledge of brick-plant handling '
                  'machines; say "not enough data" rather than guess. Answer ONLY with a JSON object {key: text} in '
                  f'{self.cfg.get("language", "English")}.\n' + json.dumps(groups, default=str, ensure_ascii=False))
        r = self.client().messages.create(model=self.model(), max_tokens=1500,
                                          messages=[{'role': 'user', 'content': prompt}])
        text = '\n'.join(b.text for b in r.content if getattr(b, 'type', '') == 'text').strip()
        m = re.search(r'\{.*\}', text, re.S)
        out = json.loads(m.group(0)) if m else {}
        return {str(k): str(v) for k, v in out.items() if isinstance(v, (str, int, float))}

    # ------------------------------------------------------------------ weekly report
    def gather(self, days, end=None):
        t1 = end or time.time()
        t0 = t1 - days * 86400
        data = {'period': {'from': _iso(t0), 'to': _iso(t1), 'days': days}, 'machines': {}}
        for mid, m in self.machines.items():
            try:
                ins = INS.analyse(m['engine'], max(days, 14))
                for s in ins['sections']:
                    s['items'] = s['items'][:20]
                prod = self.run_tool('get_production', {'machine': mid, 'from': t0, 'to': t1})
                prod.pop('pm', None)
                data['machines'][mid] = {'name': m['name'], 'insights': ins, 'production': prod,
                                         'findings': [f for f in m['engine'].M.get('findings', []) if f.get('sev') in ('critical', 'warning')][:12]}
            except Exception as e:
                log.exception('gather %s', mid)
                data['machines'][mid] = {'name': m['name'], 'error': str(e)}
        return data

    def weekly_report(self, days=None, send=None, end=None):
        if not self.enabled():
            raise RuntimeError('AI assistant is not configured: set [ai] enabled = true and api_key in config.toml')
        if self.busy:
            raise RuntimeError('a report is already being written')
        self.busy = True
        try:
            w = self.weekly_cfg()
            days = int(days or w['days'])
            data = self.gather(days, end)
            prompt = (f'Here is the data of the last {days} days for every machine (JSON). Write the weekly plant analysis in '
                      'markdown with these sections:\n'
                      '1. **Summary** – 5 lines max: output, availability, the 3 most important points.\n'
                      '2. **Per machine** – production, where time was lost (shift and cause), pillar quality '
                      '(incomplete/abandoned, fill times per shift) where available.\n'
                      '3. **Unused – candidates to remove or check** – I/O, outputs, drives, alarms, blocks; say how many days the '
                      'evidence covers and mark anything safety related as "check with the engineer".\n'
                      '4. **New things to monitor** – signals before stops, flickering sensors, chattering alarms, wear.\n'
                      '5. **Improvements** – concrete actions ranked by expected gain.\n'
                      '6. **Maintenance this week** – a short checklist.\n'
                      '7. **Questions for the team** – what the data cannot answer.\n'
                      'You may call the tools for more detail where it helps. Data:\n' +
                      _clip(json.dumps(data, default=str, ensure_ascii=False), 180000))
            msgs = [{'role': 'user', 'content': prompt}]
            tin = tout = 0
            text = ''
            for _ in range(8):
                r = self.client().messages.create(model=self.model(), max_tokens=int(self.cfg.get('report_max_tokens', 8000)),
                                                  system=self.system_prompt(), tools=self.tools(), messages=msgs)
                tin += getattr(r.usage, 'input_tokens', 0)
                tout += getattr(r.usage, 'output_tokens', 0)
                content = [_block_dict(b) for b in r.content]
                msgs.append({'role': 'assistant', 'content': content})
                text = '\n'.join(b['text'] for b in content if b['type'] == 'text').strip()
                calls = [b for b in content if b['type'] == 'tool_use']
                if r.stop_reason != 'tool_use' or not calls:
                    break
                msgs.append({'role': 'user', 'content': [
                    {'type': 'tool_result', 'tool_use_id': c['id'],
                     'content': _clip(json.dumps(self._safe_tool(c['name'], c['input']), default=str, ensure_ascii=False))} for c in calls]})
            t1 = end or time.time()
            title = f'Plant analysis {datetime.fromtimestamp(t1 - days * 86400):%d %b} – {datetime.fromtimestamp(t1):%d %b %Y}'
            body = md_to_html(text)
            html = (f'<!doctype html><html><head><meta charset="utf-8"><title>{escape(title)}</title><style>{REPORT_CSS}</style></head>'
                    f'<body><h1>{escape(title)}</h1><p class="muted">Written by the AI assistant ({escape(self.model())}) from BrickMon data. '
                    f'Check before acting – especially before removing anything.</p>{body}</body></html>')
            with self.lock:
                cur = self.db.execute('INSERT INTO ai_reports(ts,start,end,title,markdown,html,model,tokens_in,tokens_out) VALUES(?,?,?,?,?,?,?,?,?)',
                                      (t1, t1 - days * 86400, t1, title, text, html, self.model(), tin, tout))
                self.db.commit()
            if send if send is not None else w['send']:
                first = next(iter(self.machines.values()), None)
                if first:
                    first['notifier'].report(title, html, text, [(f'plant_analysis_{datetime.now():%Y%m%d}.html', html.encode('utf-8'), 'text/html')],
                                            wa_kind='weekly')
            return {'id': cur.lastrowid, 'title': title}
        finally:
            self.busy = False

    def _safe_tool(self, name, a):
        try:
            return self.run_tool(name, a)
        except Exception as e:
            return {'error': str(e)}

    def reports(self):
        return [{'id': r[0], 'ts': r[1], 'title': r[2], 'model': r[3]} for r in
                self.db.execute('SELECT id, ts, title, model FROM ai_reports ORDER BY ts DESC LIMIT 60')]

    def report(self, rid):
        r = self.db.execute('SELECT html FROM ai_reports WHERE id=?', (rid,)).fetchone()
        return r[0] if r else None

    def usage(self, days=30):
        t0 = time.time() - days * 86400
        a = self.db.execute('SELECT COUNT(*), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0) FROM ai_chat WHERE ts>=?', (t0,)).fetchone()
        b = self.db.execute('SELECT COUNT(*), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0) FROM ai_reports WHERE ts>=?', (t0,)).fetchone()
        return {'days': days, 'questions': a[0], 'reports': b[0], 'tokens_in': a[1] + b[1], 'tokens_out': a[2] + b[2]}

    # ------------------------------------------------------------------ scheduler
    def weekly_due(self, now):
        """The scheduled time of this week's report if it is past and the report is not written yet, else None."""
        w = self.weekly_cfg()
        days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        hh, mm = map(int, w['time'].split(':'))
        monday = (now - timedelta(days=now.weekday())).replace(hour=hh, minute=mm, second=0, microsecond=0)
        sched = monday + timedelta(days=days.index(w['day'].lower()))
        if now < sched:
            return None
        y, wk, _ = sched.isocalendar()
        if self.db.execute('SELECT 1 FROM ai_kv WHERE k=?', (f'weekly@{y}-W{wk:02d}',)).fetchone():
            return None
        return sched

    def scheduler_tick(self, now):
        w = self.weekly_cfg()
        if not (self.enabled() and w['enabled']):
            return
        sched = self.weekly_due(now)
        if sched is None or (self._next_try and now < self._next_try):
            return
        retry = timedelta(minutes=float(self.cfg.get('weekly_report', {}).get('retry_min', 15)))
        try:
            log.info('writing the weekly AI report for the week ending %s', sched)
            self.weekly_report(end=sched.timestamp())
        except Exception:
            log.exception('weekly AI report – will try again in %s (no internet?)', retry)
            self._next_try = now + retry
            return
        y, wk, _ = sched.isocalendar()
        with self.lock:
            self.db.execute('INSERT OR REPLACE INTO ai_kv(k,v) VALUES(?,?)', (f'weekly@{y}-W{wk:02d}', str(time.time())))
            self.db.commit()
        self._next_try = None

    def scheduler(self):
        while True:
            time.sleep(60)
            try:
                self.scheduler_tick(datetime.now())
            except Exception:
                log.exception('weekly AI report')


REPORT_CSS = """body{font-family:Segoe UI,Arial,sans-serif;color:#1d2433;max-width:980px;margin:20px auto;padding:0 16px;line-height:1.45}
h1{font-size:22px}h2{font-size:17px;margin-top:26px;border-bottom:2px solid #e3e7ef;padding-bottom:4px}h3{font-size:15px}
table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}td,th{padding:5px 8px;border-bottom:1px solid #eceff4;text-align:left}
th{background:#f5f7fb}code{background:#f1f3f7;padding:1px 4px;border-radius:3px}.muted{color:#6b7385}"""


def _iso(ts):
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S') if ts else None


def _clip(s, n=60000):
    return s if len(s) <= n else s[:n] + f'… [cut, {len(s) - n} characters more – ask for a shorter period or a filter]'


def _trim(o, depth=0):
    if depth > 6:
        return '…'
    if isinstance(o, dict):
        return {k: _trim(v, depth + 1) for k, v in list(o.items())[:40]}
    if isinstance(o, list):
        return [_trim(v, depth + 1) for v in o[:25]]
    return o


def _block_dict(b):
    t = getattr(b, 'type', None) or b.get('type')
    if t == 'text':
        return {'type': 'text', 'text': getattr(b, 'text', None) if not isinstance(b, dict) else b['text']}
    if t == 'tool_use':
        g = (lambda k: b[k]) if isinstance(b, dict) else (lambda k: getattr(b, k))
        return {'type': 'tool_use', 'id': g('id'), 'name': g('name'), 'input': g('input')}
    return b.model_dump() if hasattr(b, 'model_dump') else dict(b)
