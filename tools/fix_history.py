"""Re-check the stops and production already stored with the current rules (stop BrickMon first).

  python tools/fix_history.py --machine B3_DECH              # only shows what would change
  python tools/fix_history.py --machine B3_DECH --apply      # changes the database (copy <db>.bak made first)
  python tools/fix_history.py --all --apply                  # every machine of config.toml

What is corrected (rules in app/core/reclass.py): stops left open by a restart, stop causes from another zone or
already on when the zone started, PROFIBUS drop-outs at the push (B2), stops that follow the line (B2 mouleuse),
long shutdowns = line off, and jumps of the B3 FB190 counter counted as production. Nothing is written to a PLC.
"""
import argparse
import sqlite3
import sys
import tempfile
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / 'app'
sys.path.insert(0, str(APP))
import brickmon  # noqa: E402
from core.engine import Engine  # noqa: E402
from core.historian import Historian  # noqa: E402
from core.logic import LogicModel  # noqa: E402
from core.reclass import kiln_cars_out, kiln_probe_errors_reset, reclassify  # noqa: E402


class _Quiet:
    def alert(self, *a, **k):
        pass

    def report(self, *a, **k):
        pass


def run(cfg, mdef, apply):
    mid = mdef['id']
    mcfg = brickmon.deep_merge({k: v for k, v in cfg.items() if k != 'machines'},
                               {k: v for k, v in mdef.items() if isinstance(v, dict)})
    mcfg.update(id=mid, name=mdef.get('name', mid), var_dir=str(APP / 'var'))
    data = Path(mdef.get('data', f'machines/{mid}'))
    data = data if data.is_absolute() else APP / data
    dbp = Path(mdef.get('database') or f'var/{mid}.db')
    dbp = dbp if dbp.is_absolute() else APP / dbp
    if not dbp.exists():
        print(f'{mid}: no database {dbp}')
        return
    def copy(dst):              # sqlite backup: also takes what is still in the -wal file
        src, out = sqlite3.connect(dbp), sqlite3.connect(dst)
        src.backup(out)
        out.close()
        src.close()
    if apply:
        copy(str(dbp) + '.bak')
        work = dbp
    else:
        work = Path(tempfile.mkdtemp()) / dbp.name
        copy(work)
    hist = Historian(work)
    n_open = hist.db.execute('SELECT COUNT(*) FROM stops WHERE end IS NULL').fetchone()[0]
    eng = Engine(mcfg, LogicModel(data), None, hist, _Quiet())     # closes the stops left open by a restart
    r = reclassify(eng, apply=apply)
    ko = kiln_cars_out(eng, apply=apply)
    pe = kiln_probe_errors_reset(eng, apply=apply)
    hist.flush()
    print(f'{mid}: stops left open closed {n_open}; cause from another zone {r["cause_other_zone"]}; cause already on '
          f'{r["cause_already_on"]}; push drop-outs {r["push"]}; follow the line {r["follows"]}; line off '
          f'{r["line_off"]}; production rows removed {r["production_rows_removed"]} {r["production_removed"] or ""}'
          + (f'; kiln cars out {ko["before"]} -> {ko["after"]} (one per car, after its 2nd push)' if ko else '')
          + (f'; mixed probe error counts reset {pe}' if pe else '')
          + ('' if apply else '   (nothing written – add --apply)'))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', default=str(APP / 'config.toml'))
    ap.add_argument('--machine', action='append', default=[])
    ap.add_argument('--all', action='store_true')
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()
    cfg = brickmon.load_config(a.config)
    ms = brickmon.machine_list(cfg)
    if not a.all:
        ms = [m for m in ms if m['id'] in a.machine]
    if not ms:
        sys.exit('give --machine ID or --all')
    for m in ms:
        run(cfg, m, a.apply)


if __name__ == '__main__':
    main()
