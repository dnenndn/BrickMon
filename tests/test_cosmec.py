"""COSMEC (kiln-car unloading and packing line, TIA printout in French): machine profile and production decoding."""
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
M = json.loads((ROOT / 'app' / 'machines' / 'COSMEC' / 'machine.json').read_text(encoding='utf-8'))


def test_profile_has_the_eleven_zones_and_alarms():
    assert [g['n'] for g in M['groups']] == list(range(1, 12))
    assert M['groups'][0]['auto_run'] == 'M11.0' and M['groups'][10]['auto_run'] == 'M10.0'
    assert len(M['alarms']) > 400 and all(a['addr'].startswith('M12') for a in M['alarms'])
    assert len(M['drives']) > 70 and len({d['tag'] for d in M['drives']}) == len(M['drives'])


def test_production_counters_decode_fb190():
    c = {x['key']: x for x in M['production']['counters']}
    assert c['cars']['kind'] == 'coded' and c['cars']['addr'] == 'DB197.DBW30' and c['cars']['per_wagon'] == 3
    assert c['packs']['kind'] == 'counter' and c['packs']['addr'] == 'DB190.DBW30'


def test_config_block():
    cfg = tomllib.loads((ROOT / 'app' / 'config.toml').read_text(encoding='utf-8'))
    m = next(x for x in cfg['machines'] if x['id'] == 'COSMEC')
    assert m['data'] == 'machines/COSMEC' and m['plc']['slot'] == 1 and m['read']['m_max'] >= 1292
