"""The "ours" gateway probe retries one transient failure before recording fail.

Issue feral-file/agentic-workflows#48: gateways are load-balanced across
nodes that answer inconsistently -- one HEAD times out or returns HTTP 410
and the next succeeds. A single transport-level failure must not land in
the census CSV as a finding. (The public fetch has its own rules in
checks.fetch_from_public_gateway; see test_census_v2_public_fetch.py.)
"""

from __future__ import annotations

import requests
import responses

from census import _TokenScanner, _retryable_probe_failure
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from discovery import TokenRef

OURS = "ipfs.feralfile.com"


def _token(token_id="1"):
    return TokenRef(chain="eth", contract="0xAbC", token_id=token_id, exhibition_id="ex1")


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


def _retry_cfg(make_cfg, **census_overrides):
    census_overrides.setdefault("eth_metadata_source", "api")
    census_overrides.setdefault("probe_retry_delay_ms", 0)  # keep tests instant
    census_overrides.setdefault("public_gateways", (PublicGateway("ipfs.io", "shipyard"),))
    census_overrides.setdefault("per_host_min_interval_ms", 0)
    census_overrides.setdefault("routing_min_interval_ms", 0)
    census_overrides.setdefault("spread_public_budget", False)
    return make_cfg(census=CensusConfig(**census_overrides))


def _other_signals_ok(ref="QmA/img.png", cid="QmA"):
    """Public fetch + routing succeed; the test is about the ours probe."""
    _head(f"https://ipfs.io/ipfs/{ref}", 200)
    responses.add(method=responses.GET, url=f"https://delegated-ipfs.dev/routing/v1/providers/{cid}",
                  json={"Providers": [{"Schema": "peer", "ID": FF_PEER_IDS[0], "Protocols": ["transport-bitswap"]}]}, status=200)


def _gateway_calls(url_prefix):
    return [c for c in responses.calls if c.request.url.startswith(url_prefix)]


# -- classifier --


def test_retryable_classifier():
    assert _retryable_probe_failure("fail: HEAD failed: HTTPSConnectionPool(...): Read timed out")
    assert _retryable_probe_failure("fail: range-GET failed: ('Connection aborted.', ...)")
    assert _retryable_probe_failure("fail: HTTP 410 from media host")
    assert _retryable_probe_failure("fail: HTTP 503 from media host")
    assert _retryable_probe_failure("fail: HTTP 522 from media host")  # Cloudflare origin timeout
    assert _retryable_probe_failure("fail: dns_resolution_failed: host=ipfs.io")
    # 429 is the gateway shedding load; retrying doubles the volume it refused
    assert not _retryable_probe_failure("fail: HTTP 429 from media host")
    assert not _retryable_probe_failure("fail: HTTP 404 from media host")
    assert not _retryable_probe_failure("fail: HTTP 403 from media host")
    assert not _retryable_probe_failure("fail: unexpected content-type: text/plain")
    assert not _retryable_probe_failure("fail: unsafe_redirect_target: scheme=https host=169.254.1.1")
    assert not _retryable_probe_failure("fail: media content-length is zero")
    assert not _retryable_probe_failure("fail: redirect-budget-exhausted")
    assert not _retryable_probe_failure("ok")


# -- probe behaviour --


@responses.activate
def test_transport_failure_recovers_on_retry(make_cfg, mock_session):
    cfg = _retry_cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok()
    # attempt 1: the redirect walk's transport error IS the attempt's answer
    # (one request); attempt 2 (fresh session): healthy.
    responses.add(method=responses.HEAD, url=url, body=requests.exceptions.ConnectionError("boom"))
    _head(url, 200)

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())

    asset = [r for r in rows if r["resource"] != "metadata"][0]
    assert asset["ipfs_feralfile_com_ok"] == "ok"
    assert scanner.retry_recovered == 1
    assert scanner.retry_still_failed == 0


@responses.activate
def test_http_410_recovers_on_retry(make_cfg, mock_session):
    cfg = _retry_cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok()
    # attempt 1: the single probe HEAD sees 410; attempt 2 (fresh session): 200
    _head(url, 410)
    _head(url, 200)

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())

    asset = [r for r in rows if r["resource"] != "metadata"][0]
    assert asset["ipfs_feralfile_com_ok"] == "ok"
    assert scanner.retry_recovered == 1


@responses.activate
def test_persistent_failure_recorded_with_retry_marker(make_cfg, mock_session):
    cfg = _retry_cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok()
    responses.add(method=responses.HEAD, url=url, body=requests.exceptions.ConnectionError("boom"))
    responses.add(method=responses.HEAD, url=url, body=requests.exceptions.ConnectionError("boom"))

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())

    asset = [r for r in rows if r["resource"] != "metadata"][0]
    assert asset["ipfs_feralfile_com_ok"].startswith("fail: HEAD failed")
    assert asset["ipfs_feralfile_com_ok"].endswith("(after retry)")
    assert scanner.retry_recovered == 0
    assert scanner.retry_still_failed == 1


@responses.activate
def test_content_shaped_failure_is_not_retried(make_cfg, mock_session):
    cfg = _retry_cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok()
    _head(url, 404)

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())

    asset = [r for r in rows if r["resource"] != "metadata"][0]
    assert asset["ipfs_feralfile_com_ok"] == "fail: HTTP 404 from media host"
    assert scanner.retry_recovered == 0
    assert scanner.retry_still_failed == 0
    # one probe = one HEAD; no retry
    assert len(_gateway_calls(f"https://{OURS}/")) == 1


@responses.activate
def test_retry_disabled_by_config(make_cfg, mock_session):
    cfg = _retry_cfg(make_cfg, probe_retry_once=False)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok()
    responses.add(method=responses.HEAD, url=url, body=requests.exceptions.ConnectionError("boom"))

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())

    asset = [r for r in rows if r["resource"] != "metadata"][0]
    assert asset["ipfs_feralfile_com_ok"].startswith("fail: HEAD failed")
    assert scanner.retry_still_failed == 0
    # one attempt = one HEAD; retry disabled, so nothing follows
    assert len(_gateway_calls(f"https://{OURS}/")) == 1


@responses.activate
def test_dns_failure_recovers_on_retry(make_cfg, mock_session, monkeypatch):
    """A one-off resolver error (gaierror) must be retried, not recorded as a
    permanent unsafe_redirect_target (review finding on issue #48).

    Uses a REAL socket.gaierror through _is_safe_target -- not a stubbed
    verdict -- so reverting the tri-state mapping (None -> False on DNS
    failure) fails this test rather than surviving the suite (round-2
    mutation finding).
    """
    import socket

    cfg = _retry_cfg(make_cfg)
    _mock_eth_metadata(cfg, "1", {"image": "ipfs://QmA/img.png"})
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok()
    _head(url, 200)

    state = {"raised": False}

    def flaky_getaddrinfo(host, *args, **kwargs):
        if host == OURS and not state["raised"]:
            state["raised"] = True
            raise socket.gaierror("temporary failure in name resolution")
        # Any public address satisfies the SSRF guard; HTTP itself is mocked.
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("socket.getaddrinfo", flaky_getaddrinfo)

    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())

    asset = [r for r in rows if r["resource"] != "metadata"][0]
    assert asset["ipfs_feralfile_com_ok"] == "ok"
    assert scanner.retry_recovered == 1


def test_terminal_3xx_is_retryable():
    """A 30x without Location ends the walk with a 3xx in hand: node
    inconsistency, not a content verdict."""
    assert _retryable_probe_failure("fail: HTTP 301 from media host")
    assert _retryable_probe_failure("fail: HTTP 302 from media host (after retry)")
    assert not _retryable_probe_failure("fail: HTTP 404 from media host")
