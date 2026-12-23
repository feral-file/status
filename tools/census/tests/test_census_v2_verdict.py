"""Schema 2 verdict table (plan section 2): every row with a fixture, plus
the work-level roll-up (worst file wins; unmeasured never becomes a claim)."""

from __future__ import annotations

import pytest

import checks
from census import VERDICTS, verdict, worst_verdict


def _providers(status="ok", total=0, ff=0):
    return checks.ProviderResult(status=status, total=total, ff=ff, non_ff=total - ff)


@pytest.mark.parametrize(
    "ours,public,providers,expected",
    [
        # survives Feral File disappearing today
        ("ok", "ok", _providers(total=2, ff=1), "redundant"),
        ("fail", "ok", _providers(total=1, ff=0), "redundant"),
        # public infrastructure serves it; only known copy is ours
        ("ok", "ok", _providers(total=1, ff=1), "independent"),
        ("ok", "ok", _providers(total=0), "independent"),  # routing knows nobody, gateway served it
        # only we serve it
        ("ok", "fail", _providers(total=1, ff=1), "ff_only"),
        ("ok", "fail", _providers(total=0), "ff_only"),
        ("ok", "fail", _providers(total=2, ff=1), "ff_only"),  # advertised elsewhere, but public fetch failed
        # nobody serves it
        ("fail", "fail", _providers(total=0), "unreachable"),
        ("fail", "fail", _providers(total=1, ff=0), "unreachable"),
        # any rate-limited / errored signal
        ("unmeasured", "ok", _providers(total=2), "unmeasured"),
        ("ok", "unmeasured", _providers(total=2), "unmeasured"),
        ("ok", "ok", _providers(status="unmeasured"), "unmeasured"),
        ("ok", "fail", _providers(status="unmeasured"), "unmeasured"),
    ],
)
def test_verdict_table(ours, public, providers, expected):
    assert verdict(ours, public, providers) == expected
    assert expected in VERDICTS


def test_work_level_is_the_worst_file():
    assert worst_verdict(["redundant", "independent"]) == "independent"
    assert worst_verdict(["redundant", "unmeasured", "independent"]) == "unmeasured"
    assert worst_verdict(["unmeasured", "ff_only"]) == "ff_only"
    assert worst_verdict(["ff_only", "unreachable"]) == "unreachable"
    assert worst_verdict(["redundant"]) == "redundant"
    assert worst_verdict([]) == ""
    assert worst_verdict(["", "bogus"]) == ""
