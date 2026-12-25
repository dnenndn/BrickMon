"""Flask web UI + JSON API."""
import csv
import io
import json
import logging
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, g, jsonify, request, send_from_directory

from core import addr as A
from core import report as R



STATIC = Path(__file__).parent / 'static'


def asset_version():
    """Changes whenever app.js / style.css / the French texts change (their modification times)."""
    import hashlib
    h = hashlib.sha1()
    for f in (STATIC / 'app.js', STATIC / 'style.css', STATIC.parent.parent / 'i18n' / 'fr.json'):
        try:
            st = f.stat()
            h.update(f'{f.name}:{st.st_mtime_ns}:{st.st_size};'.encode())
        except OSError:
            pass
    return h.hexdigest()[:10]


def index_page():
    """index.html with ?v=<version> on the script and style sheet, so a browser or a proxy (Cloudflare, nginx…) in
    front of BrickMon fetches the new files after an update instead of keeping old ones."""
    v = asset_version()
    html = (STATIC / 'index.html').read_text(encoding='utf-8')
    html = html.replace('/static/app.js"', f'/static/app.js?v={v}"').replace('/static/style.css"', f'/static/style.css?v={v}"')
    r = Response(html, mimetype='text/html')
    r.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return r


SLOW = deque(maxlen=200)      # requests that took longer than SLOW_S (shown on the System page)
SLOW_S = 1.0


def start_timer():
    g.t0 = time.perf_counter()


def no_cache_api(resp):
    """API answers are live data: never stored by a browser or a proxy. Slow requests are remembered."""
    if request.path.startswith(('/api/', '/m/')) and '/static/' not in request.path:
        resp.headers['Cache-Control'] = 'no-store'
    t0 = getattr(g, 't0', None)
    if t0 is not None:
        dt = time.perf_counter() - t0
        if dt >= SLOW_S and not request.path.startswith('/static/'):
            path = (request.script_root or '') + request.path
            q = request.query_string.decode(errors='replace')
            SLOW.append({'ts': time.time(), 'path': path + (f'?{q}' if q else ''), 's': round(dt, 2),
                         'kb': round((resp.calculate_content_length() or 0) / 1024)})
            logging.getLogger('web').warning('slow request %.1f s: %s', dt, path)
    return resp

def create_app(ctx):
    eng = ctx['engine']
    model = ctx['model']
    hist = ctx['hist']
    plc = ctx['plc']
    force = ctx['force']
    cfg = ctx['cfg']
    static = Path(__file__).parent / 'static'
    app = Flask(__name__, static_folder=str(static), static_url_path='/static')
    app.before_request(start_timer)
    app.after_request(no_cache_api)

    # ------------------------------------------------------------ helpers
    def role_of(pin):
        pins = cfg.get('security', {}).get('pins', {})
        for role in ('engineer', 'maintenance', 'operator'):
            if pin and str(pins.get(role, '')) == str(pin):
                return role
        return None

    def need(role):
        order = {'operator': 1, 'maintenance': 2, 'engineer': 3}
        pin = request.headers.get('X-Pin') or (request.get_json(silent=True) or {}).get('pin')
        r = role_of(pin)
        if not r or order[r] < order[role]:
            return None
        return r

    def user():
        return (request.headers.get('X-User') or 'unknown')[:40]

    def tsarg(name, default):
        v = request.args.get(name)
        if not v:
            return default
        try:
            return float(v)
        except ValueError:
            return datetime.fromisoformat(v).timestamp()

    def snap_with(addrs):
        """Latest snapshot, plus one-off reads for addresses not in the cyclic plan."""
        s = eng.snap
        if s is None:
            return None
        missing = [x for x in addrs if s.get(x) is None and A.parse(x) and not (A.parse(x).area == 'DB' and A.parse(x).db is None)]
        if missing:
            extra = plc.read_addresses(missing[:80])
            for k, v in extra.areas.items():
                buf, valid = v
                for i in range(len(buf)):
                    if valid[i]:
                        s.put(k[0], k[1], i, buf[i:i + 1])
        return s

    def leaves(e, out):
        if not isinstance(e, dict):
            return
        if e.get('t') in ('bit', 'val'):
            out.add(e['a'])
        if e.get('t') == 'cmp':
            for x in (e['l'], e['r']):
                for m in re.findall(r'(?:DB\d+\.DB[XBWD]\d+(?:\.\d)?|[IQM][BWD]?\d+(?:\.\d)?|T\d+)', str(x)):
                    out.add(m)
        for c in e.get('c', []):
            leaves(c, out)
        if isinstance(e.get('e'), dict):
            leaves(e['e'], out)

    # ------------------------------------------------------------ pages
    @app.route('/favicon.ico')
    def favicon():
        return Response(status=204)

    @app.route('/')
    def index():
        return index_page()

    # ------------------------------------------------------------ status / overview
    @app.route('/api/status')
    def status():
        st = dict(eng.status)
        st.update({'shift': eng.shift, 'plc_ip': plc.ip, 'plc_error': plc.last_error, 'stats': plc.stats,
                   'force_installed': force.installed, 'site': cfg.get('site', {}).get('name', 'Brick packing line'),
                   'read_plan': eng.plan.summary(), 'active_alarms': len(eng.active), 'now': time.time(),
                   'greek_lost': model.base['source']['greek_lost'], 'energy_valid': eng.energy_valid})
        # areas the CPU refuses (wrong station behind a gateway, DB missing…): connected but no data
        bad = dict(getattr(eng.plan, 'bad', None) or {})
        now = time.time()
        ref = [f'{a}{d if d is not None else ""}.{st0}' for (a, d, st0), t in bad.items() if now - t < 300]
        st['refused'] = {'n': len(ref), 'of': len(getattr(eng.plan, 'items', []) or []), 'areas': ref[:12]}
        return jsonify(st)

    def key_values():
        cur = eng.analog_ring[-1][1] if eng.analog_ring else {}
        return [dict(k, value=cur.get(k['key'])) for k in (eng.M.get('key_values') or [])]

    @app.route('/api/overview')
    def overview():
        s = eng.snap
        sh = eng.shift
        db = hist.reader()
        prod = {r[0]: r[1] for r in db.execute('SELECT item, SUM(n) FROM production WHERE ts>=? GROUP BY item', (sh['start'],))}
        last = {r[0]: r[1] for r in db.execute('SELECT item, MAX(ts) FROM production GROUP BY item')}
        hourly = [dict(r) for r in db.execute(
            "SELECT CAST((ts-?)/3600 AS INT) h, item, SUM(n) n FROM production WHERE ts>=? GROUP BY h, item", (sh['start'], sh['start']))]
        db.close()
        groups = []
        for g in eng.groups():
            groups.append({'n': g['n'], 'area': g['area'], 'state': eng.group_state.get(g['n'], 'UNKNOWN'),
                           'since': eng.group_state_since.get(g['n']), 'line': g.get('line'), 'auto_run': g['auto_run'],
                           'prod_key': g.get('prod_key')})
        P = eng.M['production']
        fmt = P.get('formats', {})
        plc_list = []
        if s:
            for c in P.get('plc_counters', []):
                v = s.get_real(c['addr']) if c.get('real') else s.get(c['addr'])
                if isinstance(v, float):
                    v = round(v, 2) if v == v else None
                plc_list.append({'label': c['label'], 'addr': c['addr'], 'value': v,
                                 'text': fmt.get(str(v)) if (c.get('format') or c['addr'] == P.get('recipe_addr')) else None})
        counters = [{'key': c['key'], 'label': c.get('label', c['key']), 'line': c.get('line'), 'unit': c.get('unit', ''),
                     'primary': c['key'] in P.get('primary', []), 'hidden': c.get('hidden', False),
                     'compare': c.get('compare'),
                     'format': fmt.get(str(s.get(c['recipe']))) if s and c.get('recipe') else None}
                    for c in eng.prod_counters()]
        robots = []
        for r in eng.M['robots']:
            robots.append({'n': r['n'], 'name': r['name'], 'active': r.get('active', True),
                           **({k: s.get(r[k]) if r.get(k) else None for k in ('fault', 'running', 'paused', 'held', 'ready', 'not_ready')} if s else {}),
                           'dp_missing': s.get(r['dp_missing_bit']) if s and r.get('dp_missing_bit') else None})
        st_ = eng.M.get('scan_time', {})
        energy = {k: v for k, v in (eng.analog_ring[-1][1].items() if eng.analog_ring else []) if k.startswith('energy.')}
        pillar = eng.pillars.current(s) if s else None
        try:
            wsplit = eng.pillars.wagons(sh['start'], time.time())
        except Exception:
            wsplit = None
        return jsonify({'shift': sh, 'production': prod, 'wagons_split': wsplit, 'thirds': R.thirds(eng.prod_counters(), prod), 'last_item_ts': last, 'hourly': hourly, 'groups': groups, 'pillar': pillar,
                        'plc_list': plc_list, 'counters': counters, 'kpi_label': P.get('kpi_label', 'Production'),
                        'primary': P.get('primary', []), 'machine': eng.M.get('machine', {}),
                        'robots': robots, 'alarms': eng.active_list()[:40],
                        'scan': {'last': s.get(st_['last']) if s and st_.get('last') else None,
                                 'max': s.get(st_['max']) if s and st_.get('max') else None},
                        'key_values': key_values(),
                        'has_energy': bool(eng.M.get('energy')), 'energy_hidden': eng.energy_hidden,
                        'energy': energy, 'energy_kwh_total': round(eng.counters.get('energy.kWh', 0), 1)})

    # ------------------------------------------------------------ alarms
    @app.route('/api/alarms/active')
    def alarms_active():
        return jsonify(eng.active_list())

    @app.route('/api/alarms/history')
    def alarms_hist():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 86400)
        q = (request.args.get('q') or '').lower()
        sev = request.args.get('severity')
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT * FROM alarms WHERE start>=? AND start<? ORDER BY start DESC LIMIT 5000', (t0, t1))]
        db.close()
        if q:
            rows = [r for r in rows if q in (r['text'] or '').lower() or q in (r['key'] or '').lower() or q in (r['area'] or '').lower()]
        if sev:
            rows = [r for r in rows if r['severity'] == sev]
        if request.args.get('format') == 'csv':
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(['start', 'end', 'duration_s', 'key', 'severity', 'area', 'text', 'ack_by'])
            for r in rows:
                w.writerow([datetime.fromtimestamp(r['start']).isoformat(sep=' ', timespec='seconds'),
                            datetime.fromtimestamp(r['end']).isoformat(sep=' ', timespec='seconds') if r['end'] else '',
                            round((r['end'] or time.time()) - r['start']), r['key'], r['severity'], r['area'], r['text'], r['ack_by'] or ''])
            return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename=alarms.csv'})
        return jsonify(rows)

    @app.route('/api/alarms/stats')
    def alarms_stats():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 7 * 86400)
        db = hist.reader()
        rows = [dict(r) for r in db.execute(
            'SELECT key, text, severity, area, COUNT(*) n, SUM(COALESCE(end, ?) - start) dur FROM alarms '
            'WHERE start>=? AND start<? GROUP BY key ORDER BY n DESC LIMIT 50', (time.time(), t0, t1))]
        db.close()
        return jsonify(rows)

    @app.route('/api/alarms/ack', methods=['POST'])
    def alarms_ack():
        if not need('operator'):
            return jsonify({'error': 'PIN required (operator)'}), 403
        ids = (request.get_json() or {}).get('ids', [])
        eng.ack(ids, user())
        return jsonify({'ok': True})

    @app.route('/api/alarms/catalog')
    def alarm_catalog():
        out = []
        for k, d in eng.alarm_defs.items():
            out.append({'key': k, 'text': d.text, 'severity': d.severity, 'area': d.area, 'addr': d.addr, 'source': d.source,
                        'hint': d.hint, 'notify': d.notify})
        return jsonify(out)

    @app.route('/api/kiln')
    def kiln_current():
        if getattr(eng, 'kiln', None) is None:
            return jsonify({'ok': False, 'error': 'not a kiln'}), 404
        return jsonify(eng.kiln.current())

    @app.route('/api/kiln/summary')
    def kiln_summary():
        if getattr(eng, 'kiln', None) is None:
            return jsonify({'ok': False, 'error': 'not a kiln'}), 404
        t1 = float(request.args.get('to') or time.time())
        t0 = float(request.args.get('from') or eng.shift['start'])
        return jsonify(eng.kiln.summary(t0, t1))

    @app.route('/api/diag/export')
    def diag_export():
        """Small zip for checking production counts away from the plant: production rows, pillars, counters and
        shift snapshots, and only the bit changes / trend points of the production-related signals."""
        import csv
        import io as _io
        import re as _re
        import zipfile
        days = min(31.0, float(request.args.get('days') or 3))
        t1 = time.time()
        t0 = t1 - days * 86400
        M = eng.M
        addrs = set()
        for c in (M.get('production') or {}).get('counters', []):
            addrs.add(c.get('addr'))
        for c in (M.get('production') or {}).get('plc_counters', []):
            addrs.add(c.get('addr'))
        P = M.get('pillars') or {}
        addrs |= {P.get('layers'), P.get('target'), P.get('done'), (P.get('wagon_code') or {}).get('addr')}
        for g in M.get('groups', []):
            addrs |= {g.get('auto_run'), g.get('manual_run'), g.get('lamp')}
        rx = _re.compile(r'push|spint|wagon|vagon|carr|forno|kiln|pile|pillar|couche|layer|strato|piano', _re.I)
        for ad, sv in model.symbols.items():
            if rx.search((sv.get('name') or '') + ' ' + (sv.get('comment') or '')):
                addrs.add(ad)
        addrs |= {w.get('addr') for w in P.get('wagon_sensors') or []}           # car sensor study
        addrs |= set(eng._push_cfg().get('bits') or [])
        addrs -= set((eng.cfg.get('diag') or {}).get('export_skip') or [])
        addrs |= set((M.get('trend_points') or {}).keys())        # analog values are stored under their name
        addrs |= {a.strip() for a in (request.args.get('addr') or '').split(',') if a.strip()}
        addrs.discard(None)
        db = hist.reader()
        tags = {r['id']: r['addr'] for r in db.execute('SELECT id, addr FROM tags')}
        ids = [i for i, a in tags.items() if a in addrs or any(a.endswith('.' + x) or a == x for x in addrs)]

        def table(sql, args, head):
            buf = _io.StringIO()
            w = csv.writer(buf)
            w.writerow(head)
            for r in db.execute(sql, args):
                w.writerow([tags.get(v, v) if k == 'tag' else v for k, v in zip(r.keys(), tuple(r))])
            return buf.getvalue()
        z = _io.BytesIO()
        with zipfile.ZipFile(z, 'w', zipfile.ZIP_DEFLATED) as zf:
            q = ','.join('?' * len(ids)) or 'NULL'
            zf.writestr('events.csv', table(f'SELECT ts, tag, v FROM events WHERE ts>=? AND tag IN ({q}) ORDER BY ts',
                                            (t0, *ids), ['ts', 'addr', 'value']))
            zf.writestr('trend.csv', table(f'SELECT ts, tag, v FROM trend WHERE ts>=? AND tag IN ({q}) ORDER BY ts',
                                           (t0, *ids), ['ts', 'addr', 'value']))
            zf.writestr('production.csv', table('SELECT * FROM production WHERE ts>=? ORDER BY ts', (t0,),
                                                ['ts', 'line', 'item', 'n', 'format', 'cycle_s']))
            try:
                zf.writestr('pillars.csv', table('SELECT * FROM pillars WHERE end>=? OR end IS NULL ORDER BY id', (t0,),
                                                 [d[1] for d in db.execute('PRAGMA table_info(pillars)')]))
            except Exception:
                zf.writestr('pillars.csv', 'no pillar table\n')
            zf.writestr('counters.csv', table('SELECT * FROM counters ORDER BY key', (), ['key', 'value', 'updated']))
            zf.writestr('shift_snapshots.csv', table("SELECT k, v FROM kv WHERE k LIKE 'cnt@%' OR k LIKE 'pillars%' "
                                                     "OR k LIKE 'wagon%' ORDER BY k", (), ['key', 'value']))
            zf.writestr('stops.csv', table('SELECT * FROM stops WHERE start>=? ORDER BY start', (t0,),
                                           [d[1] for d in db.execute('PRAGMA table_info(stops)')]))
            # PROFIBUS drive drop-outs: the drive's last values before each one and the time since the push
            buf = _io.StringIO()
            w = csv.writer(buf)
            dcols = ['tag', 'age_s', 'sw', 'running', 'fault', 'ready', 'warning', 'bus', 'speed_hz', 'speed_pct',
                     'current', 'cmd_fwd', 'cmd_rev', 'run_bit', 'source']
            w.writerow(['start', 'end', 'key', 'push_age_s', 'others'] + dcols)
            for r in db.execute("SELECT key, start, end, details FROM alarms WHERE key LIKE 'DP%M' AND start>=? "
                                "ORDER BY start", (t0,)):
                try:
                    det = json.loads(r['details'] or '{}')
                except ValueError:
                    det = {}
                dv = det.get('drive') or {}
                w.writerow([r['start'], r['end'], r['key'], det.get('push_age_s'), ' '.join(det.get('others') or [])]
                           + [dv.get(c) for c in dcols])
            zf.writestr('dp_drops.csv', buf.getvalue())
            zf.writestr('alarms.csv', table('SELECT key, source, no, text, severity, area, start, end FROM alarms '
                                            'WHERE start>=? OR end IS NULL ORDER BY start', (t0,),
                                            ['key', 'source', 'no', 'text', 'severity', 'area', 'start', 'end']))
            have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for tb in ('kiln_push', 'kiln_door', 'kiln_stats', 'dryer_stats', 'health_stats'):   # tracker records
                if tb in have:
                    zf.writestr(f'{tb}.csv', table(f'SELECT * FROM {tb} WHERE ts>=? ORDER BY ts', (t0,),
                                                   [d[1] for d in db.execute(f'PRAGMA table_info({tb})')]))
            zf.writestr('about.txt', f'BrickMon diagnostic export – machine {ctx["id"]} ({ctx.get("name", "")})\n'
                                     f'from {datetime.fromtimestamp(t0):%Y-%m-%d %H:%M} to {datetime.fromtimestamp(t1):%Y-%m-%d %H:%M}\n'
                                     f'shift starts: {eng.shift_starts()}\n'
                                     f'signals: {", ".join(sorted(a for a in addrs))}\n'
                                     'ts = Unix time (seconds). Only production-related signals are included.\n')
        db.close()
        return Response(z.getvalue(), mimetype='application/zip', headers={
            'Content-Disposition': f'attachment; filename=brickmon_{ctx["id"]}_diag_{datetime.now():%Y%m%d_%H%M}.zip'})

    @app.route('/api/db/top')
    def db_top():
        """Which signals fill the database (rows in the last N hours)."""
        h = min(168.0, float(request.args.get('hours') or 24))
        t0 = time.time() - h * 3600
        db = hist.reader()
        tags = {r['id']: (r['addr'], r['name']) for r in db.execute('SELECT id, addr, name FROM tags')}
        out = {}
        for tbl in ('events', 'trend'):
            rows = db.execute(f'SELECT tag, COUNT(*) n FROM {tbl} WHERE ts>=? GROUP BY tag ORDER BY n DESC LIMIT 15',
                              (t0,)).fetchall()
            out[tbl] = [{'addr': tags.get(r['tag'], (str(r['tag']), ''))[0],
                         'name': tags.get(r['tag'], ('', ''))[1] or (model.symbols.get(tags.get(r['tag'], ('',))[0]) or {}).get('name', ''),
                         'rows': r['n'], 'per_min': round(r['n'] / (h * 60), 1)} for r in rows]
        db.close()
        return jsonify(dict(out, hours=h))

    @app.route('/api/db/size')
    def db_size():
        return jsonify(hist.size_info())

    @app.route('/api/health')
    def health_current():
        if getattr(eng, 'health', None) is None:
            return jsonify({'ok': False, 'error': 'no equipment health watch on this machine'}), 404
        t1 = float(request.args.get('to') or time.time())
        t0 = float(request.args.get('from') or eng.shift['start'])
        return jsonify(dict(eng.health.current(), ok=True, period=eng.health.summary(t0, t1)))

    @app.route('/api/dryer')
    def dryer_current():
        if getattr(eng, 'dryer', None) is None:
            return jsonify({'ok': False, 'error': 'not a dryer'}), 404
        return jsonify(eng.dryer.current())

    @app.route('/api/dryer/summary')
    def dryer_summary():
        if getattr(eng, 'dryer', None) is None:
            return jsonify({'ok': False, 'error': 'not a dryer'}), 404
        t1 = float(request.args.get('to') or time.time())
        t0 = float(request.args.get('from') or eng.shift['start'])
        return jsonify(eng.dryer.summary(t0, t1))

    @app.route('/api/stops/<int:sid>/explain')
    def stop_explain(sid):
        db = hist.reader()
        st = db.execute('SELECT start, end, cause_key FROM stops WHERE id=?', (sid,)).fetchone()
        if not st:
            return jsonify({'error': 'no such stop'}), 404
        r = db.execute('SELECT data FROM breakdowns WHERE stop_id=?', (sid,)).fetchone()
        data = json.loads(r[0]) if r and r[0] else None
        if data is None or (st[1] is None) or 'lasted' not in data.get('text', ''):
            data = eng.explain_stop(sid, time.time()) or data or {}
        inc = None
        if st[2]:
            ir = db.execute('SELECT id FROM incidents WHERE alarm_key=? AND ts BETWEEN ? AND ? ORDER BY ts LIMIT 1',
                            (st[2], st[0] - 20, st[0] + 20)).fetchone()
            inc = ir[0] if ir else None
        return jsonify(dict(data, incident=inc))

    @app.route('/api/incident/<int:iid>')
    def incident(iid):
        db = hist.reader()
        r = db.execute('SELECT * FROM incidents WHERE id=?', (iid,)).fetchone()
        db.close()
        if not r:
            return jsonify({'error': 'not found'}), 404
        return Response(r['data'], mimetype='application/json')

    @app.route('/api/incidents')
    def incidents():
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT id, ts, alarm_key, title FROM incidents ORDER BY ts DESC LIMIT 300')]
        db.close()
        return jsonify(rows)

    # ------------------------------------------------------------ production / reports
    @app.route('/api/report')
    def report_json():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', eng.shift['start'])
        return jsonify(R.compute(eng, t0, t1, breakdowns=False))

    @app.route('/report')
    def report_html():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', eng.shift['start'])
        res = R.compute(eng, t0, t1)
        title = f'Report {datetime.fromtimestamp(t0):%Y-%m-%d %H:%M} – {datetime.fromtimestamp(t1):%H:%M}'
        return Response(R.render_html(res, title, cfg.get('site', {}).get('name', '')), mimetype='text/html')

    @app.route('/api/reports')
    def reports():
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT id, start, end, label, summary FROM reports ORDER BY start DESC LIMIT 400')]
        db.close()
        return jsonify(rows)

    @app.route('/reports/<int:rid>')
    def report_stored(rid):
        db = hist.reader()
        r = db.execute('SELECT html FROM reports WHERE id=?', (rid,)).fetchone()
        db.close()
        return Response(r['html'] if r else 'not found', mimetype='text/html')

    @app.route('/api/reports/send-now', methods=['POST'])
    def report_now():
        if not need('maintenance'):
            return jsonify({'error': 'PIN required (maintenance)'}), 403
        ctx['make_report'](dict(eng.shift, end=time.time(), label='On demand ' + datetime.now().strftime('%Y-%m-%d %H:%M')))
        return jsonify({'ok': True})

    @app.route('/api/production/cycles')
    def production_cycles():
        """Every count of a PLC production counter with the time since the previous count (COSMEC: a kiln-car stack
        unloaded by zone 1, a pack-gripper cycle) and its position in the car (1..3) when the counter is per car."""
        key = request.args.get('key', '')
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', eng.shift['start'])
        c = next((x for x in eng.prod_counters() if x['key'] == key), None)
        if not c:
            return jsonify({'error': 'unknown counter'}), 404
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT ts, n, cycle_s FROM production WHERE item=? AND ts>=? AND ts<? ORDER BY ts',
                                            (key, t0, t1))]
        per = int(c.get('per_group') or 0)
        done = set()
        if per:
            whole = next((x['key'] for x in eng.prod_counters() if x.get('thirds_of') == key), None)
            done = {round(r[0]) for r in db.execute('SELECT ts FROM production WHERE item=? AND ts>=? AND ts<?',
                                                     (whole, t0, t1))} if whole else set()
        db.close()
        if per:        # position in the car: the stack counted together with a car is the last one (per)
            nxt = None
            for r in reversed(rows):
                if round(r['ts']) in done or round(r['ts']) - 1 in done or round(r['ts']) + 1 in done:
                    nxt = per
                elif nxt is not None:
                    nxt = nxt - 1 if nxt > 1 else None
                r['pos'] = nxt
            last = None
            for r in rows:          # stacks after the last finished car: count on from the previous one
                if r['pos'] is None:
                    r['pos'] = (last % per) + 1 if last else None
                last = r['pos']
        cs = sorted(r['cycle_s'] for r in rows if r['cycle_s'])
        return jsonify({'key': key, 'label': c.get('cycle_chart') or c.get('label'), 'per': per or None, 'items': rows,
                        'median_s': cs[len(cs) // 2] if cs else None})

    @app.route('/api/production/series')
    def production_series():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 86400)
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT ts, line, item, n, format, cycle_s FROM production WHERE ts>=? AND ts<? ORDER BY ts', (t0, t1))]
        st = [dict(r) for r in db.execute('SELECT * FROM states WHERE end>? AND start<? ORDER BY start', (t0, t1))]
        stops = [dict(r) for r in db.execute('SELECT * FROM stops WHERE start>=? AND start<? ORDER BY start', (t0, t1))]
        db.close()
        now = time.time()
        for g, s0 in eng.group_state.items():
            since = eng.group_state_since.get(g)
            if since:
                st.append({'start': since, 'end': now, 'grp': g, 'state': s0})
        return jsonify({'items': rows, 'states': st, 'stops': stops})

    @app.route('/api/notify/telegram-settings', methods=['GET', 'POST'])
    def telegram_settings():
        n = ctx['notifier']
        if request.method == 'POST':
            if not need('maintenance'):
                return jsonify({'error': 'PIN required (maintenance)'}), 403
            ch = request.get_json(silent=True) or {}
            before = n.settings.load()
            after = n.settings.save(ch)
            diff = {k: after[k] for k in after if after[k] != before.get(k)}
            if diff:
                hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user(), 'telegram settings',
                             json.dumps({k: before.get(k) for k in diff}), json.dumps(diff), 'all machines'))
                hist.flush()
        return jsonify({'categories': n.settings.listing()})

    @app.route('/api/kiln/push-position', methods=['POST'])
    def kiln_push_position():
        if not need('operator'):
            return jsonify({'error': 'PIN required (operator)'}), 403
        if getattr(eng, 'kiln', None) is None:
            return jsonify({'error': 'not a kiln'}), 404
        try:
            eng.kiln.set_push_position(int((request.get_json(silent=True) or {}).get('last_push', 0)), user())
        except (ValueError, TypeError) as e:
            return jsonify({'error': str(e)}), 400
        return jsonify({'ok': True, 'position': eng.kiln.push_position()})

    @app.route('/api/pillars/wagon-position', methods=['POST'])
    def pillar_wagon_position():
        if not need('operator'):
            return jsonify({'error': 'PIN required (operator)'}), 403
        try:
            eng.pillars.set_wagon_position(int((request.get_json(silent=True) or {}).get('slot', 0)), user())
        except (ValueError, TypeError) as e:
            return jsonify({'error': str(e)}), 400
        return jsonify({'ok': True, 'current': eng.pillars.current()})

    @app.route('/api/pillars/wagon-sensor')
    def pillar_wagon_sensor():
        if not getattr(eng, 'pillars', None) or not eng.pillars.enabled:
            return jsonify({'enabled': False})
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 2 * 86400)
        return jsonify(eng.pillars.ws.study(t0, t1))

    @app.route('/api/movements/confirm', methods=['POST'])
    def movement_confirm():
        if not need('engineer'):
            return jsonify({'error': 'PIN required (engineer)'}), 403
        from core.movements import load_learned, save_learned
        b = request.get_json(silent=True) or {}
        q, i = A.parse(b.get('valve', '')), A.parse(b.get('sensor', ''))
        if not q or not i or q.area != 'Q' or i.area != 'I':
            return jsonify({'error': 'valve must be an output (Q) and sensor an input (I)'}), 400
        items = [m for m in load_learned(cfg['var_dir'], ctx['id']) if (m.get('Q_UP') or {}).get('addr') != q.text]
        ignore = b.get('action') == 'ignore'
        p90 = float(b.get('p90_s') or 2.0)
        nm = (b.get('name') or f'{model.sym(q.text) or q.text} → {model.sym(i.text) or i.text}')[:80]
        items.append({'index': 0, 'title': nm, 'name': nm, 'area': 'Learned', 'bench': 'Learned',
                      'Q_UP': {'addr': q.text, 'alt': [], 'neg': False, 'name': model.sym(q.text) or ''},
                      'I_UP': {'addr': i.text, 'alt': [], 'neg': False, 'name': model.sym(i.text) or ''},
                      'Q_DN': None, 'I_DN': None, 'err_up': None, 'err_dn': None, 'sp_word': None, 'cnt_word': None,
                      'timeout_s': round(max(2.0, 2 * p90), 1), 'timeout_src': 'learned (2 × the 90 % time)',
                      'source': 'learned', 'confirmed': not ignore, 'ignored': ignore, 'plc_timeout_disabled': False,
                      'by': user(), 'ts': time.time()})
        save_learned(cfg['var_dir'], ctx['id'], items)
        insight_cache.clear()
        hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user(), 'movement ' + ('ignored' if ignore else 'confirmed'),
                                                               q.text, i.text, nm))
        return jsonify({'ok': True, 'restart_needed': not ignore})

    insight_cache = {}

    @app.route('/api/insights')
    def insights():
        from core import insights as INS
        days = float(request.args.get('days', cfg.get('insights', {}).get('days', 14)))
        md = request.args.get('min_days')
        ck = (days, md)
        c = insight_cache.get(ck)
        if c and time.time() - c['generated'] < 600 and not request.args.get('refresh'):
            return jsonify(c)
        r = INS.analyse(eng, days, float(md) if md else None)
        r['machine']['id'] = ctx['id']
        r['machine']['name'] = ctx['name']
        insight_cache[ck] = r
        return jsonify(r)

    @app.route('/api/pillars')
    def pillars():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 8 * 3600)
        r = eng.pillars.query(t0, t1)
        if r is not None:
            r['current'] = eng.pillars.current() if eng.snap else None
        return jsonify(r if r is not None else {'enabled': False})

    @app.route('/api/notes', methods=['GET', 'POST'])
    def notes():
        if request.method == 'POST':
            if not need('operator'):
                return jsonify({'error': 'PIN required (operator)'}), 403
            t = (request.get_json() or {}).get('text', '')[:1000]
            hist.execute('INSERT INTO notes VALUES(?,?,?)', (time.time(), user(), t))
            return jsonify({'ok': True})
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT * FROM notes ORDER BY ts DESC LIMIT 200')]
        db.close()
        return jsonify(rows)

    # ------------------------------------------------------------ maintenance
    @app.route('/api/maintenance')
    def maintenance():
        C = eng.counters
        drives = []
        for d in eng.M['drives']:
            k = f'drv:{d["tag"]}'
            lv = eng.drive_live.get(d['tag'], {})
            rs = C.get(k + ':run_s', 0)
            drives.append({'tag': d['tag'], 'name': d['name'], 'pi': d['pi'], 'dp': d['dp_address'], 'disabled': d.get('maybe_disabled'),
                           'fc': d['fc'], **lv, 'run_h': round(rs / 3600, 1), 'starts': int(C.get(k + ':starts', 0)),
                           'faults': int(C.get(k + ':faults', 0)), 'max_i': C.get(k + ':max_i'),
                           'avg_i': round(C.get(k + ':sum_i', 0) / rs, 1) if rs else None})
            if not C.get(k + ':max_i') and lv.get('current') in (None, 0):    # this drive reports no current
                drives[-1].update(max_i=None, avg_i=None, current=None)
        cyl = []
        for c in eng.M['cylinders']:
            def sa(k):
                x = c.get(k) or {}
                return ('NOT ' if x.get('neg') else '') + x['addr'] if x.get('addr') else None
            row = {'idx': c['index'], 'name': c['name'], 'bench': c.get('area') or c.get('bench'), 'timeout_s': c.get('timeout_s'),
                   'q_up': sa('Q_UP'), 'i_up': sa('I_UP'), 'q_dn': sa('Q_DN'), 'i_dn': sa('I_DN'),
                   'cycles_up': int(C.get(f'cyl:{c["index"]}:up', 0)), 'cycles_dn': int(C.get(f'cyl:{c["index"]}:dn', 0)),
                   'src': c.get('source'), 'timeout_src': c.get('timeout_src'), 'plc_off': bool(c.get('plc_timeout_disabled')),
                   'confirmed': c.get('confirmed', True), 'conflict': c.get('conflict')}
            for d_ in ('UP', 'DN'):
                f = eng.cyl_flags.get((c['index'], d_), {})
                row[d_.lower()] = {'recent': f.get('recent'), 'baseline': C.get(f'cyl:{c["index"]}:{d_.lower()}:baseline'),
                                   'slow': f.get('slow', False)}
            cyl.append(row)
        cyl_plc = any(c.get('err_up') for c in eng.M['cylinders'])
        robots = []
        cyc_on = set(eng.counter_names())
        for k_, v_ in sorted(C.items()):
            if k_.startswith('cyc:') and k_[4:] in cyc_on:
                robots.append({'n': k_, 'name': k_[4:].replace('_', ' '), 'run_h': '–', 'faults': '–', 'fault_h': '–', 'cycles': int(v_)})
        for r in eng.M['robots']:
            if not r.get('active', True):
                continue
            k = f'rob:{r["n"]}'
            robots.append({'n': r['n'], 'name': r['name'], 'run_h': round(C.get(k + ':run_s', 0) / 3600, 1),
                           'faults': int(C.get(k + ':faults', 0)), 'fault_h': round(C.get(k + ':fault_s', 0) / 3600, 2),
                           'cycles': int(C.get(k + ':cycles', 0))})
        outputs = []
        for ad, s in model.symbols.items():
            if re.match(r'^Q\d+\.\d$', ad):
                outputs.append({'addr': ad, 'name': s['name'], 'comment': s['comment'],
                                'on_h': round(C.get(f'q:{ad}:on_s', 0) / 3600, 1), 'ops': int(C.get(f'q:{ad}:ops', 0))})
        outputs.sort(key=lambda r: -r['ops'])
        inputs = []
        for ad, s in model.symbols.items():
            if re.match(r'^I\d+\.\d$', ad) and int(ad[1:ad.index('.')]) not in eng.analog_in:
                inputs.append({'addr': ad, 'name': s['name'], 'comment': s['comment'], 'ops': int(C.get(f'in:{ad}:ops', 0)),
                               'last': C.get(f'in:{ad}:last')})
        inputs.sort(key=lambda r: -r['ops'])
        pm = R.pm_items(dict(C), cfg.get('maintenance', {}).get('pm', []), hist.kv_get)
        return jsonify({'has_current': any(d.get('max_i') or d.get('current') for d in drives), 'drives': drives, 'cylinders': cyl, 'cyl_plc': cyl_plc, 'robots': robots, 'outputs': outputs[:400], 'inputs': inputs[:500],
                        'pm': pm, 'energy_kwh_total': round(C.get('energy.kWh', 0), 1)})

    @app.route('/api/cylinder/<int:idx>')
    def cylinder_hist(idx):
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 7 * 86400)
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT ts, dir, travel FROM cyl WHERE idx=? AND ts>=? AND ts<? ORDER BY ts', (idx, t0, t1))]
        db.close()
        return jsonify(rows)

    @app.route('/api/pm/done', methods=['POST'])
    def pm_done():
        if not need('maintenance'):
            return jsonify({'error': 'PIN required (maintenance)'}), 403
        k = (request.get_json() or {}).get('counter')
        hist.kv_set(f'pm_last:{k}', eng.counters.get(k, 0))
        hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user(), 'pm-done', k, '', ''))
        return jsonify({'ok': True})

    # ------------------------------------------------------------ trends / events
    @app.route('/api/diag/dbsize')
    def diag_dbsize():
        """What fills this machine's database: size per table, events per day, the bits writing the most."""
        now = time.time()
        info = hist.size_info()
        info['tables_mb'] = hist.table_mb()
        top = hist.top_event_tags(now - 86400, 25)
        info['events_per_day'] = sum(c for _, _, c in top) if top else 0
        try:
            with hist.lock:
                info['events_per_day'] = hist.db.execute('SELECT COUNT(*) FROM events WHERE ts >= ?',
                                                         (now - 86400,)).fetchone()[0]
        except Exception:
            pass
        info['top'] = [{'addr': a, 'name': n or (model.symbols.get(a) or {}).get('name', ''), 'per_day': c,
                        'pct': round(100 * c / info['events_per_day'], 1) if info['events_per_day'] else 0}
                       for a, n, c in top]
        r = eng.cfg.get('retention', {})
        info['events_days'] = r.get('events_days', 60)
        info['event_skip'] = eng.cfg.get('logging', {}).get('event_skip', [])
        return jsonify(info)

    @app.route('/api/diag/slow')
    def slow_requests_m():
        return jsonify(sorted(SLOW, key=lambda r: -r['ts']))

    @app.route('/api/trend/tags')
    def trend_tags():
        cur = eng.analog_ring[-1][1] if eng.analog_ring else {}
        return jsonify(sorted(cur.keys()))

    @app.route('/api/trend')
    def trend():
        tags = [t for t in (request.args.get('tags') or '').split(',') if t]
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 3600)
        db = hist.reader()
        out = {}
        for t in tags[:12]:
            r = db.execute('SELECT id FROM tags WHERE addr=?', (t,)).fetchone()
            if not r and eng.trend_key(t):             # trend point asked by its PLC address
                r = db.execute('SELECT id FROM tags WHERE addr=?', (eng.trend_key(t),)).fetchone()
            if not r:
                pa = A.parse(t)
                if pa and not pa.is_bit and not eng.trend_key(t):
                    eng.add_user_trend(t)               # recorded from now on
                out[t] = []
                continue
            rows = db.execute('SELECT ts, v FROM trend WHERE tag=? AND ts>=? AND ts<? ORDER BY ts', (r[0], t0, t1)).fetchall()
            if len(rows) > 4000:
                step = len(rows) // 4000 + 1
                rows = rows[::step]
            # values are stored on change: the last one before the window still holds at its start
            prev = db.execute('SELECT v FROM trend WHERE tag=? AND ts<? AND ts>=? ORDER BY ts DESC LIMIT 1',
                              (r[0], t0, t0 - 86400)).fetchone()
            out[t] = ([(t0, prev[0])] if prev else []) + [(x[0], x[1]) for x in rows]
        # digital tags (from event log) as step series
        for t in [x for x in tags if A.parse(x) and A.parse(x).is_bit][:12]:
            r = db.execute('SELECT id FROM tags WHERE addr=?', (t,)).fetchone()
            if r:
                prev = db.execute('SELECT v FROM events WHERE tag=? AND ts<? ORDER BY ts DESC LIMIT 1', (r[0], t0)).fetchone()
                rows = db.execute('SELECT ts, v FROM events WHERE tag=? AND ts>=? AND ts<? ORDER BY ts', (r[0], t0, t1)).fetchall()
                pts = [(t0, prev[0] if prev else None)] + [(x[0], x[1]) for x in rows]
                cur = eng.snap.get(t) if eng.snap else None
                pts.append((min(t1, time.time()), cur if cur is not None else (pts[-1][1] if pts else None)))
                out[t] = pts
        db.close()
        return jsonify(out)

    @app.route('/api/events')
    def events():
        t1 = tsarg('to', time.time())
        t0 = tsarg('from', t1 - 600)
        addrs = [x.strip().upper() for x in (request.args.get('addr') or '').split(',') if x.strip()]
        q = (request.args.get('q') or '').lower()
        limit = min(int(request.args.get('limit', 2000)), 20000)
        db = hist.reader()
        if addrs:
            ids = [r[0] for r in db.execute(f'SELECT id FROM tags WHERE addr IN ({",".join("?" * len(addrs))})', addrs)]
            rows = db.execute(f'SELECT e.ts, t.addr, e.v FROM events e JOIN tags t ON t.id=e.tag WHERE e.tag IN '
                              f'({",".join("?" * len(ids)) or "NULL"}) AND e.ts>=? AND e.ts<? ORDER BY e.ts DESC LIMIT ?',
                              ids + [t0, t1, limit]).fetchall()
        else:
            rows = db.execute('SELECT e.ts, t.addr, e.v FROM events e JOIN tags t ON t.id=e.tag WHERE e.ts>=? AND e.ts<? '
                              'ORDER BY e.ts DESC LIMIT ?', (t0, t1, limit * (5 if q else 1))).fetchall()
        db.close()
        out = []
        for ts, ad, v in rows:
            n, c = model.sym(ad), model.comment(ad)
            if q and q not in ad.lower() and q not in n.lower() and q not in c.lower():
                continue
            out.append({'ts': ts, 'addr': ad, 'v': v, 'name': n, 'comment': c})
            if len(out) >= limit:
                break
        if request.args.get('format') == 'csv':
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(['time', 'address', 'value', 'symbol', 'comment'])
            for r in out:
                w.writerow([datetime.fromtimestamp(r['ts']).isoformat(sep=' ', timespec='milliseconds'), r['addr'], r['v'], r['name'], r['comment']])
            return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename=events.csv'})
        return jsonify(out)

    # ------------------------------------------------------------ diagnosis
    @app.route('/api/search')
    def search():
        return jsonify(model.search(request.args.get('q', '')))

    @app.route('/api/why')
    def why():
        ad = A.parse(request.args.get('addr', ''))
        if not ad:
            return jsonify({'error': 'invalid address'}), 400
        want = request.args.get('want')
        want = int(want) if want in ('0', '1') else None
        need_addrs = {ad.text}
        for w in model.writers.get(ad.text, []):
            leaves(w.get('expr'), need_addrs)
            leaves(w.get('guard'), need_addrs)
            for s in w.get('sub', []):
                leaves(s.get('expr'), need_addrs)
        for x in list(need_addrs):
            if x.startswith('T') and x in model.timer_cfg:
                leaves(model.timer_cfg[x].get('expr'), need_addrs)
        s = snap_with(list(need_addrs))
        if s is None:
            return jsonify({'error': 'no PLC data yet'}), 503
        info = model.why(ad.text, s, want)
        info['hw'] = hw_location(ad)
        return jsonify(info)

    @app.route('/api/trace')
    def trace():
        ad = A.parse(request.args.get('addr', ''))
        if not ad:
            return jsonify({'error': 'invalid address'}), 400
        want = request.args.get('want')
        want = int(want) if want in ('0', '1') else None
        s = eng.snap
        if s is None:
            return jsonify({'error': 'no PLC data yet'}), 503
        return jsonify(model.trace(ad.text, s, want, max_depth=int(request.args.get('depth', 8))))

    @app.route('/api/code')
    def code():
        blk = request.args.get('block')
        net = int(request.args.get('net', 1))
        src = model.network_source(blk, net)
        if not src:
            return jsonify({'error': 'not found'}), 404
        # live values of operands on each line
        vals = []
        need_addrs = set()
        for x in model.writers.values():
            pass
        for w in model.base['assigns']:
            if w['block'] == blk and w['net'] == net:
                leaves(w.get('expr'), need_addrs)
                leaves(w.get('guard'), need_addrs)
                need_addrs.add(w['target'])
        s = snap_with(list(need_addrs)) if eng.snap else None
        for ad in sorted(need_addrs):
            a = A.parse(ad)
            if not a:
                continue
            v = model.leaf_value(ad, s) if (s and (a.is_bit or a.kind == 'timer')) else (s.get(a) if s else None)
            vals.append({'addr': ad, 'v': v, 'name': model.sym(ad), 'comment': model.comment(ad)})
        src['values'] = vals
        return jsonify(src)

    @app.route('/api/stuck')
    def stuck():
        """Sequence memories (set/reset bits) that are ON, sorted by how long, with what they wait for."""
        s = eng.snap
        if s is None:
            return jsonify([])
        db = hist.reader()
        out = []
        for sb in eng.M['sequence_bits']:
            ad = sb['addr']
            if s.get(ad) != 1:
                continue
            r = db.execute('SELECT e.ts FROM events e JOIN tags t ON t.id=e.tag WHERE t.addr=? ORDER BY e.ts DESC LIMIT 1', (ad,)).fetchone()
            since = r[0] if r else eng.status['started']
            out.append({'addr': ad, 'name': sb['name'], 'comment': sb['comment'], 'blocks': sb['blocks'], 'since': since})
        db.close()
        out.sort(key=lambda r: r['since'])
        minimum = float(request.args.get('min_s', 30))
        out = [o for o in out if time.time() - o['since'] >= minimum][:60]
        for o in out:
            o['waiting_for'] = model.waiting_for(o['addr'], s)
        return jsonify(out)

    def hw_location(a):
        if a.area not in ('I', 'Q'):
            return None
        base = model.base['hardware']
        k = 'in' if a.area == 'I' else 'out'
        for mod in base['rack']:
            r = mod['io'].get(k)
            if r and r[0] <= a.byte < r[0] + r[1]:
                return f'Central rack slot {mod["slot"]}: {mod["name"]} ({mod["order_no"]})'
        for sl in base['dp_slaves']:
            for mod in sl['modules']:
                r = mod['io'].get(k)
                if r and r[0] <= a.byte < r[0] + r[1]:
                    return f'PROFIBUS slave {sl["dp_address"]} "{sl["name"]}" slot {mod["slot"]}: {mod["name"]} ({mod["order_no"]})'
        for dev in base['profinet']:
            for mod in dev['modules']:
                r = mod['io'].get(k)
                if r and r[1] and r[0] <= a.byte < r[0] + r[1]:
                    return f'PROFINET device {dev["name"]} ({dev.get("ip")}) slot {mod["slot"]}: {mod["name"]}'
        return None

    @app.route('/api/tag')
    def tag():
        ad = A.parse(request.args.get('addr', ''))
        if not ad:
            return jsonify({'error': 'invalid address'}), 400
        s = snap_with([ad.text])
        v = None
        if s:
            v = model.leaf_value(ad.text, s) if (ad.is_bit or ad.kind == 'timer') else s.get(ad)
        return jsonify({'addr': ad.text, 'name': model.sym(ad.text), 'comment': model.comment(ad.text), 'value': v,
                        'hw': hw_location(ad), 'read_by': model.xread.get(ad.text, [])[:60],
                        'written_by': model.xwrite.get(ad.text, [])[:60], 'in_plan': eng.snap.get(ad) is not None if eng.snap else False})

    # ------------------------------------------------------------ watch / write / force
    @app.route('/api/watch')
    def watch():
        addrs = [x for x in (request.args.get('addrs') or '').split(',') if x][:200]
        parsed = [A.parse(x) for x in addrs]
        s = snap_with([p.text for p in parsed if p])
        out = []
        for x, p in zip(addrs, parsed):
            if not p:
                out.append({'addr': x, 'error': 'invalid'})
                continue
            v = None
            if s:
                if p.kind == 'timer':
                    v = s.get(p)
                elif p.is_bit:
                    v = s.get(p)
                elif request.args.get('real') and p.kind == 'dword':
                    v = s.get_real(p)
                else:
                    v = s.get(p)
            out.append({'addr': p.text, 'v': v, 'name': model.sym(p.text), 'comment': model.comment(p.text),
                        'held': p.text in eng.holds, 'forced': p.text in force.forces})
        return jsonify(out)

    @app.route('/api/write', methods=['POST'])
    def write():
        role = need('engineer')
        if not role:
            return jsonify({'error': 'engineer PIN required'}), 403
        j = request.get_json() or {}
        p = A.parse(j.get('addr', ''))
        if not p:
            return jsonify({'error': 'invalid address'}), 400
        if p.area == 'I':
            return jsonify({'error': 'Inputs are overwritten by the PLC at every scan – use FORCE (needs the force block).'}), 400
        val = j.get('value')
        try:
            val = float(val) if ('.' in str(val)) else int(val)
        except (TypeError, ValueError):
            return jsonify({'error': 'invalid value'}), 400
        mode = j.get('mode', 'once')
        try:
            if mode == 'hold':
                minutes = min(float(j.get('minutes', 5)), float(cfg.get('security', {}).get('max_hold_minutes', 30)))
                eng.holds[p.text] = (val, time.time() + minutes * 60, user())
            elif mode == 'release':
                eng.holds.pop(p.text, None)
            else:
                plc.write(p.text, val)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        hist.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)', (time.time(), user(), 'write-' + mode, p.text, str(val), j.get('note', '')))
        warn = None
        if p.area == 'Q' and p.text in model.writers:
            warn = 'This output is written by the program every scan – a write is overwritten immediately. Use FORCE.'
        elif p.text in model.writers:
            warn = 'This memory is also written by the program; your value may be overwritten.'
        return jsonify({'ok': True, 'warning': warn})

    @app.route('/api/holds')
    def holds():
        now = time.time()
        return jsonify([{'addr': k, 'value': v, 'remaining_s': int(u - now), 'user': us} for k, (v, u, us) in eng.holds.items()])

    @app.route('/api/force', methods=['GET', 'POST'])
    def force_api():
        if request.method == 'GET':
            if force.installed is None or request.args.get('detect'):
                force.detect(eng.snap)
            return jsonify({'installed': force.installed, 'forces': force.listing(), 'cpu_force_table': force.cpu_forces,
                            'active_in_plc': eng.snap.get('DB900.DBX6.0') if eng.snap else None})
        if not need('engineer'):
            return jsonify({'error': 'engineer PIN required'}), 403
        j = request.get_json() or {}
        try:
            if j.get('release'):
                force.release(j.get('addr', '*'), user())
            else:
                force.set(j['addr'], j.get('value', 1), j.get('minutes', 5), user())
        except Exception as e:
            return jsonify({'error': str(e)}), 400
        return jsonify({'ok': True, 'forces': force.listing()})

    @app.route('/api/audit')
    def audit():
        db = hist.reader()
        rows = [dict(r) for r in db.execute('SELECT * FROM audit ORDER BY ts DESC LIMIT 500')]
        db.close()
        return jsonify(rows)

    @app.route('/api/role')
    def role():
        return jsonify({'role': role_of(request.headers.get('X-Pin'))})

    # ------------------------------------------------------------ network / system / model
    @app.route('/api/network')
    def network():
        s = eng.snap
        dp = []
        for sl in eng.M['network']['profibus']:
            dp.append({**sl, 'missing': s.get(sl['missing_bit']) if s and sl.get('missing_bit') else None,
                       'error': s.get(sl['error_bit']) if s and sl.get('error_bit') else None})
        obf = eng.M.get('ob_faults') or [['OB82 I/O point', 'M255.0'], ['OB86 rack', 'M255.1'], ['OB87 comm', 'M255.2'],
                                         ['DP fault (any)', 'M255.7']]
        st_ = eng.M.get('scan_time', {})
        pn = [{k: v for k, v in d.items() if k != 'modules' or not isinstance(v, list)} |
              ({'lost': int(f'PN{d["device"]}' in eng.active)} if d.get('watch_inputs') else {})
              for d in eng.M['network']['profinet']]
        return jsonify({'profibus': dp, 'profinet': pn, 'baud': eng.M['network']['baud'],
                        'cpu_ip': eng.M['network'].get('cpu_ip') or eng.M.get('plc', {}).get('ip'),
                        'symbol_only': eng.M['network']['profibus_symbol_only'],
                        'ob_faults': {k: s.get(a) if s else None for k, a in obf},
                        'mpi': eng.M['network'].get('mpi_partners', []),
                        'cpu': eng.status.get('cpu'), 'scan': {k: s.get(st_[k]) if s and st_.get(k) else None
                                                               for k in ('last', 'min', 'max')}})

    @app.route('/api/plc/diag')
    def plc_diag():
        return jsonify({'diag_buffer': plc.diag_buffer(), 'force_table': plc.force_table(), 'cpu': plc.cpu_state()})

    @app.route('/api/model')
    def model_info():
        b = model.base
        M = eng.M
        return jsonify({'source': b['source'], 'plc': M['plc'], 'shifts': M['shifts'], 'counts': M['counts'],
                        'changes': M.get('changes', []),
                        'groups': eng.groups(), 'machine': M.get('machine', {}), 'findings': M.get('findings', []),
                        'alarm_groups': M['alarm_groups'], 'ambiguous': b['ambiguous_symbols'],
                        'blocks': [{'id': x['id'], 'name': x['name'], 'kind': x['kind'], 'networks': len(x['networks']),
                                    'uncertain': x.get('uncertain')} for x in b['blocks']],
                        'production': M['production'], 'scan_time': M['scan_time'], 'energy': M['energy'],
                        'timers': M['timers'], 'encoders': M['encoders'], 'io': M['io']})

    @app.route('/api/config')
    def config_view():
        c = json.loads(json.dumps(cfg))
        for path in (('notify', 'telegram', 'bot_token'), ('notify', 'email', 'password'), ('security', 'pins'), ('ai', 'api_key'),
                     ('whatsapp', 'api_key'), ('whatsapp', 'webhook_secret'), ('whatsapp', 'recipients')):
            d = c
            for k in path[:-1]:
                d = d.get(k, {})
            if path[-1] in d:
                d[path[-1]] = '***'
        return jsonify(c)

    @app.route('/api/notify/log')
    def notify_log():
        return jsonify(ctx['notifier'].sent[::-1])

    @app.route('/api/notify/pending')
    def notify_pending():
        ob = ctx['notifier'].outbox
        cfg_n = cfg.get('notify', {})
        tg = cfg_n.get('telegram', {})
        return jsonify({'pending': ob.pending(), 'oldest': ob.oldest_pending(), 'last_error': ob.last_error(),
                        'telegram': {'token_set': bool(tg.get('bot_token')), 'chat_ids': tg.get('chat_ids', []),
                                     'bot_id': (tg.get('bot_token') or ':').split(':')[0]},
                        'enabled': cfg_n.get('enabled', True)})

    @app.route('/api/notify/test', methods=['POST'])
    def notify_test():
        if not need('maintenance'):
            return jsonify({'error': 'PIN required (maintenance)'}), 403
        ctx['notifier'].rate.pop('TEST', None)
        ctx['notifier'].alert('Test message', 'If you read this, notifications work.', 'critical', key='TEST')
        return jsonify({'ok': True})

    return app


def create_root_app(machines, assistant=None, plant_cfg=None, wa=None):
    """Plant-level app: serves the UI, the machine list and the all-machines summary.
    Each machine's own API is mounted under /m/<id>/ (see brickmon.py)."""
    static = Path(__file__).parent / 'static'
    app = Flask(__name__ + '_root', static_folder=str(static), static_url_path='/static')
    app.before_request(start_timer)
    app.after_request(no_cache_api)

    @app.route('/favicon.ico')
    def favicon():
        return Response(status=204)

    @app.route('/')
    def index():
        return index_page()

    @app.route('/api/diag/slow')
    def slow_requests():
        return jsonify(sorted(SLOW, key=lambda r: -r['ts']))

    @app.route('/api/i18n')
    def i18n_data():
        from core import i18n
        return jsonify(i18n.data())

    @app.route('/api/machines')
    def machine_list():
        return jsonify([{'id': c['id'], 'name': c['name'], 'group': c.get('group', c['id']), 'type': c['engine'].M.get('machine', {}).get('type'),
                         'description': c['engine'].M.get('machine', {}).get('description', '')} for c in machines])

    @app.route('/api/plant')
    def plant():
        out = []
        for c in machines:
            eng = c['engine']
            sh = eng.shift
            db = c['hist'].reader()
            prod = {r[0]: r[1] for r in db.execute('SELECT item, SUM(n) FROM production WHERE ts>=? GROUP BY item', (sh['start'],))}
            db.close()
            act = eng.active_list()
            try:
                ws = eng.pillars.wagons(sh['start'], time.time())
            except Exception:
                ws = None
            pcs = eng.prod_counters()
            th = R.thirds(pcs, prod)
            kpis = [{'label': 'Kiln wagons (finished pillars ÷ 3)' if ws and p['key'] == 'wagons' else p.get('label', p['key']),
                     'value': ws['text'] if ws and p['key'] == 'wagons' else th[p['key']]['text'] if p['key'] in th else prod.get(p['key'], 0),
                     'sub': ws['detail'] if ws and p['key'] == 'wagons' else f'{th[p["key"]]["parts"]} stacks' if p['key'] in th else ''}
                    for p in pcs if not p.get('hidden') and not p.get('compare')][:3]
            out.append({'id': c['id'], 'name': c['name'], 'group': c.get('group', c['id']), 'description': eng.M.get('machine', {}).get('description', ''),
                        'connected': eng.status.get('connected'), 'cpu': eng.status.get('cpu'), 'kpis': kpis,
                        'alarms': len(act), 'critical': sum(1 for a in act if a['severity'] == 'critical'),
                        'top': act[0] if act else None, 'pillar': eng.pillars.current() if eng.snap else None,
                        'groups': [{'n': g['n'], 'area': g['area'], 'state': eng.group_state.get(g['n'], 'UNKNOWN')}
                                   for g in eng.groups()]})
        return jsonify(out)

    # ------------------------------------------------------------ AI assistant (plant level)
    def need_root(role):
        order = {'operator': 1, 'maintenance': 2, 'engineer': 3}
        pins = (plant_cfg or {}).get('security', {}).get('pins', {})
        pin = request.headers.get('X-Pin') or (request.get_json(silent=True) or {}).get('pin')
        r = next((k for k in ('engineer', 'maintenance', 'operator') if pin and str(pins.get(k, '')) == str(pin)), None)
        return r if r and order[r] >= order[role] else None

    @app.route('/api/ai/status')
    def ai_status():
        if not assistant:
            return jsonify({'enabled': False})
        st = assistant.status()
        st['usage'] = assistant.usage()
        st['chat_role'] = assistant.cfg.get('chat_role', 'operator')
        return jsonify(st)

    @app.route('/api/ai/chat', methods=['POST'])
    def ai_chat():
        role = assistant.cfg.get('chat_role', 'operator') if assistant else 'operator'
        if role and role != 'none' and not need_root(role):
            return jsonify({'error': f'PIN required ({role})'}), 403
        b = request.get_json(silent=True) or {}
        q = (b.get('message') or '').strip()
        if not q:
            return jsonify({'error': 'empty question'}), 400
        try:
            return jsonify(assistant.chat(b.get('session') or 'default', q[:4000], (request.headers.get('X-User') or '')[:40]))
        except Exception as e:
            logging.getLogger('ai').exception('chat')
            return jsonify({'error': str(e)}), 500

    @app.route('/api/ai/reports')
    def ai_reports():
        return jsonify(assistant.reports() if assistant else [])

    @app.route('/ai/reports/<int:rid>')
    def ai_report(rid):
        h = assistant.report(rid) if assistant else None
        return Response(h, mimetype='text/html') if h else ('not found', 404)

    @app.route('/api/ai/report-now', methods=['POST'])
    def ai_report_now():
        if not need_root('maintenance'):
            return jsonify({'error': 'PIN required (maintenance)'}), 403
        b = request.get_json(silent=True) or {}
        try:
            return jsonify(assistant.weekly_report(days=b.get('days'), send=bool(b.get('send', False))))
        except Exception as e:
            logging.getLogger('ai').exception('report')
            return jsonify({'error': str(e)}), 500

    # ------------------------------------------------------------ WhatsApp (Kapso)
    @app.route('/api/whatsapp/status')
    def wa_status():
        if not need_root('maintenance'):
            return jsonify({'enabled': bool(wa and wa.enabled()), 'locked': True})
        return jsonify(wa.status() if wa else {'enabled': False})

    @app.route('/api/whatsapp/test', methods=['POST'])
    def wa_test():
        if not need_root('maintenance'):
            return jsonify({'error': 'PIN required (maintenance)'}), 403
        if not (wa and wa.enabled()):
            return jsonify({'error': 'WhatsApp is not configured ([whatsapp] in config.toml)'}), 400
        return jsonify({'queued': wa.send_test((request.get_json(silent=True) or {}).get('phone'))})

    @app.route('/api/share/production')
    def share_production():
        from core import share
        import urllib.parse as _u
        which = request.args.get('which', 'previous')
        t0, t1, label = share.shifts(machines, 'current' if which == 'current' else 'previous')
        ids = [x for x in request.args.get('machines', '').split(',') if x] or None
        text = share.production_post(machines, t0, t1, label, ids)
        return jsonify({'label': label, 'text': text, 'url': 'https://wa.me/?text=' + _u.quote(text)})

    @app.route('/api/whatsapp/webhook', methods=['POST'])
    def wa_webhook():
        if not (wa and wa.enabled()):
            return ('', 404)
        ok = wa.webhook(request.get_data(), request.headers)
        return ('', 200) if ok else ('bad signature', 401)

    first = machines[0]['id'] if machines else None

    @app.route('/api/<path:p>', methods=['GET', 'POST'])
    def legacy_api(p):
        # old single-machine URLs (bookmarks, scripts) -> first machine
        from flask import redirect
        qs = ('?' + request.query_string.decode()) if request.query_string else ''
        return redirect(f'/m/{first}/api/{p}{qs}', code=307)

    @app.route('/report')
    def legacy_report():
        from flask import redirect
        qs = ('?' + request.query_string.decode()) if request.query_string else ''
        return redirect(f'/m/{first}/report{qs}', code=307)

    return app
