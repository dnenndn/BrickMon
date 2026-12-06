"""
BRICKMON – production, maintenance and diagnosis monitor for the brick plant lines
(S7-300 CPUs). One process monitors several machines ([[machines]] in config.toml):
  SABO packing line, B2 setting line, ...

  python brickmon.py                 # uses config.toml next to this file
  python brickmon.py --config my.toml
  python brickmon.py --simulate      # starts one built-in PLC simulator per machine (training / testing)
  python brickmon.py --machine B2    # only this machine
"""
import argparse
import logging
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent

from core.tls import use_os_trust       # noqa: E402
use_os_trust()                          # check HTTPS certificates with Windows' store (company firewalls)
sys.path.insert(0, str(HERE))

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

from core.engine import Engine          # noqa: E402
from core.force import ForceManager     # noqa: E402
from core.historian import Historian    # noqa: E402
from core.logic import LogicModel       # noqa: E402
from core.notify import Notifier        # noqa: E402
from core.plc import PlcLink            # noqa: E402
from core import report as R            # noqa: E402


def deep_merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(path):
    """config.toml, then config.local.toml from the same folder on top of it (not in git: bot token, chat ids,
    API keys, PINs, e-mail password). [machine_overrides.<id>] in the local file changes one machine's settings."""
    path = Path(path)
    cfg = tomllib.loads(path.read_text(encoding='utf-8'))
    local = path.with_name('config.local.toml')
    if local.exists():
        loc = tomllib.loads(local.read_text(encoding='utf-8'))
        mo = loc.pop('machine_overrides', {})
        cfg = deep_merge(cfg, loc)
        if 'machines' in cfg:
            cfg['machines'] = [deep_merge(m, mo.get(m.get('id'), {})) for m in cfg['machines']]
    return cfg


def machine_list(cfg):
    ms = [m for m in cfg.get('machines', []) if m.get('enabled', True)]
    if ms:
        return ms
    # single-machine configuration (before multi-machine support)
    d = 'data' if (HERE / 'data' / 'machine.json').exists() and not (HERE / 'machines' / 'SABO').exists() else 'machines/SABO'
    return [{'id': 'SABO', 'name': 'SABO', 'data': d, 'database': cfg.get('database', {}).get('path', 'var/brickmon.db')}]


def start_machine(i, mdef, cfg, simulate):
    mid = mdef['id']
    mcfg = deep_merge({k: v for k, v in cfg.items() if k != 'machines'},
                      {k: v for k, v in mdef.items() if isinstance(v, dict)})
    data_dir = Path(mdef.get('data', f'machines/{mid}'))
    data_dir = data_dir if data_dir.is_absolute() else HERE / data_dir
    model = LogicModel(data_dir)
    name = mdef.get('name') or model.machine.get('machine', {}).get('name', mid)
    site = cfg.get('site', {}).get('name', 'Brick plant')
    mcfg['site'] = dict(mcfg.get('site', {}), name=f'{site} – {name}')
    mcfg['id'] = mid
    mcfg['name'] = name
    mcfg['var_dir'] = str(HERE / 'var')
    if simulate:
        from sim.simulator import start_simulator
        sc = dict(cfg.get('simulator', {}))
        sc['port'] = int(sc.get('port', 10102)) + i
        port = start_simulator(model, sc)
        mcfg['plc'] = dict(mcfg.get('plc', {}), ip='127.0.0.1', port=port)
        dbp = HERE / 'var' / f'{mid}_sim.db'
    else:
        dbp = Path(mdef.get('database') or f'var/{mid}.db')
        dbp = dbp if dbp.is_absolute() else HERE / dbp
    if not mcfg.get('plc', {}).get('ip'):
        logging.warning('machine %s: no PLC IP configured ([machines.plc] ip = ...)', mid)
    plc = PlcLink(mcfg['plc'])
    hist = Historian(dbp)
    notifier = Notifier(dict(mcfg.get('notify', {}), site=mcfg['site']['name'], machine_id=mid, machine_name=name,
                             outbox_path=str(HERE / 'var' / f'outbox_{mid}{"_sim" if simulate else ""}.db'),
                             settings_path=str(HERE / 'var' / f'telegram_settings{"_sim" if simulate else ""}.json')))
    eng = Engine(mcfg, model, plc, hist, notifier)
    force = ForceManager(plc, hist, mcfg.get('force', {}))
    eng.force_mgr = force

    def make_report(shift):
        try:
            res = R.compute(eng, shift['start'], shift['end'])
            bcfg = mcfg.get('breakdowns', {})
            from core import breakdowns as BD
            BD.add_ai_notes(res, name, bool(bcfg.get('ai_in_report', True)), float(bcfg.get('ai_timeout_s', 60)))
            label = shift.get('label') or shift.get('name', 'Shift')
            title = f'{name} – shift report – {label}'
            html = R.render_html(res, title, mcfg['site']['name'])
            text = R.render_text(res, title)
            hist.execute('INSERT INTO reports(start,end,label,html,summary) VALUES(?,?,?,?,?)',
                         (shift['start'], shift['end'], label, html, text))
            out_dir = Path(mcfg.get('reports', {}).get('folder', 'var/reports'))
            out_dir = (out_dir if out_dir.is_absolute() else HERE / out_dir) / mid
            out_dir.mkdir(parents=True, exist_ok=True)
            fn = out_dir / f'{mid}_shift_{datetime.fromtimestamp(shift["start"]):%Y%m%d_%H%M}.html'
            fn.write_text(html, encoding='utf-8')
            if mcfg.get('reports', {}).get('send', True):
                notifier.report(title, html, text, [(fn.name, html.encode('utf-8'), 'text/html')])
        except Exception:
            logging.exception('report failed (%s)', mid)

    eng.report_cb = make_report
    threading.Thread(target=eng.run, daemon=True, name=f'engine-{mid}').start()
    threading.Thread(target=lambda: (time.sleep(5), force.detect(eng.snap)), daemon=True).start()
    return {'id': mid, 'name': name, 'group': mdef.get('group') or model.machine.get('machine', {}).get('group') or mid,
            'engine': eng, 'model': model, 'hist': hist, 'plc': plc, 'force': force,
            'cfg': mcfg, 'notifier': notifier, 'make_report': make_report}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', default=str(HERE / 'config.toml'))
    ap.add_argument('--simulate', action='store_true', help='run against the built-in PLC simulator(s)')
    ap.add_argument('--machine', action='append', help='only start this machine id or group (repeatable)')
    ap.add_argument('--port', type=int)
    a = ap.parse_args()
    cfg = load_config(a.config)
    ca = (cfg.get('tls') or {}).get('ca_file')
    if ca:
        from core.tls import add_ca_file
        add_ca_file(ca if Path(ca).is_absolute() else str(HERE / ca))
    logging.basicConfig(level=getattr(logging, cfg.get('log_level', 'INFO')),
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    from core import i18n
    i18n.load((cfg.get('ui') or {}).get('language', 'fr'))
    mdefs = machine_list(cfg)
    if a.machine:
        mdefs = [m for m in mdefs if m['id'] in a.machine or m.get('group') in a.machine]   # id or group (B2 = both B2 PLCs)
    machines = [start_machine(i, m, cfg, a.simulate) for i, m in enumerate(mdefs)]
    logging.info('machines: %s', ', '.join(f"{m['id']} ({m['name']})" for m in machines))

    from web.server import create_app, create_root_app
    from werkzeug.middleware.dispatcher import DispatcherMiddleware
    from core.ai import Assistant
    assistant = Assistant(machines, cfg, HERE / 'var')
    if assistant.enabled():
        from core import breakdowns as BD
        BD.AI_NOTES = assistant.breakdown_notes
    threading.Thread(target=assistant.scheduler, daemon=True, name='ai-weekly').start()
    from core import notify as N
    from core.whatsapp import WhatsApp
    wa = WhatsApp(cfg, HERE / 'var')
    wa.machines = {m['id']: m for m in machines}
    wa.assistant = assistant
    if wa.enabled():
        N.WHATSAPP = wa
    wa.start()
    root = create_root_app(machines, assistant, cfg, wa)
    app = DispatcherMiddleware(root.wsgi_app, {f"/m/{m['id']}": create_app(m) for m in machines})
    host = cfg.get('web', {}).get('host', '0.0.0.0')
    want = a.port or int(cfg.get('web', {}).get('port', 8080))
    port = None
    import socket
    for p in [want, 8090, 8081, 8888, 18080, 28080]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((host, p))
            port = p
            break
        except OSError as e:
            logging.warning('web port %s not usable (%s) - trying another one', p, e)
        finally:
            s.close()
    if port is None:
        logging.error('no free web port found; set [web] port in config.toml')
        return
    print(f'\n  >>> Open the web UI at  http://localhost:{port}   (from other PCs: http://<this-pc-ip>:{port})\n', flush=True)
    logging.info('web UI on http://%s:%s', host, port)
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=12)
    except ImportError:
        from werkzeug.serving import run_simple
        run_simple(host, port, app, threaded=True)


if __name__ == '__main__':
    main()
