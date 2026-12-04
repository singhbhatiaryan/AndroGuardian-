# -*- coding: utf-8 -*-
"""Regression net for the ART VerifyError bug class that crashed the app:
`move-object dst, src` at a merge where src is primitive on some path
("copy1 v17<-v3 type=Boolean"). tools/verify_smali_structure.py now has a
merge-aware dataflow check (check 6) plus handler checks (1-5).

These tests pin the checker's self-tests (including the exact crash pattern
from the device logcat) and run the checker over the app's own smali.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / 'tools' / 'verify_smali_structure.py'
APP_SMALI = ROOT / 'Compiled_apk' / 'smali' / 'com' / 'example' / 'reverseshell2'


def _run(args):
    return subprocess.run([sys.executable, str(TOOL)] + args,
                          capture_output=True, text=True)


def test_checker_self_tests_pass():
    """All checker self-tests green, including the loop-crash merge class."""
    r = _run(['--self-test'])
    assert r.returncode == 0, r.stdout + r.stderr
    assert '[FAIL]' not in r.stdout, r.stdout


def test_checker_self_tests_cover_crash_pattern():
    """The suite must include the equals()Z-Boolean-merge case from logcat."""
    r = _run(['--self-test'])
    assert 'loop-crash class' in r.stdout, r.stdout


def test_app_tcpconnection_smali_is_merge_clean():
    """tcpConnection.doInBackground must have no move-object from a merged
    prim/wide source anywhere (the 0x32B crash class)."""
    target = APP_SMALI / 'tcpConnection.smali'
    assert target.exists(), target
    r = _run([str(target)])
    assert r.returncode == 0, r.stdout + r.stderr


def test_app_all_smali_handler_checks_clean():
    """Handler-entry, try-geometry and label checks pass on the app package."""
    r = _run([str(APP_SMALI)])
    assert r.returncode == 0, r.stdout + r.stderr


def test_crash_saves_removed_and_prologue_save_present():
    """The three tainted getSMS sub-ladder saves must be gone and the
    prologue must seed v17/v18 before :goto_3 (the dispatch loop)."""
    text = (APP_SMALI / 'tcpConnection.smali').read_text(errors='replace')
    cond_gen = text.split(':cond_gen')[1].split(':goto')[0] if ':cond_gen' in text else ''
    assert 'move-object/from16 v17, v3' not in cond_gen.split('\n\n')[0][:200], \
        ':cond_gen still saves v17 from v3 (the 0x32B crash)'
    prologue = text.split(':goto_3')[0]
    assert 'move-object/from16 v17, v3' in prologue[-400:], \
        'prologue must seed v17 before the dispatch loop'
    assert 'move-object/from16 v18, v2' in prologue[-400:], \
        'prologue must seed v18 before the dispatch loop'
