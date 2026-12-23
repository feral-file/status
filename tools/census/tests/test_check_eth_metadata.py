"""C3: ETH metadata check happy path + error paths."""

from __future__ import annotations

import responses

import checks
from checks import HostBudgets
from discovery import TokenRef


def _token():
    return TokenRef(chain="eth", contract="0xabc", token_id="1", exhibition_id="ex1")


def _budgets():
    return HostBudgets(feralfile_workers=2, tzkt_workers=2, media_workers=2)


@responses.activate
def test_eth_metadata_ok_extracts_assets(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/contracts/0xabc/tokens/1",
        json={"image": "ipfs://QmImage", "animation_url": "ipfs://QmAnim"},
        status=200,
    )
    finding, assets, status = checks.check_eth_metadata(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets()
    )
    assert finding is None
    assert status == 200
    assert {a.kind for a in assets} == {"image", "animation_url"}


@responses.activate
def test_eth_metadata_500_emits_metadata_error(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/contracts/0xabc/tokens/1",
        status=500,
    )
    finding, assets, status = checks.check_eth_metadata(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets()
    )
    assert finding is not None
    assert finding.kind == "metadata_error"
    assert "HTTP 500" in finding.detail
    assert status == 500
    assert assets == []


@responses.activate
def test_eth_metadata_malformed_json_is_error(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/contracts/0xabc/tokens/1",
        body="not json",
        status=200,
        content_type="application/json",
    )
    finding, assets, status = checks.check_eth_metadata(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets()
    )
    assert finding is not None
    assert finding.kind == "metadata_error"
    assert assets == []
