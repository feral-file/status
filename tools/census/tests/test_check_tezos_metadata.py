"""C4: Tezos metadata check via TZKT."""

from __future__ import annotations

import responses

import checks
from checks import HostBudgets
from discovery import TokenRef


def _token():
    return TokenRef(chain="tezos", contract="KT1abc", token_id="42", exhibition_id="ex1")


def _budgets():
    return HostBudgets(feralfile_workers=2, tzkt_workers=2, media_workers=2)


@responses.activate
def test_tzkt_ok_extracts_assets(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(
        method=responses.GET,
        url=f"{cfg.tezos.tzkt_base_url}/v1/tokens",
        json=[
            {
                "metadata": {
                    "artifactUri": "ipfs://QmArtifact",
                    "displayUri": "ipfs://QmDisplay",
                    "thumbnailUri": "ipfs://QmThumb",
                }
            }
        ],
        status=200,
    )
    finding, assets, status = checks.check_tezos_metadata(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets()
    )
    assert finding is None
    assert status == 200
    kinds = {a.kind for a in assets}
    assert kinds == {"artifactUri", "displayUri", "thumbnailUri"}


@responses.activate
def test_tzkt_empty_array_is_error(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(
        method=responses.GET,
        url=f"{cfg.tezos.tzkt_base_url}/v1/tokens",
        json=[],
        status=200,
    )
    finding, assets, status = checks.check_tezos_metadata(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets()
    )
    assert finding is not None
    assert finding.kind == "metadata_error"
    assert assets == []


@responses.activate
def test_tzkt_503_is_error(make_cfg, mock_session):
    cfg = make_cfg()
    responses.add(
        method=responses.GET,
        url=f"{cfg.tezos.tzkt_base_url}/v1/tokens",
        status=503,
    )
    finding, _, _status = checks.check_tezos_metadata(
        _token(), session=mock_session, cfg=cfg, budgets=_budgets()
    )
    assert finding is not None
    assert finding.kind == "metadata_error"
    assert "HTTP 503" in finding.detail
