"""Tiered public fetch: a dedicated (primary) gateway first, the public
gateways as backups. docs/plan-tiered-gateway-pool.md sections 2-6, 9."""

from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timezone

import pytest
import requests
import responses

import checks
import config as config_module
from census import PublicGatewayPool, _TokenScanner, run_census
from config import CensusConfig, Config, FF_PEER_IDS, PublicGateway
from discovery import TokenRef
from gateways import Allowance, Gateway, UsageStore, billing_period

PRIMARY = "ff-test.myfilebase.com"
ENV = "CENSUS_GATEWAY_AUTH_FILEBASE"
FF = FF_PEER_IDS[0]


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def _primary(**kw) -> Gateway:
    kw.setdefault("headers", {"Authorization": "Basic abc=="})
    kw.setdefault("allowance", Allowance(monthly_requests=1_000_000, monthly_egress_bytes=1 << 30))
    return Gateway(PRIMARY, "filebase", tier="primary", **kw)


def _pool(*gws, ft=None, usage=None, margin=0.85, wall=None, max_wait=0, events=None):
    ft = ft or FakeTime()
    pool = PublicGatewayPool(
        gws or (_primary(), PublicGateway("ipfs.io", "shipyard"), PublicGateway("dweb.link", "shipyard"),
                PublicGateway("gateway.pinata.cloud", "pinata")),
        cooldown_sec=15.0, cooldown_max_sec=600.0, probes_per_hour=300, window_share=1.0, probe_min_gap_sec=0.0,
        clock=ft.clock, sleeper=ft.sleep, max_wait_sec=max_wait, spread=False,
        allowance_margin=margin, usage=usage,
        wall_clock=wall or (lambda: datetime(2026, 9, 10, tzinfo=timezone.utc)),
        event_sink=(events.append if events is not None else None),
    )
    return pool, ft


def _head(url, status=200, ctype="image/png", clen="10", **headers):
    h = {"Content-Type": ctype, "Content-Length": clen} if status in (200, 206) else {}
    h.update(headers)
    responses.add(method=responses.HEAD, url=url, status=status, headers=h)


def _fetch(pool, ref="QmA/img.png", attempts=2):
    return checks.fetch_from_public_gateway(
        ref, pool=pool, session=requests.Session(), cfg=Config(),
        budgets=checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
        timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=5, attempts=attempts,
    )


P_URL = f"https://{PRIMARY}/ipfs/QmA/img.png"


# -- fetch algorithm (plan section 3) --


@responses.activate
def test_primary_ok_never_asks_a_backup_and_is_accounted():
    pool, _ = _pool()
    _head(P_URL, 200)
    r = _fetch(pool)
    assert r.cell == f"ok:{PRIMARY}"
    assert [c.request.url for c in responses.calls] == [P_URL]
    assert responses.calls[0].request.headers["Authorization"] == "Basic abc=="
    gw = pool.gateway_for(PRIMARY)
    assert gw.allowance.requests == 1 and gw.allowance.egress_bytes > 20
    assert pool.describe().startswith("primary: filebase=ok 1/850,000 req ")
    assert "| backup: pinata=ok 0/300 shipyard=ok 0/300" in pool.describe()


@responses.activate
def test_primary_content_failure_gets_one_backup_second_opinion():
    events = []
    pool, _ = _pool(events=events)
    _head(P_URL, 404)
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.cell == f"ok:ipfs.io;{PRIMARY}:404"
    assert not any("pinata" in c.request.url or "dweb" in c.request.url for c in responses.calls)
    so = [e for e in events if e["event"] == "primary_second_opinion"]
    assert so and so[0]["host"] == PRIMARY and so[0]["backup"] == "ipfs.io" and so[0]["backup_kind"] == "ok"


@responses.activate
def test_primary_and_backup_content_failures_are_a_fail():
    pool, _ = _pool()
    _head(P_URL, 404)
    _head("https://ipfs.io/ipfs/QmA/img.png", 410)
    r = _fetch(pool)
    assert r.status == "fail" and r.cell == f"fail:{PRIMARY}:404;ipfs.io:410"


@responses.activate
def test_primary_404_with_no_backup_available_is_unmeasured_not_fail():
    """Decision 9.3: one gateway's 404 with nobody else asked is not a verdict."""
    events = []
    pool, ft = _pool(events=events)
    pool.mark_rate_limited("ipfs.io"); pool.mark_rate_limited("gateway.pinata.cloud")  # every backup cooling
    _head(P_URL, 404)
    r = _fetch(pool)
    assert r.status == "unmeasured" and r.cell == f"unmeasured:{PRIMARY}:404"
    assert ft.sleeps == []  # the second opinion never waits for a cooldown
    assert events[-1]["event"] == "primary_second_opinion" and events[-1]["backup_kind"] == "unavailable"


@responses.activate
def test_second_opinion_never_waits_for_pacing_or_budget():
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard", 1))
    pool.pick()  # shipyard's whole budget (1) is spent
    _head(P_URL, 404)
    r = _fetch(pool)
    assert r.status == "unmeasured" and ft.sleeps == []


@responses.activate
def test_gateway_refusal_opens_the_circuit_and_the_cid_goes_to_backups():
    events = []
    pool, ft = _pool(events=events)
    _head(P_URL, 403)
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.cell == f"ok:ipfs.io;{PRIMARY}:403"
    ev = [e for e in events if e["event"] == "primary_circuit_open"]
    assert ev and ev[0]["host"] == PRIMARY and ev[0]["status"] == 403 and ev[0]["cooldown_s"] == 300
    assert pool.primaries() == [] and "filebase=circuit-open 5m" in pool.describe()
    # Next CID while open: backups only, primary never asked.
    responses.calls.reset()
    _head("https://dweb.link/ipfs/QmB/x.png", 200)
    r2 = _fetch(pool, ref="QmB/x.png")
    assert r2.cell == "ok:dweb.link" and not any(PRIMARY in c.request.url for c in responses.calls)


@responses.activate
def test_circuit_closes_on_the_first_content_level_answer_after_the_cooldown():
    """Half-open: the next fetch after the cooldown IS the release probe; a
    404 closes the circuit too (the gateway is answering), a second refusal
    doubles the cooldown."""
    events = []
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), events=events)  # one backup: no rotation
    _head(P_URL, 429)
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    _fetch(pool)
    ft.now = 301.0
    assert pool.gateway_for(PRIMARY).circuit.awaiting_release(301.0)  # (primaries() itself would take the half-open slot)
    _head(f"https://{PRIMARY}/ipfs/QmB/x.png", 404)
    _head("https://ipfs.io/ipfs/QmB/x.png", 200)
    r = _fetch(pool, ref="QmB/x.png")
    assert r.cell == f"ok:ipfs.io;{PRIMARY}:404"
    assert [e["event"] for e in events if e["event"].startswith("primary_circuit")] == ["primary_circuit_open", "primary_circuit_close"]
    # A refusal in the half-open state reopens with a doubled cooldown.
    _head(f"https://{PRIMARY}/ipfs/QmC/x.png", 403)
    _head("https://ipfs.io/ipfs/QmC/x.png", 200)
    pool.gateway_for(PRIMARY).circuit.length = None  # fresh episode after the close
    _fetch(pool, ref="QmC/x.png")
    ft.now = 602.0
    _head(f"https://{PRIMARY}/ipfs/QmD/x.png", 403)
    _head("https://ipfs.io/ipfs/QmD/x.png", 200)
    _fetch(pool, ref="QmD/x.png")
    opens = [e for e in events if e["event"] == "primary_circuit_open"]
    assert [e["cooldown_s"] for e in opens] == [300, 300, 600]


@responses.activate
def test_retry_after_is_honoured_by_the_primary_circuit():
    events = []
    pool, ft = _pool(events=events)
    responses.add(method=responses.HEAD, url=P_URL, status=429, headers={"Retry-After": "1200"})
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    _fetch(pool)
    ev = [e for e in events if e["event"] == "primary_circuit_open"][0]
    assert ev["retry_after_s"] == 1200.0 and ev["cooldown_s"] == 1200
    ft.now = 1199.0
    assert pool.primaries() == []
    ft.now = 1201.0
    assert [g.host for g in pool.primaries()] == [PRIMARY]


@responses.activate
def test_transport_errors_open_the_circuit_only_after_the_threshold():
    """A slow network fetch is not the gateway refusing us: five in a row
    (default) open the circuit, an answer in between resets the count."""
    events = []
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), events=events)  # one backup: no rotation
    responses.add(method=responses.HEAD, url=P_URL, body=requests.ConnectionError("reset"))
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    assert _fetch(pool).cell == f"ok:ipfs.io;{PRIMARY}:transport"
    assert pool.primaries() and not [e for e in events if e["event"] == "primary_circuit_open"]
    _head(f"https://{PRIMARY}/ipfs/QmB/x.png", 200)
    assert _fetch(pool, ref="QmB/x.png").cell == f"ok:{PRIMARY}"  # counter reset by an answer
    for i in range(5):
        ref = f"QmT{i}/x.png"
        responses.add(method=responses.HEAD, url=f"https://{PRIMARY}/ipfs/{ref}", body=requests.ConnectionError("reset"))
        _head(f"https://ipfs.io/ipfs/{ref}", 200)
        _fetch(pool, ref=ref)
        if i < 4:
            assert pool.primaries(), f"opened after {i + 1} transport errors"
    assert [e["reason"] for e in events if e["event"] == "primary_circuit_open"] == ["transport"]
    assert pool.primaries() == []


@responses.activate
def test_allowance_exhaustion_is_predicted_and_the_census_continues_on_backups():
    events = []
    pool, _ = _pool(_primary(allowance=Allowance(monthly_requests=10, monthly_egress_bytes=1 << 30)),
                    PublicGateway("ipfs.io", "shipyard"), margin=0.5, events=events)
    for i in range(5):
        _head(f"https://{PRIMARY}/ipfs/Qm{i}/x.png", 200)
        assert _fetch(pool, ref=f"Qm{i}/x.png").cell == f"ok:{PRIMARY}"
    assert pool.primaries() == []  # 5 >= 0.5 x 10: marked unavailable before the provider says no
    assert [e for e in events if e["event"] == "primary_exhausted"][0]["counter"] == "requests"
    assert "filebase=exhausted (requests)" in pool.describe()
    _head("https://ipfs.io/ipfs/QmZ/x.png", 200)
    assert _fetch(pool, ref="QmZ/x.png").cell == "ok:ipfs.io"
    assert pool.primary_report() == [f"filebase ({PRIMARY}): exhausted (requests) 5/5 req 0.0MB/536.87MB"] or pool.primary_report()[0].startswith("filebase (")


@responses.activate
def test_egress_counts_headers_redirect_hops_and_the_range_get_byte():
    pool, _ = _pool()
    responses.add(method=responses.HEAD, url=P_URL, status=301, headers={"Location": f"https://{PRIMARY}/ipfs/QmA/img.png?x"})
    responses.add(method=responses.HEAD, url=f"https://{PRIMARY}/ipfs/QmA/img.png?x", status=405)
    responses.add(method=responses.GET, url=f"https://{PRIMARY}/ipfs/QmA/img.png?x", status=206, body=b"x",
                  headers={"Content-Type": "image/png", "Content-Length": "1"})
    assert _fetch(pool).cell == f"ok:{PRIMARY}"
    a = pool.gateway_for(PRIMARY).allowance
    assert a.requests == 3 and a.egress_bytes > 1
    # Same host on every hop here, so every hop carried the credential.
    assert all(c.request.headers.get("Authorization") == "Basic abc==" for c in responses.calls)


# -- allowance + persistence (plan section 4) --


def test_billing_period_and_rollover():
    assert billing_period(datetime(2026, 9, 10, tzinfo=timezone.utc), 1) == "2026-09-01"
    assert billing_period(datetime(2026, 9, 10, tzinfo=timezone.utc), 15) == "2026-08-15"
    assert billing_period(datetime(2026, 1, 3, tzinfo=timezone.utc), 9) == "2025-12-09"
    a = Allowance(monthly_requests=100, monthly_egress_bytes=1000, billing_day=9)
    assert a.roll(datetime(2026, 9, 10, tzinfo=timezone.utc)) and a.period == "2026-09-09"
    a.charge(90, 10)
    assert a.exhausted() == "requests"
    assert not a.roll(datetime(2026, 10, 8, tzinfo=timezone.utc))   # still the same period
    assert a.roll(datetime(2026, 10, 9, tzinfo=timezone.utc)) and a.requests == 0 and a.exhausted() == ""
    a.charge(1, 900)
    assert a.exhausted() == "egress"


def test_usage_persists_across_runs_and_resets_on_a_new_period(tmp_path):
    path = tmp_path / "census_gateway_usage.json"
    wall = {"now": datetime(2026, 9, 10, tzinfo=timezone.utc)}
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), usage=UsageStore(path), wall=lambda: wall["now"])
    gw = pool.gateway_for(PRIMARY)
    pool.primary_answered(gw, checks.ProbeAnswer("ok", "200", 200, requests=3, egress_bytes=500))
    pool.primary_answered(gw, checks.ProbeAnswer("gateway_refusal", "403", 403, retry_after=None))
    pool.flush_usage()
    data = json.loads(path.read_text())
    assert data["hosts"][PRIMARY]["requests"] == 4 and data["hosts"][PRIMARY]["egress_bytes"] == 500
    assert data["hosts"][PRIMARY]["period"] == "2026-09-01" and data["hosts"][PRIMARY]["circuit"]["open_for_s"] == 300.0
    assert "Basic" not in path.read_text() and "abc==" not in path.read_text()
    # A new pool (resume, or the next run this month) continues the counters and the open circuit.
    pool2, ft2 = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), usage=UsageStore(path), wall=lambda: wall["now"])
    gw2 = pool2.gateway_for(PRIMARY)
    assert gw2.allowance.requests == 4 and pool2.primaries() == [] and gw2.circuit.is_open(0.0)
    ft2.now = 301.0
    assert [g.host for g in pool2.primaries()] == [PRIMARY]
    # Next billing period: counters start from zero.
    wall["now"] = datetime(2026, 10, 2, tzinfo=timezone.utc)
    pool3, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), usage=UsageStore(path), wall=lambda: wall["now"])
    assert pool3.gateway_for(PRIMARY).allowance.requests == 0
    assert pool3.gateway_for(PRIMARY).allowance.period == "2026-10-01"


def test_unreadable_usage_file_starts_from_zero(tmp_path, caplog):
    path = tmp_path / "u.json"; path.write_text("{not json")
    pool, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), usage=UsageStore(path))
    assert pool.gateway_for(PRIMARY).allowance.requests == 0
    assert "unreadable" in caplog.text


# -- configuration (plan section 5) --


def _cfg_with_primary(**over):
    over.setdefault("public_gateways", (
        PublicGateway(PRIMARY, "filebase", None, ENV, "primary", 200, 1_000_000, 1 << 30, 1),
        PublicGateway("ipfs.io", "shipyard"),
    ))
    return Config(census=CensusConfig(**over))


def test_primary_config_validates_and_backup_stays_the_default():
    config_module.validate(_cfg_with_primary())
    assert Config().census.public_gateways[0].tier == "backup"


@pytest.mark.parametrize("gws, msg", [
    ((PublicGateway(PRIMARY, "filebase", None, "", "primary", None, 10, 10), PublicGateway("ipfs.io", "shipyard")), "auth_header_env"),
    ((PublicGateway(PRIMARY, "filebase", None, ENV, "primary", None, None, 10), PublicGateway("ipfs.io", "shipyard")), "monthly_requests"),
    ((PublicGateway(PRIMARY, "filebase", None, ENV, "primary", None, 10, 0), PublicGateway("ipfs.io", "shipyard")), "monthly_egress_bytes"),
    ((PublicGateway(PRIMARY, "filebase", None, ENV, "primary", None, 10, 10, 29), PublicGateway("ipfs.io", "shipyard")), "billing_day"),
    ((PublicGateway(PRIMARY, "filebase", None, ENV, "primary", None, 10, 10),), "at least one backup"),
    ((PublicGateway(PRIMARY, "filebase", None, ENV, "gold", None, 10, 10), PublicGateway("ipfs.io", "shipyard")), "tier"),
    ((PublicGateway("ipfs.io", "shipyard", None, "", "backup", 100),), "primary only"),
])
def test_invalid_tier_config_is_rejected(gws, msg):
    with pytest.raises(ValueError, match=msg):
        config_module.validate(Config(census=CensusConfig(public_gateways=gws)))


@pytest.mark.parametrize("over", [dict(allowance_margin=0.0), dict(allowance_margin=1.5), dict(primary_min_interval_ms=-1)])
def test_invalid_primary_knobs_are_rejected(over):
    with pytest.raises(ValueError):
        config_module.validate(_cfg_with_primary(**over))


def test_yaml_primary_entry_normalises(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_text(
        "census:\n"
        "  public_gateways:\n"
        f"    - host: {PRIMARY}\n"
        "      operator: filebase\n"
        "      tier: primary\n"
        f"      auth_header_env: {ENV}\n"
        "      min_interval_ms: 200\n"
        "      monthly_requests: 1000000\n"
        "      monthly_egress_bytes: 1073741824\n"
        "      billing_day: 1\n"
        "    - {host: ipfs.io, operator: shipyard, tier: backup, probes_per_hour: 150}\n"
        "  allowance_margin: 0.85\n",
        encoding="utf-8",
    )
    cfg = config_module.load(str(p))
    assert cfg.census.public_gateways == (
        PublicGateway(PRIMARY, "filebase", None, ENV, "primary", 200, 1_000_000, 1 << 30, 1),
        PublicGateway("ipfs.io", "shipyard", 150),
    )


@pytest.mark.parametrize("bad", [
    f"    - {{host: {PRIMARY}, tier: primary, auth_header_env: {ENV}, monthly_requests: many, monthly_egress_bytes: 1}}\n",
    f"    - {{host: {PRIMARY}, tier: primary, auth_header_env: {ENV}, monthly_requests: 1, monthly_egress_bytes: 1, billing_day: first}}\n",
])
def test_bad_primary_yaml_values_are_rejected(tmp_path, bad):
    p = tmp_path / "cfg.yaml"
    p.write_text("census:\n  public_gateways:\n" + bad + "    - ipfs.io\n", encoding="utf-8")
    with pytest.raises(ValueError):
        config_module.load(str(p))


# -- end to end: scanner + run (plan sections 6, 10) --


def _scan_cfg(make_cfg, tmp_path, **over):
    over.setdefault("eth_metadata_source", "api")
    over.setdefault("public_gateways", (
        PublicGateway(PRIMARY, "filebase", None, ENV, "primary", 0, 1_000_000, 1 << 30, 1),
        PublicGateway("ipfs.io", "shipyard"),
    ))
    for knob in ("per_host_min_interval_ms", "routing_min_interval_ms", "probe_retry_delay_ms",
                 "rate_limit_cooldown_ms", "rate_limit_cooldown_max_ms"):
        over.setdefault(knob, 0)
    over.setdefault("spread_public_budget", False)
    over.setdefault("csv_dir", str(tmp_path / "census"))
    over.setdefault("checkpoint_path", str(tmp_path / "census" / "census_checkpoint.json"))
    over.setdefault("gateway_usage_path", str(tmp_path / "census" / "census_gateway_usage.json"))
    over.setdefault("deferred_retry_interval_sec", 0.0)
    over.setdefault("deferred_poll_sec", 0.05)
    return make_cfg(census=CensusConfig(**over))


def _universe(base, tokens=("t1", "t2"), cid="QmPic"):
    responses.add(method=responses.GET, url=f"{base}/api/exhibitions",
                  json={"result": [{"id": "ex1", "slug": "s", "title": "T", "updatedAt": "u1"}], "paging": {"total": 1}}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/exhibition-contracts",
                  json={"result": [{"exhibitionID": "ex1", "address": "0xAbCdEf", "blockchainType": "ethereum", "name": "FeralfileExhibitionV3"}]}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/artworks",
                  json={"result": [{"id": t, "seriesID": "s1"} for t in tokens], "paging": {"total": len(tokens)}}, status=200)
    for t in tokens:
        responses.add(method=responses.GET, url=f"{base}/api/contracts/0xAbCdEf/tokens/{t}",
                      json={"image": f"ipfs://{cid}/img.png"}, status=200)
    responses.add(method=responses.GET, url=f"https://delegated-ipfs.dev/routing/v1/providers/{cid}",
                  json={"Providers": [{"Schema": "peer", "ID": FF, "Protocols": ["transport-bitswap"]}]}, status=200)


@responses.activate
def test_census_run_with_a_primary_writes_usage_summary_and_no_credential_anywhere(make_cfg, mock_session, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(ENV, "Basic s3cr3t==")
    cfg = _scan_cfg(make_cfg, tmp_path)
    _universe(cfg.feralfile.base_url)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    _head(f"https://{PRIMARY}/ipfs/QmPic/img.png", 200)

    summary = run_census(cfg, session=mock_session)
    assert summary.public_fetch_by_gateway == {PRIMARY: 2} and summary.public_fetch_fallback_rows == 0
    assert summary.verdict_counts == {"independent": 2}
    csv_path = list((tmp_path / "census").glob("token_census_*.csv"))[0]
    md = csv_path.with_name("census_summary.md").read_text()
    assert f"Primary usage: filebase ({PRIMARY}): ok 1/850,000 req " in md and "fell back to backups for 0 rows" in md
    usage = json.loads((tmp_path / "census" / "census_gateway_usage.json").read_text())
    assert usage["hosts"][PRIMARY]["requests"] == 1  # single-flight: one CID, one probe
    # The credential is nowhere: CSV, summary, events, usage file, log.
    artifacts = csv_path.read_text() + md + csv_path.with_name(csv_path.stem + ".pool_events.jsonl").read_text() \
        + (tmp_path / "census" / "census_gateway_usage.json").read_text() + caplog.text
    assert "s3cr3t" not in artifacts
    # ... and it went to the primary only.
    for c in responses.calls:
        assert (c.request.headers.get("Authorization") == "Basic s3cr3t==") == (PRIMARY in c.request.url)
    # Resume: the usage file is read back; a second run this month continues the count.
    second = run_census(cfg, session=mock_session, resume=True)
    assert second.tokens_skipped_resume == 2
    assert json.loads((tmp_path / "census" / "census_gateway_usage.json").read_text())["hosts"][PRIMARY]["requests"] == 1


@responses.activate
def test_census_run_falls_back_to_backups_when_the_primary_refuses(make_cfg, mock_session, tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "Basic abc==")
    cfg = _scan_cfg(make_cfg, tmp_path)
    _universe(cfg.feralfile.base_url)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    _head(f"https://{PRIMARY}/ipfs/QmPic/img.png", 401)
    _head("https://ipfs.io/ipfs/QmPic/img.png", 200)
    summary = run_census(cfg, session=mock_session)
    assert summary.public_fetch_by_gateway == {"ipfs.io": 2} and summary.public_fetch_fallback_rows == 2
    csv_path = list((tmp_path / "census").glob("token_census_*.csv"))[0]
    md = csv_path.with_name("census_summary.md").read_text()
    assert "circuit-open" in md and "fell back to backups for 2 rows" in md
    events = [json.loads(l) for l in csv_path.with_name(csv_path.stem + ".pool_events.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["primary_circuit_open"]
    assert events[0]["status"] == 401 and "Authorization" not in json.dumps(events)
    rows = csv_path.read_text()
    assert f"ok:ipfs.io;{PRIMARY}:401" in rows


def test_primary_gets_its_own_spacing(make_cfg, tmp_path, monkeypatch, mock_session):
    monkeypatch.setenv(ENV, "Basic abc==")
    cfg = _scan_cfg(make_cfg, tmp_path, per_host_min_interval_ms=1000, public_gateways=(
        PublicGateway(PRIMARY, "filebase", None, ENV, "primary", None, 1_000_000, 1 << 30, 1),
        PublicGateway("ipfs.io", "shipyard"),
    ))
    scanner = _TokenScanner(cfg, mock_session)
    assert scanner.limiter.interval_for(PRIMARY) == 0.2      # primary_min_interval_ms default
    assert scanner.limiter.interval_for("ipfs.io") == 1.0    # backups keep the public spacing


# -- review fixes --


@responses.activate
def test_primary_timeout_status_is_inconclusive_not_a_content_failure():
    """408/425 from the primary must not burn a second opinion nor reach a
    fail verdict; two in a row open the circuit like transport errors."""
    events = []
    pool, _ = _pool(events=events)
    _head(P_URL, 408)
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    r = _fetch(pool)
    assert r.cell == f"ok:ipfs.io;{PRIMARY}:408"
    assert [e for e in events if e["event"] == "primary_second_opinion"][0]["backup_kind"] == "ok"
    assert pool.gateway_for(PRIMARY).transport_failures == 1


def test_half_open_primary_is_probed_by_one_worker_at_a_time():
    pool, ft = _pool()
    gw = pool.gateway_for(PRIMARY)
    pool.primary_answered(gw, checks.ProbeAnswer("gateway_refusal", "403", 403))
    ft.now = 301.0
    assert [g.host for g in pool.primaries()] == [PRIMARY]   # worker 1 takes the half-open probe
    assert pool.primaries() == []                            # worker 2 stays on the backups
    pool.primary_answered(gw, checks.ProbeAnswer("gateway_refusal", "403", 403))  # still refusing: 600 s
    assert pool.primaries() == [] and gw.circuit.length == 600.0
    ft.now = 902.0
    assert [g.host for g in pool.primaries()] == [PRIMARY]
    pool.primary_abandoned(gw)                               # the prober died: the slot is free again
    assert [g.host for g in pool.primaries()] == [PRIMARY]
    pool.primary_answered(gw, checks.ProbeAnswer("ok", "200", 200))
    assert gw.circuit.until is None and [g.host for g in pool.primaries()] == [PRIMARY]
    assert pool.primaries() == [PRIMARY and pool.gateway_for(PRIMARY)]  # closed: every worker


def test_exhausted_on_load_is_reported_and_a_partial_circuit_is_restored_exactly(tmp_path):
    path = tmp_path / "usage.json"
    wall = datetime(2026, 9, 10, tzinfo=timezone.utc)
    path.write_text(json.dumps({"recorded_on": "x", "hosts": {PRIMARY: {
        "period": "2026-09-01", "billing_day": 1, "requests": 10, "egress_bytes": 0,
        "circuit": {"opened_at_epoch": wall.timestamp() - 240.0, "open_for_s": 300.0, "length_s": 1200.0},
    }}}))
    pool, ft = _pool(_primary(allowance=Allowance(monthly_requests=10, monthly_egress_bytes=1 << 30)),
                     PublicGateway("ipfs.io", "shipyard"), usage=UsageStore(path), margin=0.5, wall=lambda: wall)
    gw = pool.gateway_for(PRIMARY)
    assert pool.primary_exhausted == {PRIMARY: "requests"}
    assert "filebase=exhausted (requests)" in pool.describe() and "exhausted (requests)" in pool.primary_report()[0]
    assert gw.circuit.until == pytest.approx(60.0) and gw.circuit.length == 1200.0  # 300 - 240 elapsed
    # A truncated length never leaves a zero-length breaker.
    path.write_text(json.dumps({"hosts": {PRIMARY: {"period": "2026-09-01", "billing_day": 1, "requests": 0, "egress_bytes": 0,
        "circuit": {"opened_at_epoch": wall.timestamp(), "open_for_s": 10.0}}}}))
    pool2, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), usage=UsageStore(path), wall=lambda: wall)
    assert pool2.gateway_for(PRIMARY).circuit.length == 300.0


def test_shipped_config_uses_the_dedicated_primary():
    cfg = config_module.load(str(Path(__file__).resolve().parents[1] / "config.yaml"))
    assert [g.tier for g in cfg.census.public_gateways] == ["primary", "backup", "backup", "backup"]
    assert cfg.census.public_gateways[0].auth_header_env == ENV


@responses.activate
def test_fallback_rows_count_failed_and_unmeasured_backup_answers_too():
    pool, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"))
    _head(P_URL, 404); _head("https://ipfs.io/ipfs/QmA/img.png", 404)
    assert _fetch(pool).cell == f"fail:{PRIMARY}:404;ipfs.io:404"
    from census import _hosts_in_cell
    assert _hosts_in_cell(f"fail:{PRIMARY}:404;ipfs.io:404") == {PRIMARY, "ipfs.io"}
    assert _hosts_in_cell(f"ok:ipfs.io;{PRIMARY}:404") == {"ipfs.io", PRIMARY}
    assert _hosts_in_cell(f"unmeasured:{PRIMARY}:404") == {PRIMARY}
    assert _hosts_in_cell("unmeasured") == set() and _hosts_in_cell("") == set()



# -- prod-02 2026-09-09 08:58: read timeouts on cold content, then 700 unmeasured rows a minute --


def test_primary_probes_use_their_own_read_timeout(monkeypatch):
    seen = {}
    real = checks.probe_gateway

    def spy(gw, ref, **kw):
        seen[gw.host] = kw["timeout"]
        return real(gw, ref, **kw)
    monkeypatch.setattr(checks, "probe_gateway", spy)
    with responses.RequestsMock() as rsps:
        rsps.add(method=responses.HEAD, url=P_URL, status=404)
        rsps.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmA/img.png", status=200,
                 headers={"Content-Type": "image/png", "Content-Length": "10"})
        pool, _ = _pool(_primary(read_timeout_sec=90.0), PublicGateway("ipfs.io", "shipyard"))
        _fetch(pool)
    assert seen[PRIMARY] == (1.0, 90.0) and seen["ipfs.io"] == (1.0, 1.0)


def test_pool_default_read_timeout_applies_to_primaries_without_their_own():
    ft = FakeTime()
    pool = PublicGatewayPool((_primary(), PublicGateway("ipfs.io", "shipyard")), cooldown_sec=15.0, cooldown_max_sec=600.0,
                             probes_per_hour=300, clock=ft.clock, sleeper=ft.sleep, primary_read_timeout_sec=90.0)
    assert pool.gateway_for(PRIMARY).read_timeout_sec == 90.0
    explicit = _primary(read_timeout_sec=30.0)
    pool2 = PublicGatewayPool((explicit, PublicGateway("ipfs.io", "shipyard")), cooldown_sec=15.0, cooldown_max_sec=600.0,
                              probes_per_hour=300, clock=ft.clock, sleeper=ft.sleep, primary_read_timeout_sec=90.0)
    assert pool2.gateway_for(PRIMARY).read_timeout_sec == 30.0


@responses.activate
def test_fetch_waits_for_the_primary_circuit_when_the_backups_are_cooling():
    """Circuit open for 5 min, every backup in an hour-long cooldown: the
    CID waits for the primary instead of becoming unmeasured."""
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"))
    pool.primary_answered(pool.gateway_for(PRIMARY), checks.ProbeAnswer("gateway_refusal", "403", 403))
    pool.mark_rate_limited("ipfs.io", retry_after=3000.0)
    _head(P_URL, 200)
    r = _fetch(pool)
    assert r.cell == f"ok:{PRIMARY}"
    assert ft.sleeps and ft.sleeps[0] == pytest.approx(300.0) and pool.waited_sec == pytest.approx(300.0)
    assert not any("ipfs.io" in c.request.url for c in responses.calls)


def test_fetch_gives_up_when_no_primary_can_come_back():
    pool, ft = _pool(_primary(allowance=Allowance(monthly_requests=10, monthly_egress_bytes=1 << 30)),
                     PublicGateway("ipfs.io", "shipyard"), margin=0.5)
    gw = pool.gateway_for(PRIMARY)
    pool.primary_answered(gw, checks.ProbeAnswer("ok", "200", 200, requests=5))  # exhausted for the month
    pool.mark_rate_limited("ipfs.io", retry_after=3000.0)
    assert _fetch(pool).cell == "unmeasured" and ft.sleeps == []


def test_fetch_polls_while_another_worker_holds_the_half_open_probe():
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"))
    gw = pool.gateway_for(PRIMARY)
    pool.primary_answered(gw, checks.ProbeAnswer("gateway_refusal", "403", 403))
    ft.now = 301.0
    assert [g.host for g in pool.primaries()] == [PRIMARY]   # "another worker" takes the half-open slot
    pool.mark_rate_limited("ipfs.io", retry_after=3000.0)
    assert pool.wait_for_primary() is True and ft.sleeps == [0.5]  # polls, does not give up
    pool.primary_answered(gw, checks.ProbeAnswer("ok", "200", 200))   # the other worker's answer closes it
    assert [g.host for g in pool.primaries()] == [PRIMARY]



# -- prod-02 2026-09-09 09:28: Filebase answers 504 for a CID it cannot fetch in time (6% of ours) --


@responses.activate
def test_a_primary_504_is_about_the_cid_not_the_gateway():
    """One 504 gets a backup second opinion and does not open the circuit;
    a 404 from the backup on top of it is still not a verdict."""
    events = []
    pool, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), events=events)
    _head(P_URL, 504)
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    assert _fetch(pool).cell == f"ok:ipfs.io;{PRIMARY}:504"
    assert pool.primaries() and not [e for e in events if e["event"] == "primary_circuit_open"]
    _head(f"https://{PRIMARY}/ipfs/QmB/x.png", 504)
    _head("https://ipfs.io/ipfs/QmB/x.png", 404)
    r = _fetch(pool, ref="QmB/x.png")
    assert r.status == "unmeasured" and r.cell == f"unmeasured:{PRIMARY}:504;ipfs.io:404"
    # An answer resets the run of failures.
    _head(f"https://{PRIMARY}/ipfs/QmC/x.png", 200)
    assert _fetch(pool, ref="QmC/x.png").cell == f"ok:{PRIMARY}"
    assert pool.gateway_for(PRIMARY).transport_failures == 0


@responses.activate
def test_five_5xx_in_a_row_do_open_the_circuit():
    events = []
    pool, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"), events=events)
    for i in range(5):
        _head(f"https://{PRIMARY}/ipfs/Qm{i}/x.png", 502)
        _head(f"https://ipfs.io/ipfs/Qm{i}/x.png", 200)
        _fetch(pool, ref=f"Qm{i}/x.png")
    assert [e["status"] for e in events if e["event"] == "primary_circuit_open"] == [502]
    assert pool.primaries() == []


@responses.activate
def test_primary_504_with_no_backup_available_is_unmeasured_with_the_evidence():
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"))
    pool.mark_rate_limited("ipfs.io", retry_after=3000.0)
    _head(P_URL, 504)
    r = _fetch(pool)
    assert r.cell == f"unmeasured:{PRIMARY}:504" and ft.sleeps == []
