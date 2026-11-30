"""Secrets (bot token, chat ids, API keys, PINs) live in config.local.toml next to config.toml, never in git."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
import brickmon  # noqa: E402


def test_local_file_overrides_and_keeps_the_rest(tmp_path):
    (tmp_path / 'config.toml').write_text('[notify.telegram]\nbot_token = ""\nchat_ids = []\n[web]\nport = 8080\n'
                                          '[[machines]]\nid = "B3_DECH"\n', encoding='utf-8')
    (tmp_path / 'config.local.toml').write_text('[notify.telegram]\nbot_token = "123:abc"\nchat_ids = [42]\n', encoding='utf-8')
    cfg = brickmon.load_config(tmp_path / 'config.toml')
    assert cfg['notify']['telegram'] == {'bot_token': '123:abc', 'chat_ids': [42]}
    assert cfg['web']['port'] == 8080 and cfg['machines'][0]['id'] == 'B3_DECH'


def test_no_local_file(tmp_path):
    (tmp_path / 'config.toml').write_text('[web]\nport = 8080\n', encoding='utf-8')
    assert brickmon.load_config(tmp_path / 'config.toml') == {'web': {'port': 8080}}


def test_local_machine_ip_by_id(tmp_path):
    (tmp_path / 'config.toml').write_text('[[machines]]\nid = "B3_DECH"\nname = "B3"\n[machines.plc]\nip = ""\nslot = 1\n'
                                          '[[machines]]\nid = "SABO"\n', encoding='utf-8')
    (tmp_path / 'config.local.toml').write_text('[machine_overrides.B3_DECH.plc]\nip = "192.168.0.1"\n', encoding='utf-8')
    cfg = brickmon.load_config(tmp_path / 'config.toml')
    b3 = cfg['machines'][0]
    assert b3['plc'] == {'ip': '192.168.0.1', 'slot': 1} and b3['name'] == 'B3' and cfg['machines'][1]['id'] == 'SABO'
