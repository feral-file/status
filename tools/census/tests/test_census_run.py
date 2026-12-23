"""End-to-end census run over a small mocked universe."""

from __future__ import annotations

import csv

import responses

import census as census_module
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from census import run_census


def _census_cfg(make_cfg, tmp_path, **census_overrides):
    census_dir = tmp_path / "census"
    defaults = dict(
        csv_dir=str(census_dir),
        checkpoint_path=str(census_dir / "census_checkpoint.json"),
    )
    defaults.update(census_overrides)
    # run_census refuses chain-sourced ETH metadata without an RPC; these
    # orchestration tests exercise the API path (chain path is covered in
    # test_check_eth_metadata_chain.py).
    defaults.setdefault("eth_metadata_source", "api")
    defaults.setdefault("public_gateways", (PublicGateway("ipfs.io", "shipyard"),))
    for knob in ("per_host_min_interval_ms", "routing_min_interval_ms"):
        defaults.setdefault(knob, 0)
    defaults.setdefault("spread_public_budget", False)
    return make_cfg(census=CensusConfig(**defaults))


def _mock_universe(cfg):
    """One exhibition, one modern ETH contract, two editions in one series."""
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [
                {"id": "ex1", "slug": "s", "title": "T", "updatedAt": "u1"}
            ],
            "paging": {"total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={
            "result": [
                {
                    "exhibitionID": "ex1",
                    "address": "0xAbCdEf",
                    "blockchainType": "ethereum",
                    "name": "FeralfileExhibitionV3",
                }
            ]
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                {"id": "t1", "seriesID": "s1"},
                {"id": "t2", "seriesID": "s1"},
            ],
            "paging": {"total": 2},
        },
        status=200,
    )
    for tid in ("t1", "t2"):
        responses.add(
            method=responses.GET,
            url=f"{cfg.feralfile.base_url}/api/contracts/0xAbCdEf/tokens/{tid}",
            json={
                "image": "ipfs://QmImg/img.png",
                "animation_url": "https://cdn.feralfileassets.com/foo.mp4",
            },
            status=200,
        )
    for gw in ("ipfs.feralfile.com", "ipfs.io"):
        responses.add(
            method=responses.HEAD,
            url=f"https://{gw}/ipfs/QmImg/img.png",
            status=200,
            headers={"Content-Type": "image/png", "Content-Length": "10"},
        )
    responses.add(
        method=responses.GET,
        url="https://delegated-ipfs.dev/routing/v1/providers/QmImg",
        json={"Providers": [{"Schema": "peer", "ID": FF_PEER_IDS[0], "Protocols": ["transport-bitswap"]}]},
        status=200,
    )
    responses.add(
        method=responses.HEAD,
        url="https://cdn.feralfileassets.com/foo.mp4",
        status=200,
        headers={"Content-Type": "video/mp4", "Content-Length": "5"},
    )


@responses.activate
def test_census_scans_every_edition_and_writes_one_csv(
    make_cfg, mock_session, tmp_path, state_dir
):
    cfg = _census_cfg(make_cfg, tmp_path)
    _mock_universe(cfg)

    summary = run_census(cfg, session=mock_session)

    # BOTH editions of the series are scanned -- no sampling in census mode.
    assert summary.tokens_scanned == 2
    assert summary.interrupted is False

    csv_files = list((tmp_path / "census").glob("token_census_*.csv"))
    assert len(csv_files) == 1
    rows = list(csv.reader(csv_files[0].open()))
    header, data = rows[0], rows[1:]
    assert header == census_module.csv_header_v2("ipfs.feralfile.com")
    # 2 tokens x (metadata + image + animation_url) = 6 rows.
    assert len(data) == 6

    by_col = [dict(zip(header, r)) for r in data]
    image_rows = [r for r in by_col if r["resource"] == "image"]
    assert all(r["hosting"] == "ipfs" and r["cid"] == "QmImg" for r in image_rows)
    assert all(
        r["ipfs_feralfile_com_ok"] == "ok"
        and r["public_fetch"] == "ok:ipfs.io"
        and r["verdict"] == "independent"
        for r in image_rows
    )
    cdn_rows = [r for r in by_col if r["resource"] == "animation_url"]
    assert all(
        r["hosting"] == "cdn" and r["http_status"] == "200" and r["content_type"] == "video/mp4"
        for r in cdn_rows
    )

    # Single-flight: shared image CID probed once per gateway (a probe is
    # one HEAD), not once per token.
    gateway_hits = [
        c.request.url for c in responses.calls if "/ipfs/QmImg/" in c.request.url
    ]
    assert len(gateway_hits) == 2  # ours + one public
    assert summary.probe_cache_hits > 0

    # Aggregates.
    assert summary.hosting_counts == {"ipfs": 2, "cdn": 2}
    assert summary.gateway_results == {"ipfs.feralfile.com": {"ok": 2, "fail": 0}}
    assert summary.verdict_counts == {"independent": 2}
    assert summary.cdn_healthy == 2 and summary.cdn_unhealthy == 0
    assert summary.metadata_errors == 0

    # Summary artifact next to the CSV.
    summary_md = csv_files[0].with_name("census_summary.md")
    assert summary_md.exists()
    md = summary_md.read_text()
    assert "Tokens scanned: 2/2" in md
    assert "t1" not in md  # aggregate only -- never per-token detail

    # The census NEVER touches alerting state.
    assert not (state_dir / "issues_index.json").exists()


@responses.activate
def test_census_resume_skips_completed_tokens_without_duplicates(
    make_cfg, mock_session, tmp_path
):
    cfg = _census_cfg(make_cfg, tmp_path)
    _mock_universe(cfg)

    first = run_census(cfg, session=mock_session)
    assert first.tokens_scanned == 2

    second = run_census(cfg, session=mock_session, resume=True)
    assert second.tokens_scanned == 0
    assert second.tokens_skipped_resume == 2

    csv_files = list((tmp_path / "census").glob("token_census_*.csv"))
    assert len(csv_files) == 1  # resume appends to the SAME file
    rows = list(csv.reader(csv_files[0].open()))[1:]
    identities = [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
    assert len(identities) == len(set(identities)) == 6


@responses.activate
def test_census_interrupt_writes_checkpoint(make_cfg, mock_session, tmp_path):
    """A set stop event ends the run cleanly: summary marked interrupted,
    checkpoint on disk."""
    import threading

    cfg = _census_cfg(make_cfg, tmp_path)
    _mock_universe(cfg)

    stop = threading.Event()
    stop.set()  # interrupt before any token is scanned
    summary = run_census(cfg, session=mock_session, stop_event=stop)

    assert summary.interrupted is True
    assert summary.tokens_scanned == 0
    assert (tmp_path / "census" / "census_checkpoint.json").exists()
    csv_files = list((tmp_path / "census").glob("token_census_*.csv"))
    assert len(csv_files) == 1  # header-only CSV is still a valid artifact
    summary_md = csv_files[0].with_name("census_summary.md")
    assert "INTERRUPTED" in summary_md.read_text()
