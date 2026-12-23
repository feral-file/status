"""Backup-tier pacing: the clock-hour sliding-window model of
docs/plan-tiered-gateway-pool.md section 7.

admit iff prev * (1 - t/3600) + cur < share * L; L learned downward from a
429; Retry-After honoured; at most one release probe per gap; requests
counted per HTTP request (redirect hops); per-hour counts persisted across
runs so inherited debt is drained first.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import requests
import responses

import checks
from census import PublicGatewayPool
from config import Config, PublicGateway
from gateways import UsageStore


class FakeTime:
    def __init__(self, start=0.0):
        self.now = start
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), *, cap=100, share=0.8, ft=None, max_wait=0, spread=False,
          probe=None, probe_gap=300.0, usage=None, events=None, cooldown=15.0):
    ft = ft or FakeTime()
    pool = PublicGatewayPool(
        gws, cooldown_sec=cooldown, cooldown_max_sec=600.0, probes_per_hour=cap, window_share=share,
        probe_min_gap_sec=probe_gap, cooldown_probe=probe, clock=ft.clock, sleeper=ft.sleep,
        max_wait_sec=max_wait, spread=spread, usage=usage,
        wall_clock=lambda: datetime.fromtimestamp(ft.now, tz=timezone.utc),
        event_sink=(events.append if events is not None else None),
    )
    return pool, ft


def _drain(pool):
    n = 0
    while pool.pick() is not None:
        n += 1
    return n


def test_share_of_the_cap_is_what_the_hour_admits():
    pool, ft = _pool(cap=100, share=0.8)
    assert pool.effective_cap("shipyard") == 80
    assert _drain(pool) == 80
    assert "shipyard=budget 80/80" in pool.describe()


def test_previous_hour_debt_decays_linearly_into_the_next_hour():
    """Spend 80 at t=0; at the next boundary prev=80 counts in full and
    decays with t/3600: the first admission is at t' > 3600 * (1 - 80/80) = 0,
    i.e. just past the boundary; after 40 more the estimate 80(1-t/W)+40 < 80
    needs t > 1800."""
    pool, ft = _pool(cap=100, share=0.8, max_wait=0)
    assert _drain(pool) == 80
    pool._max_wait = 7200.0
    pool.pick()                                   # waits for the boundary
    assert ft.sleeps[-1] == pytest.approx(3600.0, abs=0.01)
    ft.now = 3600.5
    # est = 80 * (1 - 0.5/3600) + 1 = 80.99 -> refused; would need t' with 80(1-t'/W) + 1 < 80 -> t' > 45 s
    ft.sleeps.clear()
    gw = pool.pick()
    assert gw is not None and ft.sleeps and ft.sleeps[0] == pytest.approx(45.0 - 0.5, abs=0.01)


def test_429_learns_a_lower_cap_from_the_estimate_and_never_raises_it_again():
    events = []
    pool, ft = _pool(cap=100, share=1.0, events=events)
    for _ in range(40):
        pool.pick()
    pool.mark_rate_limited("ipfs.io")
    assert pool.effective_cap("shipyard") == 40 and events[-1]["learned_cap"] == 40
    ft.now = 20.0  # cooldown over (15 s), no probe configured
    for _ in range(10):
        pool.pick()  # nothing: cur=40 >= 40
    assert pool.describe().startswith("shipyard=budget 40/40")
    # A later, lower observation lowers it further; a higher one does not raise it.
    ft.now = 7200.0
    for _ in range(30):
        pool.pick()
    pool.mark_rate_limited("ipfs.io")
    assert pool.effective_cap("shipyard") == 30
    ft.now = 3 * 3600.0 + 1800.0  # prev=30 has decayed to 15: room for 15 more, then a 429 at 30 again
    admitted = sum(1 for _ in range(30) if pool.pick() is not None)
    assert admitted == 15
    pool.mark_rate_limited("ipfs.io")
    assert pool.effective_cap("shipyard") == 30


def test_a_429_below_the_learning_threshold_teaches_nothing():
    """A foreign 429 (another source on the same IP, a fresh block) at low
    usage is not a measurement: the cap stays, only the cooldown applies."""
    pool, ft = _pool(cap=100, share=1.0)
    pool.mark_rate_limited("ipfs.io")  # at usage 0
    assert pool.effective_cap("shipyard") == 100 and pool.cooling()["shipyard"] == 15.0
    ft.now = 20.0
    for _ in range(19):
        pool.pick()
    pool.mark_rate_limited("ipfs.io")  # at 19 < 20% of 100: still nothing
    assert pool.effective_cap("shipyard") == 100
    ft.now = 40.0
    pool.pick()
    pool.mark_rate_limited("ipfs.io")  # at 20: a measurement
    assert pool.effective_cap("shipyard") == 20


def test_retry_after_lengthens_the_backup_cooldown():
    pool, ft = _pool(cap=100)
    pool.mark_rate_limited("ipfs.io", retry_after=900.0)
    assert pool.cooling()["shipyard"] == 900.0


def test_release_probe_at_most_once_per_gap():
    probes = []
    pool, ft = _pool(cap=100, share=1.0, probe=lambda h, ref: probes.append(ft.now) is None and False,
                     probe_gap=300.0, cooldown=1.0, max_wait=0)
    pool.mark_rate_limited("ipfs.io")
    ft.now = 2.0
    assert pool.pick() is None and probes == [2.0]        # first probe, fails -> cooldown 2 s
    ft.now = 10.0
    assert pool.pick() is None and probes == [2.0]        # cooldown over, but inside the gap: no probe
    assert pool.describe() == "shipyard=awaiting-release"
    ft.now = 302.0
    assert pool.pick() is None and probes == [2.0, 302.0]  # gap elapsed: one more probe


@responses.activate
def test_redirect_hops_count_against_the_hour():
    pool, ft = _pool(cap=100, share=1.0)
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=301,
                  headers={"Location": "https://ipfs.io/ipfs/QmA/img.png?x"})
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png?x", status=200,
                  headers={"Content-Type": "image/png", "Content-Length": "10"})
    r = checks.fetch_from_public_gateway(
        "QmA/img.png", pool=pool, session=requests.Session(), cfg=Config(),
        budgets=checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
        timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=5,
    )
    assert r.status == "ok"
    assert "shipyard=ok 2/100" in pool.describe()  # pick charged 1, the hop 1 more


def test_per_hour_counts_persist_and_inherited_debt_is_drained_first(tmp_path):
    path = tmp_path / "usage.json"
    ft = FakeTime(start=1_000_000.0)  # some hour in 1970; boundaries every 3600
    pool, _ = _pool(cap=100, share=1.0, ft=ft, usage=UsageStore(path))
    for _ in range(90):
        pool.pick()
    pool.mark_rate_limited("ipfs.io")  # learned cap 90
    pool.flush_usage()
    data = json.loads(path.read_text())
    op = data["operators"]["shipyard"]
    assert op["cur"] == 90 and op["prev"] == 0 and op["learned_cap"] == 90 and op["config_cap"] == 100
    # A resume in the same hour continues the count: nothing admitted.
    ft2 = FakeTime(start=ft.now + 60.0)
    pool2, _ = _pool(cap=100, share=1.0, ft=ft2, usage=UsageStore(path))
    assert pool2.effective_cap("shipyard") == 90 and pool2.pick() is None
    # A resume in the NEXT hour inherits the 90 as prev and drains it first.
    ft3 = FakeTime(start=(ft.now - ft.now % 3600) + 3600.0 + 1.0)
    pool3, _ = _pool(cap=100, share=1.0, ft=ft3, usage=UsageStore(path))
    assert _drain(pool3) == 1 and ft3.sleeps == []  # est = 90 * (1 - 1/3600) = 89.97 < 90 -> exactly one admitted
    # Two hours later nothing is inherited; the learned cap still applies (same config, < 1 day old).
    ft4 = FakeTime(start=ft.now + 3 * 3600.0)
    pool4, _ = _pool(cap=100, share=1.0, ft=ft4, usage=UsageStore(path))
    assert pool4.effective_cap("shipyard") == 90 and _drain(pool4) == 90
    # A changed config cap discards the learned value but NOT the hour's real debt.
    ft5 = FakeTime(start=ft.now + 60.0)
    pool5, _ = _pool(cap=120, share=1.0, ft=ft5, usage=UsageStore(path))
    assert pool5.effective_cap("shipyard") == 120 and _drain(pool5) == 30  # 90 already spent this hour
    # A learned cap older than a day expires.
    pool6, _ = _pool(cap=100, share=1.0, ft=FakeTime(start=ft.now + 30 * 3600.0), usage=UsageStore(path))
    assert pool6.effective_cap("shipyard") == 100


def test_release_probe_reports_its_redirect_hops():
    pool, ft = _pool(cap=100, share=1.0, probe=lambda h, ref: (True, 2), probe_gap=0.0, cooldown=1.0, max_wait=0)
    pool.mark_rate_limited("ipfs.io")
    ft.now = 2.0
    assert pool.pick() is not None
    assert "shipyard=ok 3/100" in pool.describe()  # probe (2 requests) + the pick


def test_describe_shows_inherited_debt():
    pool, ft = _pool(cap=100, share=1.0)
    assert _drain(pool) == 100
    ft.now = 3600.0 + 1800.0
    assert pool.pick() is not None  # est 50 < 100
    assert pool.describe() == "shipyard=ok 51/100"


def test_spread_uses_the_effective_cap():
    pool, ft = _pool(cap=100, share=0.5, spread=True, max_wait=3600.0)
    pool.pick(); pool.pick()
    assert ft.now == pytest.approx(72.0)  # 3600 / 50


def test_a_spent_hour_is_waited_for_with_the_production_default_deadline():
    """HIGH review finding: max_wait_sec defaults to the 429 cooldown ceiling
    (10 min), far below an hour, so a spent hour used to return None at once
    and race through the CIDs as unmeasured. A quota wait is never a reason
    to drop the CID."""
    ft = FakeTime()
    pool = PublicGatewayPool(
        (PublicGateway("ipfs.io", "shipyard"),), cooldown_sec=15.0, cooldown_max_sec=600.0,
        probes_per_hour=100, window_share=1.0, probe_min_gap_sec=0.0,
        clock=ft.clock, sleeper=ft.sleep, spread=False,        # max_wait_sec left at its default
        wall_clock=lambda: datetime.fromtimestamp(ft.now, tz=timezone.utc),
    )
    assert _drain_n(pool, 100) == 100
    gw = pool.pick()                                          # the hour is spent: wait past the boundary
    assert gw is not None and ft.sleeps and ft.sleeps[0] == pytest.approx(3600.0, abs=0.01)
    assert pool.waited_sec == pytest.approx(3600.0, abs=0.01)
    # ... but a COOLDOWN longer than the ceiling still gives the CID up.
    pool.mark_rate_limited("ipfs.io", retry_after=1200.0)
    ft.sleeps.clear()
    assert pool.pick() is None and ft.sleeps == []


def _drain_n(pool, n):
    got = 0
    for _ in range(n):
        if pool.pick() is None:
            break
        got += 1
    return got


def test_a_backward_wall_clock_step_never_reopens_a_spent_hour():
    pool, ft = _pool(cap=100, share=1.0)
    ft.now = 3000.0
    assert _drain(pool) == 100
    ft.now = 1100.0  # NTP stepped the wall clock back into the previous hour
    assert pool.pick() is None and "shipyard=budget 100/100" in pool.describe()
    ft.now = 3601.0  # forward again: the next hour rolls as usual
    assert pool.pick() is not None
