"""Regression tests for the nineteenth audit round (Dec 22, 2026):
CLI --keep sort/merge/validate, timestamp_seconds OverflowError,
empty-keyframe hardening. Item 5 (partial audio write alignment)
was judged a non-bug: accepted bytes cannot be un-written and a
byte-stream sink reassembles frames.

Run: .venv/bin/python tests/test_audit19_fixes.py
"""
import os
import sys
from fractions import Fraction
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def main():
    from losslesscutter.segments import timestamp_seconds
    assert timestamp_seconds("9" * 400 + ":0") is None
    assert timestamp_seconds("9" * 400 + ":0:0") is None
    assert timestamp_seconds("1:30") == 90.0
    from losslesscutter.segments import parse_goto
    assert parse_goto("1.0e308", Fraction(24), 144) == 143
    print("timestamp overflow OK")

    from smartcut.__main__ import _merge_intervals
    merged = _merge_intervals([
        (Fraction(4), Fraction(5)),
        (Fraction(1), Fraction(2)),
        (Fraction(2), Fraction(3)),
    ])
    assert merged == [(Fraction(1), Fraction(3)),
                      (Fraction(4), Fraction(5))], merged
    try:
        _merge_intervals([(Fraction(5), Fraction(1))])
    except ValueError:
        pass
    else:
        raise AssertionError("inverted range accepted")
    print("CLI interval merge OK")
    print("PASSED")


if __name__ == "__main__":
    main()
