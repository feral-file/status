"""Public-gateway (backup tier) fetch through the operator-aware pool.

Rotation across operators, route-around on 429 within the same CID, one
more operator on a content failure, ``unmeasured`` when every operator is
cooling, per-operator cooldown released only by a probe of the real
reference, and the per-operator cap per clock hour (fake clock; the fake
time is also the wall clock, so t=0 is an hour boundary; ``window_share``
1.0 here so counts are exact -- the 0.8 default is covered in
test_census_clock_window.py).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
import requests
import responses

import checks
from census import PublicGatewayPool
from config import PublicGateway

POOL = (
    PublicGateway("ipfs.io", "shipyard"),
    PublicGateway("dweb.link", "shipyard"),
    PublicGateway("gateway.pinata.cloud", "pinata"),
    PublicGateway("4everland.io", "4everland"),
)


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def _wall(ft):
    return lambda: datetime.fromtimestamp(ft.now, tz=timezone.utc)


def _pool(gws=POOL, *, probe=None, cooldown=15.0, cooldown_max=600.0, cap=300, ft=None, max_wait=None, spread=False,
          share=1.0, probe_gap=0.0):
    ft = ft or FakeTime()
    pool = PublicGatewayPool(
        gws,
        cooldown_sec=cooldown,
        cooldown_max_sec=cooldown_max,
        probes_per_hour=cap,
        window_share=share,
        probe_min_gap_sec=probe_gap,
        cooldown_probe=probe,
        clock=ft.clock,
        sleeper=ft.sleep,
        max_wait_sec=max_wait,
        spread=spread,
        wall_clock=_wall(ft),
    )
    return pool, ft


def _head(url, status=200, ctype="image/png", clen="10"):
    headers = {"Content-Type": ctype, "Content-Length": clen} if status in (200, 206) else {}
    responses.add(method=responses.HEAD, url=url, status=status, headers=headers)


def _fetch(pool, ref="QmA/img.png", attempts=2, hook=None):
    cfg = __import__("config").Config()
    budgets = checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4)
    return checks.fetch_from_public_gateway(
        ref,
        pool=pool,
        session=requests.Session(),
        cfg=cfg,
        budgets=budgets,
        timeout=(1.0, 1.0),
        accepted_prefixes=("image/",),
        follow_redirects=5,
        attempts=attempts,
        before_request=hook,
    )


# -- pool --


def test_round_robin_never_repeats_an_operator_within_one_cid():
    pool, _ = _pool()
    tried = set()
    picked = []
    while (gw := pool.pick(exclude_operators=tried)) is not None:
        picked.append(gw.host)
        tried.add(gw.operator)
    # One host per operator, in configured order; the second shipyard host
    # is skipped because its operator was already tried.
    assert picked == ["ipfs.io", "gateway.pinata.cloud", "4everland.io"]


def test_round_robin_advances_across_cids():
    pool, _ = _pool()
    first = [pool.pick().host for _ in range(4)]
    assert first == ["ipfs.io", "dweb.link", "gateway.pinata.cloud", "4everland.io"]
    assert pool.pick().host == "ipfs.io"


def test_429_cools_the_whole_operator_and_probe_releases_it():
    released = {"ok": False}
    probes = []

    def probe(host, ref):
        probes.append(host)
        return released["ok"]

    pool, ft = _pool(probe=probe, cooldown=15.0, max_wait=0)
    pool.mark_rate_limited("dweb.link")
    # Every shipyard host is out, even the one that did not answer 429.
    assert [pool.pick().host for _ in range(2)] == ["gateway.pinata.cloud", "4everland.io"]
    assert pool.cooling() == {"shipyard": 15.0}
    ft.now = 16.0
    # Cooldown elapsed but the probe fails: cooldown doubles, still skipped.
    assert pool.pick().host == "gateway.pinata.cloud"
    assert probes == ["ipfs.io"]
    assert pool.cooldowns_extended == 1
    assert round(pool.cooling()["shipyard"]) == 30
    ft.now = 60.0
    released["ok"] = True
    # Rotation continues from 4everland; shipyard is next, its cooldown has
    # elapsed and the probe now passes: back in rotation.
    assert [pool.pick().host for _ in range(2)] == ["4everland.io", "ipfs.io"]
    assert probes == ["ipfs.io", "ipfs.io"]
    assert pool.cooldowns_released == 1
    assert pool.cooling() == {}


def test_cooldown_doubles_per_repeat_and_caps():
    pool, ft = _pool(cooldown=10.0, cooldown_max=25.0, max_wait=0)
    pool.mark_rate_limited("gateway.pinata.cloud")
    assert pool.cooling()["pinata"] == 10.0
    pool.mark_rate_limited("gateway.pinata.cloud")
    assert pool.cooling()["pinata"] == 20.0
    pool.mark_rate_limited("gateway.pinata.cloud")
    assert pool.cooling()["pinata"] == 25.0  # capped
    assert pool.rate_limited == 3


def test_pick_waits_for_the_earliest_cooldown_instead_of_skipping():
    pool, ft = _pool(cooldown=10.0, max_wait=600.0)
    for host in ("ipfs.io", "gateway.pinata.cloud", "4everland.io"):
        pool.mark_rate_limited(host)
    ft.now = 5.0
    pool.mark_rate_limited("4everland.io")  # now cooling 20s from t=5
    gw = pool.pick()
    # Waited until t=10 (shipyard + pinata expire), no probe configured ->
    # time alone releases; shipyard is first in rotation.
    assert gw.host == "ipfs.io"
    assert ft.sleeps == [5.0]
    assert pool.waited_sec == 5.0


def test_pick_gives_up_when_the_wait_would_outlast_the_ceiling():
    pool, ft = _pool(cooldown=100.0, max_wait=30.0)
    for host in ("ipfs.io", "gateway.pinata.cloud", "4everland.io"):
        pool.mark_rate_limited(host)
    assert pool.pick() is None
    assert ft.sleeps == []


def test_all_operators_excluded_returns_none_immediately():
    pool, ft = _pool(max_wait=600.0)
    assert pool.pick(exclude_operators={"shipyard", "pinata", "4everland"}) is None
    assert ft.sleeps == []


def test_budget_refuses_the_n_plus_1th_probe_in_the_hour_and_refills():
    pool, ft = _pool(gws=(PublicGateway("gateway.pinata.cloud", "pinata"),), cap=3, max_wait=0)
    assert [pool.pick().host for _ in range(3)] == ["gateway.pinata.cloud"] * 3
    assert pool.pick() is None  # 4th in the hour refused (no wait allowed)
    ft.now = 3599.0
    assert pool.pick() is None
    ft.now = 3600.0  # at the boundary the previous hour (3) still counts in full
    assert pool.pick() is None
    ft.now = 3601.0  # 3 * (1 - 1/3600) < 3: admitted
    assert pool.pick().host == "gateway.pinata.cloud"


def test_budget_is_per_operator_and_pick_waits_for_refill():
    pool, ft = _pool(cap=1, max_wait=7200.0)
    assert [pool.pick().host for _ in range(3)] == ["ipfs.io", "gateway.pinata.cloud", "4everland.io"]
    # dweb.link shares shipyard's quota: everything is spent; pick waits
    # for the earliest refill (just past the hour boundary) and resumes the rotation.
    gw = pool.pick()
    assert len(ft.sleeps) == 1 and ft.sleeps[0] == pytest.approx(3600.0, abs=0.01)
    assert gw.host == "ipfs.io"


# -- fetch --


@responses.activate
def test_ok_on_first_gateway_records_the_gateway():
    pool, _ = _pool()
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "ipfs.io"
    assert r.cell == "ok:ipfs.io"
    assert pool.ok_by_host["ipfs.io"] == 1


@responses.activate
def test_429_routes_to_another_operator_within_the_same_cid():
    pool, _ = _pool()
    _head("https://ipfs.io/ipfs/QmA/img.png", 429)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "gateway.pinata.cloud"
    assert r.attempts == ["ipfs.io:429"]
    assert pool.cooling().keys() == {"shipyard"}
    # dweb.link was never asked: same operator as the host that 429'd.
    assert not any("dweb.link" in c.request.url for c in responses.calls)


@responses.activate
def test_content_404_tries_one_more_operator_then_fails():
    pool, _ = _pool()
    _head("https://ipfs.io/ipfs/QmA/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 404)
    r = _fetch(pool, attempts=2)
    assert r.status == "fail"
    assert r.cell == "fail:ipfs.io:404;gateway.pinata.cloud:404"
    assert not any("4everland" in c.request.url for c in responses.calls)


@responses.activate
def test_content_404_then_ok_elsewhere_is_ok():
    pool, _ = _pool()
    _head("https://ipfs.io/ipfs/QmA/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "gateway.pinata.cloud"
    assert r.attempts == ["ipfs.io:404"]


@responses.activate
def test_all_operators_cooling_is_unmeasured():
    pool, _ = _pool(max_wait=0)
    for host in ("ipfs.io", "gateway.pinata.cloud", "4everland.io"):
        _head(f"https://{host}/ipfs/QmA/img.png", 429)
    r = _fetch(pool)
    assert r.status == "unmeasured"
    assert r.cell == "unmeasured:ipfs.io:429;gateway.pinata.cloud:429;4everland.io:429"
    assert pool.rate_limited == 3


@responses.activate
def test_one_404_plus_an_operator_we_could_not_ask_is_unmeasured():
    """A single content failure with the other operators rate-limited is an
    incomplete measurement, never a `fail` (a 429 must not become a claim)."""
    pool, _ = _pool(max_wait=0)
    _head("https://ipfs.io/ipfs/QmA/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 429)
    _head("https://4everland.io/ipfs/QmA/img.png", 429)
    r = _fetch(pool, attempts=2)
    assert r.status == "unmeasured"


@responses.activate
def test_every_operator_answered_with_content_failure_is_fail_even_below_attempts():
    pool, _ = _pool(gws=(PublicGateway("gateway.pinata.cloud", "pinata"),), max_wait=0)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 404)
    r = _fetch(pool, attempts=2)
    assert r.status == "fail"


@responses.activate
def test_transport_error_routes_around_without_cooling():
    pool, _ = _pool()
    responses.add(
        method=responses.HEAD,
        url="https://ipfs.io/ipfs/QmA/img.png",
        body=requests.ConnectionError("reset"),
    )
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.status == "ok"
    # dweb.link (same operator, unmocked -> transport) is asked before moving on.
    assert r.attempts == ["ipfs.io:transport", "dweb.link:transport"]
    assert pool.cooling() == {}


@responses.activate
def test_before_request_hook_paces_each_host():
    pool, _ = _pool()
    seen = []
    _head("https://ipfs.io/ipfs/QmA/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 200)
    _fetch(pool, hook=seen.append)
    assert seen == ["ipfs.io", "gateway.pinata.cloud"]


def test_unparseable_reference_fails_without_a_request():
    pool, _ = _pool()
    r = _fetch(pool, ref="")
    assert r.status == "fail" and r.attempts == ["unparseable-ipfs-reference"]


def test_probe_failure_with_zero_cooldown_does_not_spin():
    """Reviewer finding: rate_limit_cooldown_ms: 0 used to re-probe a cooled
    operator in a tight loop. A failed probe now costs >= 1 s of cooldown
    and the operator is skipped for the rest of that pick()."""
    probes = []
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), probe=lambda h, ref: probes.append(h) is None and False,
                     cooldown=0.0, cooldown_max=600.0, max_wait=0)
    pool.mark_rate_limited("ipfs.io")
    assert pool.pick() is None
    assert probes == ["ipfs.io"]
    assert pool.cooling()["shipyard"] == 1.0


def test_pick_waits_for_an_operator_under_probe_instead_of_giving_up():
    """Reviewer finding: with every candidate operator being cooldown-probed
    by another worker, pick() returned None at once. It now polls (real
    clock here: a fake sleeper would burn the deadline instantly)."""
    import threading
    import time as _t
    gate = threading.Event()
    pool = PublicGatewayPool(
        (PublicGateway("ipfs.io", "shipyard"),),
        cooldown_sec=0.0, cooldown_max_sec=600.0, probes_per_hour=300, probe_min_gap_sec=0.0,
        cooldown_probe=lambda h, ref: gate.wait(5) or True, max_wait_sec=60.0, spread=False,
    )
    pool._PROBE_POLL_SEC = 0.02
    pool.mark_rate_limited("ipfs.io")  # cooldown 0: the first pick runs the (blocking) probe
    got = {}
    t1 = threading.Thread(target=lambda: got.setdefault("a", pool.pick()))
    t1.start()
    for _ in range(200):
        if pool._probing:
            break
        _t.sleep(0.005)
    assert pool._probing == {"shipyard"}
    t2 = threading.Thread(target=lambda: got.setdefault("b", pool.pick()))
    t2.start()
    _t.sleep(0.1)
    assert "b" not in got  # still polling, not None
    gate.set()
    t1.join(5); t2.join(5)
    assert got["a"].host == "ipfs.io" and got["b"].host == "ipfs.io"
    assert pool.cooldowns_released == 1


@responses.activate
def test_410_from_two_operators_is_a_content_fail_not_unmeasured():
    """Reviewer finding: 410 was listed as transient, so a file Gone from
    every operator could never reach `fail`. Plan 4.1 counts 410 as content."""
    pool, _ = _pool()
    _head("https://ipfs.io/ipfs/QmA/img.png", 410)
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 410)
    r = _fetch(pool, attempts=2)
    assert r.status == "fail"
    assert r.cell == "fail:ipfs.io:410;gateway.pinata.cloud:410"
    assert pool.cooling() == {}


@responses.activate
def test_terminal_3xx_routes_around_and_is_recorded_on_the_ok_cell():
    """A 30x WITHOUT Location ends the redirect walk with a 3xx in hand (the
    prod-02 2026-09-08 class: a node answering 301 where another served
    200). Not a content failure: next host, no cooldown, and the ok cell
    keeps the evidence."""
    pool, _ = _pool()
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=301)  # no Location
    _head("https://dweb.link/ipfs/QmA/img.png", 200)
    r = _fetch(pool, attempts=2)
    # The operator's OTHER host is asked next: a 301 is one node's opinion.
    assert r.status == "ok" and r.gateway == "dweb.link"
    assert r.attempts == ["ipfs.io:301"]
    assert r.cell == "ok:dweb.link;ipfs.io:301"
    assert pool.cooling() == {}


@responses.activate
def test_3xx_plus_one_content_failure_is_not_a_fail():
    pool, _ = _pool(max_wait=0)
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=301)  # no Location
    responses.add(method=responses.HEAD, url="https://dweb.link/ipfs/QmA/img.png", status=302)  # no Location
    _head("https://gateway.pinata.cloud/ipfs/QmA/img.png", 403)
    _head("https://4everland.io/ipfs/QmA/img.png", 429)
    r = _fetch(pool, attempts=2)
    assert r.status == "unmeasured"  # one real content answer + inconclusive ones


def test_per_operator_budget_overrides_the_pool_default():
    gws = (
        PublicGateway("ipfs.io", "shipyard", 2),
        PublicGateway("dweb.link", "shipyard"),       # shares shipyard's 2
        PublicGateway("gateway.pinata.cloud", "pinata", 1),
        PublicGateway("4everland.io", "4everland"),   # pool default
    )
    pool, ft = _pool(gws=gws, cap=3, max_wait=0)
    assert (pool.cap_for("shipyard"), pool.cap_for("pinata"), pool.cap_for("4everland")) == (2, 1, 3)
    picked = []
    while (gw := pool.pick()) is not None:
        picked.append(gw.host)
    assert picked.count("gateway.pinata.cloud") == 1
    assert picked.count("ipfs.io") + picked.count("dweb.link") == 2
    assert picked.count("4everland.io") == 3


def test_per_operator_budget_takes_the_smallest_explicit_value():
    gws = (PublicGateway("ipfs.io", "shipyard", 5), PublicGateway("dweb.link", "shipyard", 2))
    pool, _ = _pool(gws=gws, cap=300)
    assert pool.cap_for("shipyard") == 2


@responses.activate
def test_redirect_budget_exhaustion_is_a_labelled_content_failure():
    """Reviewer M1: budget exhaustion carries the last 3xx as its status; it
    must not hide behind the terminal-HEAD 3xx rule, and two operators
    looping is a verdict (fail), not a permanently unmeasured CID."""
    pool, _ = _pool()
    for host in ("ipfs.io", "dweb.link", "gateway.pinata.cloud"):
        # Self-redirect: every hop lands on the same URL until the budget runs out.
        responses.add(method=responses.HEAD, url=f"https://{host}/ipfs/QmA/img.png", status=301,
                      headers={"Location": f"https://{host}/ipfs/QmA/img.png"})
    cfg_budget = 3
    import checks as _c
    r = _c.fetch_from_public_gateway(
        "QmA/img.png", pool=pool, session=requests.Session(), cfg=__import__("config").Config(),
        budgets=_c.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
        timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=cfg_budget, attempts=2,
    )
    assert r.status == "fail"
    assert r.cell == "fail:ipfs.io:redirect-budget;gateway.pinata.cloud:redirect-budget"


def test_unsafe_redirect_is_inconclusive_for_that_host_only():
    pool, _ = _pool(max_wait=0)
    with responses.RequestsMock() as rsps:
        rsps.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=302,
                 headers={"Location": "http://127.0.0.1/evil"})
        rsps.add(method=responses.HEAD, url="https://dweb.link/ipfs/QmA/img.png", status=200,
                 headers={"Content-Type": "image/png", "Content-Length": "10"})
        r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "dweb.link"
    assert r.attempts == ["ipfs.io:unsafe-redirect"]


@responses.activate
def test_transport_error_on_one_host_still_asks_the_operators_other_host():
    pool, _ = _pool(max_wait=0)
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", body=requests.ConnectionError("reset"))
    _head("https://dweb.link/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "dweb.link"


@responses.activate
def test_one_probe_is_one_request_and_a_redirect_adds_one():
    """The terminal response of the redirect walk is judged directly."""
    pool, _ = _pool()
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=301,
                  headers={"Location": "https://bafy.ipfs.dweb.link/img.png"})
    responses.add(method=responses.HEAD, url="https://bafy.ipfs.dweb.link/img.png", status=200,
                  headers={"Content-Type": "image/png", "Content-Length": "10"})
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "ipfs.io"
    assert [c.request.url for c in responses.calls] == [
        "https://ipfs.io/ipfs/QmA/img.png", "https://bafy.ipfs.dweb.link/img.png"]


@responses.activate
def test_405_on_the_terminal_response_still_falls_back_to_range_get():
    pool, _ = _pool()
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=405)
    responses.add(method=responses.GET, url="https://ipfs.io/ipfs/QmA/img.png", status=206,
                  body=b"x", headers={"Content-Type": "image/png", "Content-Length": "1"})
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "ipfs.io"
    assert [c.request.method for c in responses.calls] == ["HEAD", "GET"]


def test_describe_reports_each_operator_state():
    pool, ft = _pool(cooldown=30.0, cap=2, max_wait=0)
    pool.pick(); pool.pick()                    # ipfs.io, dweb.link -> shipyard budget spent
    pool.mark_rate_limited("gateway.pinata.cloud")
    d = pool.describe()
    assert "shipyard=budget 2/2" in d
    assert "pinata=cooling 30s" in d
    assert "4everland=ok 0/2" in d


# -- pool events --


def _epool(events=None, **kw):
    kw.setdefault("cooldown", 15.0); kw.setdefault("cap", 300); kw.setdefault("max_wait", 0); kw.setdefault("spread", False)
    ft = FakeTime()
    pool = PublicGatewayPool(
        kw.pop("gws", POOL), cooldown_sec=kw["cooldown"], cooldown_max_sec=600.0, probes_per_hour=kw["cap"],
        window_share=1.0, probe_min_gap_sec=0.0,
        clock=ft.clock, sleeper=ft.sleep, max_wait_sec=kw["max_wait"], wall_clock=_wall(ft),
        event_sink=(events.append if events is not None else None), spread=kw["spread"],
    )
    return pool, ft


def test_rate_limited_event_names_the_host_and_the_episode():
    events = []
    pool, ft = _epool(events)
    pool.mark_rate_limited("ipfs.io")
    pool.mark_rate_limited("dweb.link")  # same operator, still cooling: same episode
    ev = [e for e in events if e["event"] == "rate_limited"]
    assert ev[0]["operator"] == "shipyard" and ev[0]["host"] == "ipfs.io"
    assert ev[0]["already_cooling"] is False and ev[0]["cooldown_s"] == 15
    assert ev[1]["already_cooling"] is True and ev[1]["cooldown_s"] == 30
    assert set(ev[0]) == {"t", "event", "operator", "host", "already_cooling", "cooldown_s", "retry_after_s", "learned_cap"}


def test_429_while_awaiting_the_release_probe_is_the_same_episode():
    """Between cooldown expiry and a successful release probe the operator
    is still in the same episode."""
    events = []
    pool, ft = _epool(events, cap=300, cooldown=15.0)
    pool._probe = lambda host, ref: False  # release probe keeps failing
    pool.mark_rate_limited("ipfs.io")
    ft.now = 16.0
    pool.pick(exclude_operators={"pinata", "4everland"})  # runs the (failing) probe: cooldown extended
    assert events[-1]["event"] == "cooldown_extended" and events[-1]["host"] == "ipfs.io"
    pool.mark_rate_limited("dweb.link")                  # in-flight 429 during the same episode
    assert events[-1]["already_cooling"] is True


def test_release_event_names_the_probed_host():
    events = []
    pool, ft = _epool(events, cap=300, cooldown=15.0)
    pool.mark_rate_limited("ipfs.io")
    ft.now = 100.0
    pool._probe = lambda host, ref: True
    pool.pick(exclude_operators={"pinata", "4everland"})  # release at t=100
    rel = [e for e in events if e["event"] == "cooldown_release"][-1]
    assert rel["operator"] == "shipyard" and rel["host"] == "ipfs.io"


def test_describe_shows_the_effective_cap():
    pool, ft = _epool(cap=300)
    assert "shipyard=ok 0/300" in pool.describe()
    pool.mark_rate_limited("ipfs.io")  # at zero usage: not a measurement, nothing learned
    ft.now = 20.0
    assert "shipyard=ok 0/300" in pool.describe()
    for _ in range(90):
        pool.pick(exclude_operators={"pinata", "4everland"})
    pool.mark_rate_limited("ipfs.io")  # at 90 (>= 20% of 300): learned
    ft.now = 60.0
    assert "shipyard=budget 90/90" in pool.describe()


# -- prod-02 2026-09-09 03:00: 429 must not strand a CID on a dead sibling operator --


@responses.activate
def test_429_waits_for_the_same_operators_release_instead_of_the_dead_other_operator():
    """Two operators, pinata cooling for a long time. ipfs.io answers 429:
    the CID must wait for SHIPYARD's release and then be served by dweb.link,
    not wait out pinata's cooldown and end unmeasured."""
    gws = (PublicGateway("ipfs.io", "shipyard"), PublicGateway("dweb.link", "shipyard"),
           PublicGateway("gateway.pinata.cloud", "pinata"))
    ft = FakeTime()
    probes = []
    pool = PublicGatewayPool(gws, cooldown_sec=15.0, cooldown_max_sec=600.0, probes_per_hour=300, window_share=1.0,
                             probe_min_gap_sec=0.0, cooldown_probe=lambda h, ref: probes.append(h) is None and True,
                             clock=ft.clock, sleeper=ft.sleep, max_wait_sec=600.0, spread=False, wall_clock=_wall(ft))
    pool.mark_rate_limited("gateway.pinata.cloud")
    for _ in range(6):  # pinata deep in its cooldown ladder (~10 min)
        ft.now += 1.0; pool._extend_locked("pinata")
    _head("https://ipfs.io/ipfs/QmA/img.png", 429)
    _head("https://dweb.link/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.status == "ok" and r.gateway == "dweb.link"
    assert r.attempts == ["ipfs.io:429"]
    assert probes == ["dweb.link"]            # shipyard re-probed (via its other host) with the real ref and released
    assert ft.sleeps and max(ft.sleeps) <= 16  # waited shipyard's 15 s, not pinata's minutes


def test_failed_release_probe_waits_for_the_new_cooldown_then_retries():
    outcomes = iter([False, True])
    probes = []
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), cooldown=10.0,
                     probe=lambda h, ref: probes.append(h) is None and next(outcomes), max_wait=600.0)
    pool.mark_rate_limited("ipfs.io")
    ft.now = 11.0
    gw = pool.pick()                          # probe fails (cooldown -> 20 s), waits, probe passes
    assert gw.host == "ipfs.io"
    assert probes == ["ipfs.io", "ipfs.io"]
    assert pool.cooldowns_extended == 1 and pool.cooldowns_released == 1


def test_describe_shows_awaiting_release_after_the_cooldown_elapsed():
    pool, ft = _pool(cooldown=15.0, probe=lambda h, ref: False, max_wait=0)
    pool.mark_rate_limited("ipfs.io")
    ft.now = 20.0
    assert "shipyard=awaiting-release" in pool.describe()


def test_spread_paces_the_budget_across_the_hour():
    """cap 6 per hour -> one probe per 600 s; the budget is no longer burnt
    in the first minutes."""
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), cap=6, max_wait=3600.0, spread=True)
    times = []
    for _ in range(6):
        pool.pick(); times.append(ft.now)
    assert times == [0.0, 600.0, 1200.0, 1800.0, 2400.0, 3000.0]
    # Pacing sleeps are accounted separately from throttling.
    assert pool.paced_sec == 3000.0 and pool.waited_sec == 0.0
    pool.pick()  # 7th: the HOUR is spent -> a budget wait until just past the boundary, not pacing
    assert pool.waited_sec == pytest.approx(600.0, abs=0.01)


def test_release_probe_does_not_consume_a_pacing_slot():
    """Reviewer: the CID that triggers the release must not wait a full extra
    interval because the probe took the slot."""
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), cap=600, cooldown=15.0,
                     probe=lambda h, ref: True, max_wait=600.0, spread=True)
    pool.pick()                     # t=0, next paced slot t=6 (the 429 below floors the cap at 120: slot 30)
    pool.mark_rate_limited("ipfs.io")
    ft.now = 31.0
    gw = pool.pick()                # probe releases at t=31; the pick itself follows at once
    assert gw.host == "ipfs.io" and ft.now == 31.0
    assert pool.cooldowns_released == 1


def test_describe_shows_paced_state():
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), cap=6, max_wait=0, spread=True)
    pool.pick()
    assert pool.describe() == "shipyard=paced 1/6"
    ft.now = 600.0
    assert pool.describe() == "shipyard=ok 1/6"


def test_pacing_wait_is_not_subject_to_the_cooldown_deadline():
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), cap=6, max_wait=0, spread=True)
    assert pool.pick().host == "ipfs.io"
    assert pool.pick().host == "ipfs.io"   # waited 600 s of pacing despite max_wait 0
    assert ft.now == 600.0 and pool.paced_sec == 600.0


def test_pacing_exemption_from_the_deadline_stops_after_one_window():
    """Reviewer: a worker that keeps losing the slot race must not pace forever
    past max_wait; after one window's worth of pacing the deadline applies."""
    pool, ft = _pool(gws=(PublicGateway("ipfs.io", "shipyard"),), cap=2, max_wait=0, spread=True)
    pool.pick()                     # t=0; next slot t=1800
    # Simulate another worker always winning the slot: advance _last_charge
    # whenever this worker wakes, by wrapping the sleeper.
    real_sleep = ft.sleep
    def racing_sleep(s):
        real_sleep(s)
        pool._last_charge["shipyard"] = ft.now  # someone else took the slot
    pool._sleep = racing_sleep
    assert pool.pick() is None      # paced 1800 s (one window is 3600), then the deadline applies
    assert pool.paced_sec <= 3600.0 + 1800.0
