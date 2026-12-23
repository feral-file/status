"""Chain-sourced ETH metadata: tokenURI() over JSON-RPC, then the document.

Why: the FF API path layers feralfile.com's display decisions on the doc
(``alternativePreviewURI`` overlays, gateway rewrites). The 2026-09-08 census
counted filum's 128 tokens as CDN-hosted from the overlay while their on-chain
tokenURI already pointed at an all-IPFS doc. The census measures the token's
own survival path, so Ethereum reads the chain -- as Tezos already reads TZKT.
"""

from __future__ import annotations

import json

import pytest
import responses

import checks
import config as config_module
from census import _TokenScanner
from checks import HostBudgets, _abi_decode_string, resolve_token_uri
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from discovery import TokenRef

RPC = "https://rpc.example/v3/key"


def _abi_string(s: str) -> str:
    b = s.encode()
    return "0x" + format(32, "064x") + format(len(b), "064x") + b.hex().ljust(((len(b) + 31) // 32) * 64, "0")


def _token():
    return TokenRef(chain="eth", contract="0xabc", token_id="7", exhibition_id="ex1")


def _budgets():
    return HostBudgets(feralfile_workers=2, tzkt_workers=2, media_workers=2)


def test_abi_string_decode_roundtrip():
    assert _abi_decode_string(_abi_string("ipfs://QmZTed/7")) == "ipfs://QmZTed/7"
    with pytest.raises(ValueError):
        _abi_decode_string("0x1234")


def test_resolve_token_uri_forms():
    assert resolve_token_uri("ipfs://QmZ/7", "ipfs.feralfile.com") == "https://ipfs.feralfile.com/ipfs/QmZ/7"
    assert resolve_token_uri("https://ipfs.bitmark.com/ipfs/QmX/metadata.json", "ipfs.feralfile.com") == "https://ipfs.bitmark.com/ipfs/QmX/metadata.json"
    assert resolve_token_uri("data:application/json;base64,e30=", "g").startswith("data:")
    assert resolve_token_uri("ar://abc", "g") is None
    assert resolve_token_uri("", "g") is None


def _mock_rpc(uri: str):
    responses.add(method=responses.POST, url=RPC, json={"jsonrpc": "2.0", "id": 1, "result": _abi_string(uri)})


@responses.activate
def test_chain_metadata_reads_doc_named_by_token_uri(make_cfg, mock_session):
    cfg = make_cfg(census=CensusConfig(eth_doc_gateway="ipfs.feralfile.com"))
    _mock_rpc("ipfs://QmZTed/7")
    responses.add(method=responses.GET, url="https://ipfs.feralfile.com/ipfs/QmZTed/7",
                  json={"image": "ipfs://QmImg", "animation_url": "ipfs://QmArt?edition_number=7"}, status=200)
    finding, assets, status, token_uri = checks.check_eth_metadata_chain(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets(), rpc_url=RPC
    )
    assert finding is None and status == 200 and token_uri == "ipfs://QmZTed/7"
    assert [(a.kind, a.url) for a in assets] == [("image", "ipfs://QmImg"), ("animation_url", "ipfs://QmArt?edition_number=7")]
    # the eth_call encodes the selector + zero-padded token id
    body = json.loads(responses.calls[0].request.body)
    assert body["method"] == "eth_call"
    assert body["params"][0]["data"] == "0xc87b56dd" + format(7, "064x")


@responses.activate
def test_chain_metadata_rpc_error_is_metadata_error(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(method=responses.POST, url=RPC, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "execution reverted"}})
    finding, assets, status, token_uri = checks.check_eth_metadata_chain(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets(), rpc_url=RPC
    )
    assert finding is not None and finding.kind == "metadata_error" and "execution reverted" in finding.detail
    assert assets == [] and token_uri == ""


@responses.activate
def test_chain_metadata_doc_404_is_metadata_error(make_cfg, mock_session):
    cfg = make_cfg()
    _mock_rpc("https://ipfs.bitmark.com/ipfs/QmGone/metadata.json")
    responses.add(method=responses.GET, url="https://ipfs.bitmark.com/ipfs/QmGone/metadata.json", status=404)
    finding, assets, status, token_uri = checks.check_eth_metadata_chain(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets(), rpc_url=RPC
    )
    assert finding is not None and "HTTP 404" in finding.detail and status == 404


@responses.activate
def test_chain_metadata_data_uri_doc(make_cfg, mock_session):
    cfg = make_cfg()
    import base64
    doc = base64.b64encode(json.dumps({"image": "ipfs://QmD"}).encode()).decode()
    _mock_rpc(f"data:application/json;base64,{doc}")
    finding, assets, status, _ = checks.check_eth_metadata_chain(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets(), rpc_url=RPC
    )
    assert finding is None and status == 200 and [a.url for a in assets] == ["ipfs://QmD"]


@responses.activate
def test_scanner_uses_chain_when_rpc_configured_and_ignores_api_overlay(make_cfg, mock_session, monkeypatch):
    monkeypatch.setenv("CENSUS_ETH_RPC_URL", RPC)
    cfg = make_cfg(census=CensusConfig(public_gateways=(PublicGateway("ipfs.io", "shipyard"),), per_host_min_interval_ms=0, routing_min_interval_ms=0, probe_retry_delay_ms=0, spread_public_budget=False))
    assert config_module.eth_rpc_url(cfg) == RPC
    _mock_rpc("ipfs://QmZTed/7")
    responses.add(method=responses.GET, url="https://ipfs.feralfile.com/ipfs/QmZTed/7",
                  json={"image": "ipfs://QmImg", "animation_url": "ipfs://QmArt"}, status=200)
    # the API would say CDN (display overlay) -- it must not be consulted at all
    responses.add(method=responses.GET, url=f"{cfg.feralfile.base_url}/api/contracts/0xabc/tokens/7",
                  json={"image": "ipfs://QmImg", "animation_url": "https://cdn.feralfileassets.com/previews/x/index.html"}, status=200)
    for gw in ("ipfs.feralfile.com", "ipfs.io"):
        for u in (f"https://{gw}/ipfs/QmImg", f"https://{gw}/ipfs/QmArt"):
            responses.add(method=responses.HEAD, url=u, status=200, headers={"Content-Type": "image/png", "Content-Length": "10"})
    for cid in ("QmImg", "QmArt"):
        responses.add(method=responses.GET, url=f"https://delegated-ipfs.dev/routing/v1/providers/{cid}",
                      json={"Providers": [{"Schema": "peer", "ID": FF_PEER_IDS[0], "Protocols": ["transport-bitswap"]}]}, status=200)
    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    meta = rows[0]
    assert meta["resource"] == "metadata" and meta["url"] == "ipfs://QmZTed/7" and meta["host_or_gateway"] == "ipfs.feralfile.com" and meta["http_status"] == "200"
    anim = [r for r in rows if r["resource"] == "animation_url"][0]
    assert anim["url"] == "ipfs://QmArt" and anim["hosting"] == "ipfs" and anim["ipfs_feralfile_com_ok"] == "ok"
    assert anim["public_fetch"] == "ok:ipfs.io" and anim["verdict"] == "independent"
    assert not any("/api/contracts/" in c.request.url for c in responses.calls)


def test_chain_mode_without_rpc_refuses_to_run(make_cfg, mock_session, monkeypatch):
    monkeypatch.delenv("CENSUS_ETH_RPC_URL", raising=False)
    from census import run_census
    cfg = make_cfg(census=CensusConfig(eth_metadata_source="chain"))
    with pytest.raises(ValueError, match="CENSUS_ETH_RPC_URL"):
        run_census(cfg, session=mock_session)


def test_rpc_connection_error_keeps_the_provider_key_out_of_the_csv(make_cfg, mock_session, monkeypatch):
    """The exception text quotes the RPC path (the key); the CSV is public."""
    monkeypatch.setenv("CENSUS_ETH_RPC_URL", "https://127.0.0.1:9/v2/SECRETKEY")
    cfg = make_cfg(census=CensusConfig(per_host_min_interval_ms=0))
    rows = _TokenScanner(cfg, mock_session).scan_token(_token())
    assert rows[0]["detail"] == "tokenURI read failed: ConnectionError"
    assert "SECRETKEY" not in str(rows)


def test_config_rejects_bad_source_and_gateway():
    from config import Config, validate
    with pytest.raises(ValueError):
        validate(Config(census=CensusConfig(eth_metadata_source="indexer")))
    with pytest.raises(ValueError):
        validate(Config(census=CensusConfig(eth_doc_gateway="https://ipfs.feralfile.com")))
    validate(Config(census=CensusConfig(eth_metadata_source="api")))
