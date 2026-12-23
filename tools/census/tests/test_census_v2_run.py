"""Schema 2 end to end: one measurement per CID (ours + public + routing ->
verdict), the v2 CSV, the new summary lines, single-flight across
editions, and `unmeasured` as a first-class outcome."""

from __future__ import annotations

import csv

import responses

import census as census_module
from census import _TokenScanner, run_census
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from discovery import TokenRef

FF = FF_PEER_IDS[0]
FILEBASE = "12D3KooWGtYkBAaqJMJEmywMxaCiNP7LCEFUAFiLEBASe232c2VH"
POOL = (
    PublicGateway("ipfs.io", "shipyard"),
    PublicGateway("dweb.link", "shipyard"),
    PublicGateway("gateway.pinata.cloud", "pinata"),
)


def _token(token_id="1"):
    return TokenRef(chain="eth", contract="0xAbC", token_id=token_id, exhibition_id="ex1")


def _cfg(make_cfg, tmp_path=None, **over):
    over.setdefault("eth_metadata_source", "api")
    over.setdefault("public_gateways", POOL)
    over.setdefault("per_host_min_interval_ms", 0)
    over.setdefault("routing_min_interval_ms", 0)
    over.setdefault("rate_limit_cooldown_ms", 0)
    over.setdefault("rate_limit_cooldown_max_ms", 0)
    over.setdefault("probe_retry_delay_ms", 0)
    # Pacing is exercised by the pool tests and the end-to-end summary test;
    # the single-flight / verdict tests here want deterministic rotation.
    over.setdefault("spread_public_budget", False)
    if tmp_path is not None:
        over.setdefault("csv_dir", str(tmp_path / "census"))
        over.setdefault("checkpoint_path", str(tmp_path / "census" / "census_checkpoint.json"))
    return make_cfg(census=CensusConfig(**over))


def _meta(cfg, token_id, payload):
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/{token_id}",
        json=payload,
        status=200,
    )


def _head(url, status=200, ctype="image/png"):
    headers = {"Content-Type": ctype, "Content-Length": "10"} if status in (200, 206) else {}
    responses.add(method=responses.HEAD, url=url, status=status, headers=headers)


def _routing(host, cid, ids=None, status=200):
    body = {"Providers": [{"Schema": "peer", "ID": i, "Protocols": ["transport-bitswap"]} for i in ids]} if ids is not None else None
    responses.add(method=responses.GET, url=f"https://{host}/routing/v1/providers/{cid}", json=body, status=status)


@responses.activate
def test_redundant_row_has_all_three_signals(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _meta(cfg, "1", {"image": "ipfs://QmA/img.png"})
    _head("https://ipfs.feralfile.com/ipfs/QmA/img.png", 200)
    _head("https://ipfs.io/ipfs/QmA/img.png", 200)
    _routing("delegated-ipfs.dev", "QmA", [FF, FILEBASE])

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert scanner.header == census_module.csv_header_v2("ipfs.feralfile.com")
    img = rows[1]
    assert img["cid"] == "QmA" and img["url"] == "ipfs://QmA/img.png"
    assert img["ipfs_feralfile_com_ok"] == "ok"
    assert img["public_fetch"] == "ok:ipfs.io"
    assert (img["providers_total"], img["providers_ff"], img["providers_nonff"]) == ("2", "1", "1")
    assert img["provider_ids"] == f"{FF};{FILEBASE}"
    assert img["verdict"] == "redundant"
    assert img["detail"] == "routing=delegated-ipfs.dev"
    assert "ipfs_io_ok" not in img and "dweb_link_ok" not in img
    # No second public gateway and no second routing endpoint were asked.
    urls = [c.request.url for c in responses.calls]
    assert not any("dweb.link" in u or "pinata" in u or "cid.contact" in u for u in urls)


@responses.activate
def test_ff_only_row(make_cfg, mock_session):
    cfg = _cfg(make_cfg, public_fetch_attempts=2)
    _meta(cfg, "1", {"image": "ipfs://QmB/img.png"})
    _head("https://ipfs.feralfile.com/ipfs/QmB/img.png", 200)
    _head("https://ipfs.io/ipfs/QmB/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmB/img.png", 404)
    _routing("delegated-ipfs.dev", "QmB", [FF])
    _routing("cid.contact", "QmB", status=404)

    img = _TokenScanner(cfg, mock_session).scan_token(_token())[1]
    assert img["public_fetch"] == "fail:ipfs.io:404;gateway.pinata.cloud:404"
    assert img["providers_nonff"] == "0"
    assert img["verdict"] == "ff_only"


@responses.activate
def test_unreachable_row(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _meta(cfg, "1", {"image": "ipfs://QmC/img.png"})
    _head("https://ipfs.feralfile.com/ipfs/QmC/img.png", 404)
    _head("https://ipfs.io/ipfs/QmC/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmC/img.png", 404)
    _routing("delegated-ipfs.dev", "QmC", status=404)
    _routing("cid.contact", "QmC", status=404)

    img = _TokenScanner(cfg, mock_session).scan_token(_token())[1]
    assert img["ipfs_feralfile_com_ok"] == "fail: HTTP 404 from media host"
    assert img["providers_total"] == "0"
    assert img["verdict"] == "unreachable"


@responses.activate
def test_rate_limited_routing_is_unmeasured_with_empty_provider_columns(make_cfg, mock_session):
    cfg = _cfg(make_cfg, rate_limit_retries=1)
    _meta(cfg, "1", {"image": "ipfs://QmD/img.png"})
    _head("https://ipfs.feralfile.com/ipfs/QmD/img.png", 200)
    _head("https://ipfs.io/ipfs/QmD/img.png", 200)
    for _ in range(2):
        _routing("delegated-ipfs.dev", "QmD", status=429)
        _routing("cid.contact", "QmD", status=429)

    scanner = _TokenScanner(cfg, mock_session)
    img = scanner.scan_token(_token())[1]
    assert img["public_fetch"] == "ok:ipfs.io"
    assert img["providers_total"] == "" and img["provider_ids"] == ""  # never "0"
    assert img["verdict"] == "unmeasured"
    assert img["detail"].startswith("routing=unmeasured")
    assert scanner.routing_lookups == 1
    assert scanner.routing_rate_limited == 4  # 2 hosts x (first try + 1 retry)
    assert scanner.routing_unmeasured == 1
    # One retry helper for every 429 path: the routing lookup now feeds the
    # summary's "Rate limited: retries=… recovered=… exhausted=…" counters
    # too (it used to feed only retries=).
    assert (scanner.rate_limited_retries, scanner.rate_limited_recovered, scanner.rate_limited_exhausted) == (2, 0, 1)


@responses.activate
def test_rate_limited_public_pool_is_unmeasured_never_a_gap(make_cfg, mock_session):
    cfg = _cfg(make_cfg, rate_limit_cooldown_ms=100_000, rate_limit_cooldown_max_ms=100_000)
    # The pool would wait up to the cooldown ceiling; make it give up at once.
    _meta(cfg, "1", {"image": "ipfs://QmE/img.png"})
    _head("https://ipfs.feralfile.com/ipfs/QmE/img.png", 200)
    _head("https://ipfs.io/ipfs/QmE/img.png", 429)
    _head("https://gateway.pinata.cloud/ipfs/QmE/img.png", 429)
    _routing("delegated-ipfs.dev", "QmE", [FILEBASE])

    scanner = _TokenScanner(cfg, mock_session)
    scanner.pool._max_wait = 0.0
    img = scanner.scan_token(_token())[1]
    assert img["public_fetch"] == "unmeasured:ipfs.io:429;gateway.pinata.cloud:429"
    assert img["verdict"] == "unmeasured"
    assert scanner.pool.rate_limited == 2


@responses.activate
def test_editions_share_one_measurement_per_cid(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    for tid in ("1", "2", "3"):
        _meta(cfg, tid, {"image": "ipfs://QmS/img.png", "animation_url": "ipfs://QmS/anim.html"})
    _head("https://ipfs.feralfile.com/ipfs/QmS/img.png", 200)
    _head("https://ipfs.feralfile.com/ipfs/QmS/anim.html", 200, ctype="text/html")
    _head("https://ipfs.io/ipfs/QmS/img.png", 200)
    _head("https://dweb.link/ipfs/QmS/anim.html", 200, ctype="text/html")
    _routing("delegated-ipfs.dev", "QmS", [FILEBASE])

    scanner = _TokenScanner(cfg, mock_session)
    all_rows = [scanner.scan_token(_token(t)) for t in ("1", "2", "3")]
    for rows in all_rows:
        assert rows[1]["verdict"] == "redundant" and rows[2]["verdict"] == "redundant"
    routing_calls = [c for c in responses.calls if "/routing/v1/" in c.request.url]
    assert len(routing_calls) == 1  # providers are per bare CID, looked up once
    public_calls = [c for c in responses.calls if c.request.url.startswith(("https://ipfs.io", "https://dweb.link"))]
    assert len(public_calls) == 2  # 2 refs x one HEAD, not x3 tokens
    assert scanner.cache.hits >= 4


@responses.activate
def test_v2_census_run_writes_v2_csv_and_summary(make_cfg, mock_session, tmp_path):
    cfg = _cfg(make_cfg, tmp_path, spread_public_budget=True)  # the shipped default
    base = cfg.feralfile.base_url
    responses.add(method=responses.GET, url=f"{base}/api/exhibitions",
                  json={"result": [{"id": "ex1", "slug": "s", "title": "T", "updatedAt": "u1"}], "paging": {"total": 1}}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/exhibition-contracts",
                  json={"result": [{"exhibitionID": "ex1", "address": "0xAbCdEf", "blockchainType": "ethereum", "name": "FeralfileExhibitionV3"}]}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/artworks",
                  json={"result": [{"id": "t1", "seriesID": "s1"}, {"id": "t2", "seriesID": "s1"}], "paging": {"total": 2}}, status=200)
    for tid in ("t1", "t2"):
        responses.add(method=responses.GET, url=f"{base}/api/contracts/0xAbCdEf/tokens/{tid}",
                      json={"image": "ipfs://QmPic/img.png", "animation_url": "https://cdn.feralfileassets.com/foo.mp4"}, status=200)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    _head("https://ipfs.io/ipfs/QmPic/img.png", 200)
    _routing("delegated-ipfs.dev", "QmPic", [FF])
    _routing("cid.contact", "QmPic", status=404)
    responses.add(method=responses.HEAD, url="https://cdn.feralfileassets.com/foo.mp4", status=200,
                  headers={"Content-Type": "video/mp4", "Content-Length": "5"})

    summary = run_census(cfg, session=mock_session)
    assert summary.tokens_scanned == 2

    csv_files = list((tmp_path / "census").glob("token_census_*.csv"))
    rows = list(csv.reader(csv_files[0].open()))
    header, data = rows[0], rows[1:]
    assert header == census_module.csv_header_v2("ipfs.feralfile.com")
    by_col = [dict(zip(header, r)) for r in data]
    image_rows = [r for r in by_col if r["resource"] == "image"]
    assert len(image_rows) == 2
    assert all(r["verdict"] == "independent" and r["public_fetch"] == "ok:ipfs.io" for r in image_rows)
    cdn_rows = [r for r in by_col if r["resource"] == "animation_url"]
    assert all(r["verdict"] == "" and r["http_status"] == "200" for r in cdn_rows)

    assert summary.verdict_counts == {"independent": 2}
    assert summary.public_fetch_by_gateway == {"ipfs.io": 2}
    assert summary.gateway_results == {"ipfs.feralfile.com": {"ok": 2, "fail": 0}}
    assert summary.routing_lookups == 1 and summary.routing_by_source == {"delegated-ipfs.dev": 1}
    md = csv_files[0].with_name("census_summary.md").read_text()
    assert "Verdicts (CSV rows): redundant=0 independent=2 ff_only=0 unreachable=0 unmeasured=0" in md
    assert "Public fetch by gateway (CSV rows): ipfs.io=2; fail=0 unmeasured=0" in md
    assert "Routing (distinct CIDs): endpoint=delegated-ipfs.dev answered=1; lookups=1 429=0 unmeasured=0" in md
    assert "Public pool: 429=0" in md and "paced=" in md
    assert "t1" not in md  # aggregate only

    # Resume against the same CSV: header check passes for the v2 shape.
    second = run_census(cfg, session=mock_session, resume=True)
    assert second.tokens_skipped_resume == 2


@responses.activate
def test_transport_failure_on_ours_probe_is_unmeasured_not_unreachable(make_cfg, mock_session):
    """Reviewer finding: a DNS blip / connection reset on ipfs.feralfile.com
    that survives the one retry is no evidence about the file. With the
    public fetch failing too, the old code published `unreachable`."""
    import requests as _rq
    cfg = _cfg(make_cfg, probe_retry_once=True)
    _meta(cfg, "1", {"image": "ipfs://QmT/img.png"})
    for _ in range(4):
        responses.add(method=responses.HEAD, url="https://ipfs.feralfile.com/ipfs/QmT/img.png",
                      body=_rq.ConnectionError("reset"))
    _head("https://ipfs.io/ipfs/QmT/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmT/img.png", 404)
    _routing("delegated-ipfs.dev", "QmT", status=404)
    _routing("cid.contact", "QmT", status=404)

    img = _TokenScanner(cfg, mock_session).scan_token(_token())[1]
    assert img["ipfs_feralfile_com_ok"].startswith("fail: HEAD failed")
    assert img["public_fetch"].startswith("fail:")
    assert img["verdict"] == "unmeasured"


@responses.activate
def test_summary_reads_the_gateway_off_an_ok_cell_with_attempts(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _meta(cfg, "1", {"image": "ipfs://QmZ/img.png"})
    _head("https://ipfs.feralfile.com/ipfs/QmZ/img.png", 200)
    _head("https://ipfs.io/ipfs/QmZ/img.png", 404)
    _head("https://gateway.pinata.cloud/ipfs/QmZ/img.png", 200)
    _routing("delegated-ipfs.dev", "QmZ", [FILEBASE])
    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert rows[1]["public_fetch"] == "ok:gateway.pinata.cloud;ipfs.io:404"
    summary = census_module.CensusSummary()
    census_module._aggregate(summary, rows, scanner)
    assert summary.public_fetch_by_gateway == {"gateway.pinata.cloud": 1}


def test_own_gateway_and_routing_hosts_get_their_own_spacing(make_cfg, mock_session):
    """prod-02 2026-09-08: the 1 s public spacing applied to ipfs.feralfile.com
    too, capping the ours signal at 0.5 CID/s by itself."""
    cfg = make_cfg(census=CensusConfig(per_host_min_interval_ms=1000, own_gateway_min_interval_ms=100,
                                       routing_min_interval_ms=500, tzkt_min_interval_ms=150, eth_metadata_source="api"))
    scanner = _TokenScanner(cfg, mock_session)
    assert scanner.limiter.interval_for("ipfs.feralfile.com") == 0.1
    assert scanner.limiter.interval_for("ipfs.bitmark.com") == 0.1
    assert scanner.limiter.interval_for("delegated-ipfs.dev") == 0.5
    assert scanner.limiter.interval_for("api.tzkt.io") == 0.15
    assert scanner.limiter.interval_for("ipfs.io") == 1.0


@responses.activate
def test_progress_heartbeat_logs_pool_state(make_cfg, mock_session, tmp_path, caplog):
    import logging
    cfg = _cfg(make_cfg, tmp_path, progress_log_interval_sec=0.05)
    base = cfg.feralfile.base_url
    responses.add(method=responses.GET, url=f"{base}/api/exhibitions",
                  json={"result": [{"id": "ex1", "slug": "s", "title": "T", "updatedAt": "u1"}], "paging": {"total": 1}}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/exhibition-contracts",
                  json={"result": [{"exhibitionID": "ex1", "address": "0xAbCdEf", "blockchainType": "ethereum", "name": "FeralfileExhibitionV3"}]}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/artworks",
                  json={"result": [{"id": "t1", "seriesID": "s1"}], "paging": {"total": 1}}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/contracts/0xAbCdEf/tokens/t1",
                  json={"image": "ipfs://QmPic/img.png"}, status=200)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    _head("https://ipfs.io/ipfs/QmPic/img.png", 200)
    _routing("delegated-ipfs.dev", "QmPic", [FF]); _routing("cid.contact", "QmPic", status=404)
    import time as _t
    orig = census_module._progress_line
    seen = []
    def slow_line(scanner, summary):
        seen.append(orig(scanner, summary)); return seen[-1]
    census_module._progress_line = slow_line
    try:
        with caplog.at_level(logging.INFO, logger="census"):
            # Make the scan slow enough for at least one heartbeat.
            real_scan = census_module._TokenScanner.scan_token
            census_module._TokenScanner.scan_token = lambda self, t: (_t.sleep(0.2), real_scan(self, t))[1]
            try:
                run_census(cfg, session=mock_session)
            finally:
                census_module._TokenScanner.scan_token = real_scan
    finally:
        census_module._progress_line = orig
    assert seen, "no heartbeat fired"
    assert seen[-1].startswith("census progress: tokens=")
    assert "pool: 4everland=ok" in seen[-1] or "pool: " in seen[-1]
    assert any("census progress:" in r.getMessage() for r in caplog.records)


@responses.activate
def test_pool_events_are_written_next_to_the_csv(make_cfg, mock_session, tmp_path):
    """A 429 during the run lands in <csv stem>.pool_events.jsonl; the
    summary names the file."""
    import json
    cfg = _cfg(make_cfg, tmp_path)
    base = cfg.feralfile.base_url
    responses.add(method=responses.GET, url=f"{base}/api/exhibitions",
                  json={"result": [{"id": "ex1", "slug": "s", "title": "T", "updatedAt": "u1"}], "paging": {"total": 1}}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/exhibition-contracts",
                  json={"result": [{"exhibitionID": "ex1", "address": "0xAbCdEf", "blockchainType": "ethereum", "name": "FeralfileExhibitionV3"}]}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/artworks",
                  json={"result": [{"id": "t1", "seriesID": "s1"}], "paging": {"total": 1}}, status=200)
    responses.add(method=responses.GET, url=f"{base}/api/contracts/0xAbCdEf/tokens/t1",
                  json={"image": "ipfs://QmPic/img.png"}, status=200)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    _head("https://ipfs.io/ipfs/QmPic/img.png", 429)
    _head("https://gateway.pinata.cloud/ipfs/QmPic/img.png", 200)
    _routing("delegated-ipfs.dev", "QmPic", [FF]); _routing("cid.contact", "QmPic", status=404)

    summary = run_census(cfg, session=mock_session)
    csv_path = list((tmp_path / "census").glob("token_census_*.csv"))[0]
    events_path = csv_path.with_name(csv_path.stem + ".pool_events.jsonl")
    assert events_path.exists() and summary.pool_events_path == str(events_path)
    events = [json.loads(l) for l in events_path.read_text().splitlines()]
    rl = [e for e in events if e["event"] == "rate_limited"]
    assert rl and rl[0]["operator"] == "shipyard" and rl[0]["host"] == "ipfs.io"
    assert rl[0]["already_cooling"] is False and rl[0]["cooldown_s"] == 0 and "t" in rl[0]
    md = csv_path.with_name("census_summary.md").read_text()
    assert "Public budget" not in md  # the AIMD report is gone (plan section 12.2)
    assert f"Pool events: {events_path}" in md
