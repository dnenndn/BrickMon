"""French translation of the app's texts at the output."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core import i18n  # noqa: E402

D = {'exact': {'Pillars finished': 'Piliers terminés', 'pillar pair': 'paire de piliers', 'Status': 'État'},
     'templates': {'Pushed with {}/{} layers': 'Poussé avec {}/{} couches',
                   'a {} at {} layers': 'une {1} à {2} couches'}}


def setup(tmp_path):
    p = tmp_path / 'fr.json'
    p.write_text(json.dumps(D), encoding='utf-8')
    i18n.load('fr', p)


def teardown_function(_f):
    i18n.load('en')


def test_exact_and_blanks_kept(tmp_path):
    setup(tmp_path)
    assert i18n.tr('  Pillars finished ') == '  Piliers terminés '
    assert i18n.tr('Pillars finished:') == 'Piliers terminés:'
    assert i18n.tr('Unknown text') == 'Unknown text'


def test_template_with_groups_translated_and_reordered(tmp_path):
    setup(tmp_path)
    assert i18n.tr('Pushed with 7/10 layers') == 'Poussé avec 7/10 couches'
    assert i18n.tr('a pillar pair at 4 layers') == 'une paire de piliers à 4 couches'


def test_parts_between_separators(tmp_path):
    setup(tmp_path)
    assert i18n.tr('Pillars finished · Status') == 'Piliers terminés · État'


def test_html_text_and_attributes(tmp_path):
    setup(tmp_path)
    h = i18n.tr_html('<style>td>b{x}</style><td title="Status">Pillars finished</td><td>3</td>')
    assert '<td title="État">Piliers terminés</td><td>3</td>' in h and 'td>b{x}' in h


def test_english_is_untouched():
    i18n.load('en')
    assert i18n.tr('Pillars finished') == 'Pillars finished'


def test_french_file_is_valid_and_templates_balanced():
    d = json.loads((ROOT / 'app' / 'i18n' / 'fr.json').read_text(encoding='utf-8'))
    for en, fr in d['templates'].items():
        n = en.count('{}')
        import re
        assert fr.count('{}') == n or len(set(re.findall(r'\{(\d)\}', fr))) == n, en
