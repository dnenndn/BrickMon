import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import export_tags as et


def test_addresses_normalised_to_english_mnemonics():
    assert et.norm_addr('E       2.4') == 'I2.4'
    assert et.norm_addr('PEW 256') == 'PIW256'
    assert et.norm_addr('%Q4.1') == 'Q4.1'
    assert et.norm_addr('Z 3') == 'C3'


def test_name_from_comment_respects_length_and_leading_digit():
    assert et.make_name('CHECK POWER FOR PLC OUTPUT CARDS 24V DC', 24) == 'CHECK_POWER_PLC_OUTPUT'
    n = et.make_name("2'module securite region 1banc", 24)
    assert n.startswith('N_2_MODULE') and len(n) <= 24 and not n.endswith('REGIO')


def test_garbled_names_detected():
    assert et.is_garbled('module ��')
    assert not et.is_garbled('SECOURABLE_MODULE')


def test_safety_items_never_plain_unused():
    assert et.SAFETY.search('2MEM_STOP CAT.5') and et.SAFETY.search('module securite curtain')
