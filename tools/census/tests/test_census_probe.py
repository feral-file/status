"""Census per-token scanning: the "ours" probe, single-flight, CDN/other
rows, SSRF, redirect budgets, metadata errors. Verdict logic and the public
pool are covered in test_census_v2_*.py; these tests pin the row shape."""

from __future__ import annotations

import responses

from census import _TokenScanner
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from discovery import TokenRef

OURS = "ipfs.feralfile.com"
PUBLIC = "ipfs.io"
FF = FF_PEER_IDS[0]


def _token(token_id="1"):
    return TokenRef(chain="eth", contract="0xAbC", token_id=token_id, exhibition_id="ex1")


def _cfg(make_cfg, **over):
    over.setdefault("eth_metadata_source", "api")
    over.setdefault("public_gateways", (PublicGateway(PUBLIC, "shipyard"),))
    over.setdefault("per_host_min_interval_ms", 0)
    over.setdefault("routing_min_interval_ms", 0)
    over.setdefault("probe_retry_delay_ms", 0)
    over.setdefault("spread_public_budget", False)
    return make_cfg(census=CensusConfig(**over))


def _mock_eth_metadata(cfg, token_id, payload, status=200):
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/{token_id}",
        json=payload,
        status=status,
    )


def _head(url, status=200, ctype="image/png", clen="10"):
    headers = {"Content-Type": ctype, "Content-Length": clen} if status in (200, 206) else {}
    responses.add(method=responses.HEAD, url=url, status=status, headers=headers)


def _routing(cid, ids=(FF,)):
    responses.add(
        method=responses.GET,
        url=f"https://delegated-ipfs.dev/routing/v1/providers/{cid}",
        json={"Providers": [{"Schema": "peer", "ID": i, "Protocols": ["transport-bitswap"]} for i in ids]},
        status=200,
    )


def _public_ok(ref, cid):
    """The public fetch and the routing lookup succeed; the test is about
    something else."""
    _head(f"https://{PUBLIC}/ipfs/{ref}", 200)
    _routing(cid)


@responses.activate
def test_row_shape_for_a_cid_bearing_resource(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    _head(f"https://{OURS}/ipfs/QmA/img.png", 404)
    _public_ok("QmA/img.png", "QmA")

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert len(rows) == 2
    meta, image = rows
    assert meta["resource"] == "metadata"
    assert meta["http_status"] == "200"
    assert meta["host_or_gateway"] == "feralfile.com"
    assert image["hosting"] == "ipfs"
    assert image["cid"] == "QmA"
    assert image["url"] == "ipfs://QmA/img.png"  # original URL, never rebuilt
    assert image["ipfs_feralfile_com_ok"] == "fail: HTTP 404 from media host"
    assert image["public_fetch"] == f"ok:{PUBLIC}"
    assert image["verdict"] == "independent"
    # CID rows leave the shared status columns empty (the measurement
    # columns carry the outcomes).
    assert image["http_status"] == "" and image["content_type"] == ""


@responses.activate
def test_single_flight_probes_duplicate_cids_once(make_cfg, mock_session):
    """Editions share media URLs: the second token's measurement comes from
    the cache -- each gateway is hit exactly once."""
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmShared/img.png"})
    _mock_eth_metadata(cfg, "2", {"image": "ipfs://QmShared/img.png"})
    _head(f"https://{OURS}/ipfs/QmShared/img.png", 200)
    _public_ok("QmShared/img.png", "QmShared")

    scanner = _TokenScanner(cfg, mock_session)
    rows1 = scanner.scan_token(_token("1"))
    rows2 = scanner.scan_token(_token("2"))
    assert rows1[1]["ipfs_feralfile_com_ok"] == rows2[1]["ipfs_feralfile_com_ok"] == "ok"
    gateway_calls = [c.request.url for c in responses.calls if "/ipfs/QmShared/" in c.request.url]
    # One probe per gateway (a probe = ONE HEAD: the redirect walk's terminal
    # response is judged directly), NOT one per token.
    assert len(gateway_calls) == 2  # ours + one public
    assert scanner.cache.hits == 1  # token 2's measurement was cached


@responses.activate
def test_subpath_reference_is_probed_not_bare_cid(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmB/sub/file.png"})
    _head(f"https://{OURS}/ipfs/QmB/sub/file.png", 200)
    _public_ok("QmB/sub/file.png", "QmB")

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert rows[1]["cid"] == "QmB"
    requested = [c.request.url for c in responses.calls if "/ipfs/" in c.request.url]
    assert requested and all("/ipfs/QmB/sub/file.png" in u for u in requested)


@responses.activate
def test_cdn_probe_fills_status_and_content_type(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"animation_url": "https://cdn.feralfileassets.com/foo.mp4"})
    _head("https://cdn.feralfileassets.com/foo.mp4", 200, ctype="video/mp4", clen="5")

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    row = rows[1]
    assert row["hosting"] == "cdn"
    assert row["host_or_gateway"] == "cdn.feralfileassets.com"
    assert row["http_status"] == "200"
    assert row["content_type"] == "video/mp4"
    assert row["detail"] == ""
    # measurement columns empty for non-CID rows
    assert row["ipfs_feralfile_com_ok"] == "" and row["public_fetch"] == "" and row["verdict"] == ""


@responses.activate
def test_ssrf_unsafe_url_fails_softly(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "http://localhost/evil.png"})

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    row = rows[1]
    assert row["hosting"] == "other"
    assert "unsafe_redirect_target" in row["detail"]


@responses.activate
def test_census_redirect_budget_used_for_gateway_probes(make_cfg, mock_session):
    """A 4-hop redirect chain exceeds http.follow_redirects (3) but not the
    census probe budget (5): the gateway probe must succeed."""
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmR/a.png"})
    hops = [
        f"https://{OURS}/ipfs/QmR/a.png",
        f"https://{OURS}/hop1",
        f"https://{OURS}/hop2",
        f"https://{OURS}/hop3",
        f"https://{OURS}/hop4",
    ]
    for src, dst in zip(hops, hops[1:]):
        responses.add(method=responses.HEAD, url=src, status=301, headers={"Location": dst})
    _head(hops[-1], 200)
    _public_ok("QmR/a.png", "QmR")

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert rows[1]["ipfs_feralfile_com_ok"] == "ok"


@responses.activate
def test_redirect_budget_exhaustion_is_a_distinct_fail(make_cfg, mock_session):
    cfg = _cfg(make_cfg, probe_follow_redirects=1)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmS/a.png"})
    responses.add(method=responses.HEAD, url=f"https://{OURS}/ipfs/QmS/a.png", status=301,
                  headers={"Location": f"https://{OURS}/hop1"})
    responses.add(method=responses.HEAD, url=f"https://{OURS}/hop1", status=301,
                  headers={"Location": f"https://{OURS}/hop2"})
    _public_ok("QmS/a.png", "QmS")

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert rows[1]["ipfs_feralfile_com_ok"] == "fail: redirect-budget-exhausted"


@responses.activate
def test_metadata_error_yields_single_row(make_cfg, mock_session):
    cfg = _cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {}, status=500)

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    assert len(rows) == 1
    assert rows[0]["resource"] == "metadata"
    assert rows[0]["http_status"] == "500"
    assert "HTTP 500" in rows[0]["detail"]
