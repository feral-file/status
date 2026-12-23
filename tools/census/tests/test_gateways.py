"""gateways.Gateway (credential scoped to one host) and gateways.Circuit
(the shared cooldown ladder). Plan: docs/plan-tiered-gateway-pool.md §12.4."""

from __future__ import annotations

import pytest
import requests
import responses

import checks
from census import PublicGatewayPool, _TokenScanner
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from discovery import TokenRef
from gateways import Circuit, Gateway


# -- Gateway --


def test_from_config_resolves_the_credential_once_from_the_environment():
    entry = PublicGateway("ff-test.myfilebase.com", "filebase", None, "CENSUS_GATEWAY_AUTH_FILEBASE")
    gw = Gateway.from_config(entry, environ={"CENSUS_GATEWAY_AUTH_FILEBASE": " Basic abc== "})
    assert gw.host == "ff-test.myfilebase.com" and gw.operator == "filebase" and gw.authenticated
    assert gw.headers_for("https://ff-test.myfilebase.com/ipfs/QmA") == {"Authorization": "Basic abc=="}


def test_missing_or_empty_credential_is_a_start_up_error():
    entry = PublicGateway("ff-test.myfilebase.com", "filebase", None, "CENSUS_GATEWAY_AUTH_FILEBASE")
    with pytest.raises(ValueError, match="CENSUS_GATEWAY_AUTH_FILEBASE"):
        Gateway.from_config(entry, environ={})
    with pytest.raises(ValueError, match="unset or empty"):
        Gateway.from_config(entry, environ={"CENSUS_GATEWAY_AUTH_FILEBASE": "   "})


def test_headers_go_to_the_gateways_own_host_only():
    gw = Gateway("ff-test.myfilebase.com", "filebase", headers={"Authorization": "Basic abc=="})
    assert gw.headers_for("https://FF-TEST.myfilebase.com/ipfs/QmA/x.png") == {"Authorization": "Basic abc=="}
    assert gw.headers_for("https://bafy.ipfs.ff-test.myfilebase.com/x.png") is None  # subdomain redirect
    assert gw.headers_for("https://ipfs.io/ipfs/QmA") is None
    assert gw.headers_for("not a url") is None
    assert gw.headers_for("http://ff-test.myfilebase.com/ipfs/QmA") is None  # never in cleartext
    plain = Gateway("ipfs.io", "shipyard")
    assert plain.headers_for("https://ipfs.io/ipfs/QmA") is None and not plain.authenticated


def test_repr_and_events_never_carry_the_credential():
    gw = Gateway("ff-test.myfilebase.com", "filebase", headers={"Authorization": "Basic s3cr3t=="})
    assert "s3cr3t" not in repr(gw) and "auth" in repr(gw)
    # The dict handed out is a copy: a caller mutating it cannot leak into
    # the next request's headers.
    h = gw.headers_for("https://ff-test.myfilebase.com/ipfs/QmA")
    h["Authorization"] = "changed"
    assert gw.headers_for("https://ff-test.myfilebase.com/ipfs/QmA") == {"Authorization": "Basic s3cr3t=="}


def test_url_for_builds_the_gateway_path():
    gw = Gateway("ff-test.myfilebase.com", "filebase")
    assert gw.url_for("QmA/sub/file.png") == "https://ff-test.myfilebase.com/ipfs/QmA/sub/file.png"
    assert gw.url_for("") is None


def test_pool_wraps_config_records_and_keeps_gateway_objects():
    pool = PublicGatewayPool(
        (PublicGateway("ipfs.io", "shipyard"), Gateway("dweb.link", "shipyard")),
        cooldown_sec=1.0, cooldown_max_sec=2.0, probes_per_hour=10,
    )
    assert isinstance(pool.pick(), Gateway)
    assert pool.gateway_for("IPFS.io").host == "ipfs.io" and pool.gateway_for("nope") is None


@responses.activate
def test_redirect_to_another_host_never_carries_the_credential():
    """The dedicated gateway 301s to a subdomain (or anywhere else): the
    Authorization header goes to the first hop only."""
    gw = Gateway("ff-test.myfilebase.com", "filebase", headers={"Authorization": "Basic abc=="})
    responses.add(method=responses.HEAD, url="https://ff-test.myfilebase.com/ipfs/QmA/img.png", status=301,
                  headers={"Location": "https://bafy.ipfs.ff-test.myfilebase.com/img.png"})
    responses.add(method=responses.HEAD, url="https://bafy.ipfs.ff-test.myfilebase.com/img.png", status=405)
    responses.add(method=responses.GET, url="https://bafy.ipfs.ff-test.myfilebase.com/img.png", status=206,
                  body=b"x", headers={"Content-Type": "image/png", "Content-Length": "1"})
    answer = checks.probe_gateway(
        gw, "QmA/img.png", session=requests.Session(), cfg=__import__("config").Config(),
        budgets=checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
        timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=5,
    )
    assert (answer.kind, answer.status) == ("ok", 206)
    assert answer.requests == 3 and answer.egress_bytes > 1  # two hops + the range-GET, one body byte
    sent = [(c.request.url, c.request.headers.get("Authorization")) for c in responses.calls]
    assert sent == [
        ("https://ff-test.myfilebase.com/ipfs/QmA/img.png", "Basic abc=="),
        ("https://bafy.ipfs.ff-test.myfilebase.com/img.png", None),   # redirect hop: no credential
        ("https://bafy.ipfs.ff-test.myfilebase.com/img.png", None),   # range-GET fallback: none either
    ]


@responses.activate
def test_scanner_resolves_credentials_at_start_up_and_never_writes_them(make_cfg, mock_session, monkeypatch):
    monkeypatch.setenv("CENSUS_GATEWAY_AUTH_FILEBASE", "Basic s3cr3t==")
    cfg = make_cfg(census=CensusConfig(
        eth_metadata_source="api",
        public_gateways=(PublicGateway("ff-test.myfilebase.com", "filebase", None, "CENSUS_GATEWAY_AUTH_FILEBASE"),),
        per_host_min_interval_ms=0, routing_min_interval_ms=0, probe_retry_delay_ms=0, spread_public_budget=False,
    ))
    responses.add(method=responses.GET, url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/1",
                  json={"image": "ipfs://QmA/img.png"}, status=200)
    responses.add(method=responses.HEAD, url="https://ipfs.feralfile.com/ipfs/QmA/img.png", status=200,
                  headers={"Content-Type": "image/png", "Content-Length": "10"})
    responses.add(method=responses.HEAD, url="https://ff-test.myfilebase.com/ipfs/QmA/img.png", status=200,
                  headers={"Content-Type": "image/png", "Content-Length": "10"})
    responses.add(method=responses.GET, url="https://delegated-ipfs.dev/routing/v1/providers/QmA",
                  json={"Providers": [{"Schema": "peer", "ID": FF_PEER_IDS[0], "Protocols": ["transport-bitswap"]}]}, status=200)
    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(TokenRef(chain="eth", contract="0xAbC", token_id="1", exhibition_id="ex1"))
    img = rows[1]
    assert img["public_fetch"] == "ok:ff-test.myfilebase.com" and img["verdict"] == "independent"
    assert "s3cr3t" not in "".join(rows[1].values())
    fb = [c for c in responses.calls if "myfilebase" in c.request.url]
    assert fb and all(c.request.headers.get("Authorization") == "Basic s3cr3t==" for c in fb)
    others = [c for c in responses.calls if "myfilebase" not in c.request.url]
    assert all(c.request.headers.get("Authorization") is None for c in others)


def test_scanner_refuses_to_start_without_the_configured_credential(make_cfg, mock_session, monkeypatch):
    monkeypatch.delenv("CENSUS_GATEWAY_AUTH_FILEBASE", raising=False)
    cfg = make_cfg(census=CensusConfig(
        public_gateways=(PublicGateway("ff-test.myfilebase.com", "filebase", None, "CENSUS_GATEWAY_AUTH_FILEBASE"),),
    ))
    with pytest.raises(ValueError, match="CENSUS_GATEWAY_AUTH_FILEBASE"):
        _TokenScanner(cfg, mock_session)


# -- Circuit --


def test_circuit_ladder_doubles_to_the_ceiling_and_closes():
    c = Circuit(base=10.0, max=25.0)
    assert not c.is_open(0.0) and c.remaining(0.0) == 0.0
    assert c.open(0.0) == 10.0 and c.is_open(5.0) and c.remaining(5.0) == 5.0
    assert c.open(5.0) == 20.0 and c.until == 25.0
    assert c.open(6.0) == 25.0  # capped
    assert c.opened == 3
    assert not c.is_open(40.0) and c.awaiting_release(40.0)
    c.close()
    assert c.until is None and c.length is None and not c.awaiting_release(40.0)
    assert c.open(50.0) == 10.0  # a fresh episode restarts the ladder


def test_circuit_floor_and_retry_after():
    c = Circuit(base=0.0, max=600.0)
    assert c.open(0.0, floor=1.0) == 1.0          # a failed release probe costs >= 1 s
    c.close()
    assert c.open(0.0, at_least=300.0) == 300.0   # Retry-After is never undercut
    assert c.open(0.0, at_least=1.0) == 600.0     # ... nor is the ladder shortened by it
    c2 = Circuit(base=1.0, max=2.0)
    assert c2.open(0.0, floor=9.0) == 2.0         # floor is bounded by max
    assert Circuit(base=5.0, max=2.0).max == 5.0  # a ceiling below the base is raised to it


# -- release probe: the waiting worker's own reference, content-level answer = released --


@responses.activate
def test_release_probe_uses_the_real_reference_and_a_404_still_releases(make_cfg, mock_session):
    cfg = make_cfg(census=CensusConfig(
        eth_metadata_source="api",
        public_gateways=(PublicGateway("ipfs.io", "shipyard"), PublicGateway("gateway.pinata.cloud", "pinata")),
        per_host_min_interval_ms=0, routing_min_interval_ms=0, probe_retry_delay_ms=0, spread_public_budget=False,
        rate_limit_cooldown_ms=0, rate_limit_cooldown_max_ms=0,
    ))
    scanner = _TokenScanner(cfg, mock_session)
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmR/a.png", status=404)
    assert scanner._cooldown_probe("ipfs.io", "QmR/a.png") == (True, 1)     # answering, just not this content
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmR/d.png", status=403)
    assert scanner._cooldown_probe("ipfs.io", "QmR/d.png") == (False, 1)    # a block page is not a release
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmR/b.png", status=429)
    assert scanner._cooldown_probe("ipfs.io", "QmR/b.png") == (False, 1)    # still limited
    responses.add(method=responses.HEAD, url="https://ipfs.io/ipfs/QmR/c.png", status=503)
    assert scanner._cooldown_probe("ipfs.io", "QmR/c.png") == (False, 1)    # transient: no evidence
    assert scanner._cooldown_probe("ipfs.io", "") == (False, 0)              # nothing to probe with
    assert scanner._cooldown_probe("unknown.example", "QmR/a.png") == (False, 0)
    urls = [c.request.url for c in responses.calls]
    assert urls == ["https://ipfs.io/ipfs/QmR/a.png", "https://ipfs.io/ipfs/QmR/d.png",
                    "https://ipfs.io/ipfs/QmR/b.png", "https://ipfs.io/ipfs/QmR/c.png"]


# -- credential header name (Filebase dedicated gateways use an API token header) --


def test_filebase_api_token_goes_in_its_own_header():
    entry = PublicGateway("ff-test.myfilebase.com", "filebase", None, "CENSUS_GATEWAY_AUTH_FILEBASE",
                          "primary", None, 10, 10, auth_header_name="x-filebase-gateway-token")
    gw = Gateway.from_config(entry, environ={"CENSUS_GATEWAY_AUTH_FILEBASE": "tok123"})
    assert gw.headers_for("https://ff-test.myfilebase.com/ipfs/QmA") == {"x-filebase-gateway-token": "tok123"}
    assert PublicGateway("x", "y").auth_header_name == "Authorization"  # default unchanged
    with pytest.raises(ValueError, match="x-filebase-gateway-token"):
        Gateway.from_config(entry, environ={})


def test_yaml_auth_header_name_normalises_and_is_validated(tmp_path):
    import config as config_module
    p = tmp_path / "cfg.yaml"
    p.write_text(
        "census:\n  public_gateways:\n"
        "    - {host: ff-test.myfilebase.com, operator: filebase, tier: primary, auth_header_env: CENSUS_GATEWAY_AUTH_FILEBASE,"
        " auth_header_name: x-filebase-gateway-token, monthly_requests: 1000000, monthly_egress_bytes: 1073741824}\n"
        "    - ipfs.io\n", encoding="utf-8")
    cfg = config_module.load(str(p))
    assert cfg.census.public_gateways[0].auth_header_name == "x-filebase-gateway-token"
    p.write_text("census:\n  public_gateways:\n    - {host: ipfs.io, auth_header_name: 'not a header'}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="header name"):
        config_module.load(str(p))


@responses.activate
def test_scanner_sends_the_token_header_to_the_primary_only(make_cfg, mock_session, monkeypatch):
    monkeypatch.setenv("CENSUS_GATEWAY_AUTH_FILEBASE", "tok-s3cr3t")
    cfg = make_cfg(census=CensusConfig(
        eth_metadata_source="api",
        public_gateways=(
            PublicGateway("ff-test.myfilebase.com", "filebase", None, "CENSUS_GATEWAY_AUTH_FILEBASE",
                          "primary", 0, 1_000_000, 1 << 30, 1, auth_header_name="x-filebase-gateway-token"),
            PublicGateway("ipfs.io", "shipyard"),
        ),
        per_host_min_interval_ms=0, routing_min_interval_ms=0, probe_retry_delay_ms=0, spread_public_budget=False,
    ))
    responses.add(method=responses.GET, url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/1",
                  json={"image": "ipfs://QmA/img.png"}, status=200)
    responses.add(method=responses.HEAD, url="https://ipfs.feralfile.com/ipfs/QmA/img.png", status=200,
                  headers={"Content-Type": "image/png", "Content-Length": "10"})
    responses.add(method=responses.HEAD, url="https://ff-test.myfilebase.com/ipfs/QmA/img.png", status=200,
                  headers={"Content-Type": "image/png", "Content-Length": "10"})
    responses.add(method=responses.GET, url="https://delegated-ipfs.dev/routing/v1/providers/QmA",
                  json={"Providers": [{"Schema": "peer", "ID": FF_PEER_IDS[0], "Protocols": ["transport-bitswap"]}]}, status=200)
    rows = _TokenScanner(cfg, mock_session).scan_token(TokenRef(chain="eth", contract="0xAbC", token_id="1", exhibition_id="ex1"))
    assert rows[1]["public_fetch"] == "ok:ff-test.myfilebase.com"
    for c in responses.calls:
        tok = c.request.headers.get("x-filebase-gateway-token")
        assert (tok == "tok-s3cr3t") == ("myfilebase" in c.request.url)
        assert c.request.headers.get("Authorization") is None
