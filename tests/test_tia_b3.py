"""TIA printout reader – checks on the real B3 printout (skipped when the PDF is not next to the project)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PDF = ROOT.parent / 'b3' / 'dechargeurB3.pdf'
TAGS = ROOT.parent / 'b3' / 'bb48f864-PLCTags.xlsx'

pytestmark = pytest.mark.skipif(not PDF.exists(), reason='B3 printout not available')


def leaves_of(e, acc=None):
    acc = set() if acc is None else acc
    if isinstance(e, dict):
        if e.get('t') == 'bit':
            acc.add(e['a'])
        for c in e.get('c', []):
            leaves_of(c, acc)
        leaves_of(e.get('e'), acc)
    return acc


@pytest.fixture(scope='module')
def b3_fc16_model(tmp_path_factory):
    out = tmp_path_factory.mktemp('b3') / 'model_base.json'
    subprocess.run([sys.executable, str(ROOT / 'tools' / 'tia_pdf_model.py'), '--pdf', str(PDF), '--tags', str(TAGS),
                    '--out', str(out), '--pages', '70-84'], check=True, capture_output=True, cwd=ROOT / 'tools')
    return json.loads(out.read_text(encoding='utf-8'))


def test_fc176_set_pin_is_recorded(b3_fc16_model):
    c = next(c for c in b3_fc16_model['calls'] if c['caller'] == 'FC16' and c['net'] == 6)
    leaves = leaves_of(c['pin_exprs']['SET'])
    assert {'Q51.2', 'I53.5', 'M1.3'} <= leaves
    assert c['params']['VAL_SET'] == '100' and c['params']['ON_TIMER'] == 'M1217.5'


def test_wired_pin_leaves_are_cross_referenced(b3_fc16_model):
    readers = {(r['block'], r['net']) for r in b3_fc16_model['xref_read'].get('Q51.2', [])}
    assert ('FC16', 6) in readers
