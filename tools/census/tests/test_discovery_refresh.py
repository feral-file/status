"""C13 / C27 (was C13a in v2): delta walk on `updatedAt`.

The cache controls which artworks endpoint is RE-FETCHED. The check
phase still walks every cached token regardless of which exhibitions
got refreshed.
"""

from __future__ import annotations

import responses

import discovery


def _exhibition_payload(ex_id, updated_at):
    # Mirrors the real /api/exhibitions response shape: no `contracts` key;
    # contracts live on /api/exhibition-contracts and are joined client-side.
    return {
        "id": ex_id,
        "slug": f"slug-{ex_id}",
        "title": f"Exhibition {ex_id}",
        "updatedAt": updated_at,
        "mintBlockchain": "ethereum",
    }


def _exhibition_contract(ex_id):
    # `name` must match a modern FF contract version so the discovery filter
    # treats the exhibition as walkable; V1/V2 are intentionally skipped.
    return {
        "id": f"contract-{ex_id}",
        "exhibitionID": ex_id,
        "address": f"0x{ex_id}",
        "blockchainType": "ethereum",
        "name": "FeralfileExhibitionV4",
    }


def _artwork(ex_id, artwork_suffix, *, series_id=None):
    # Modern FF contracts: tokenID = artwork.id directly. The `suffix` argument
    # is appended into the id so a single test can mock multiple artworks.
    # If `series_id` is None, the artwork gets a unique seriesID so the
    # check-time sampler treats it as its own group of one.
    return {
        "id": f"art-{ex_id}-{artwork_suffix}",
        "seriesID": series_id if series_id is not None else f"series-{ex_id}-{artwork_suffix}",
    }


@responses.activate
def test_unchanged_updatedAt_skips_artwork_list_refetch(make_cfg, tmp_path):
    """C27: unchanged exhibition is NOT re-walked, bumped one IS.

    Affirmative companion to C13 (negative direction).
    """
    cfg = make_cfg()

    cache_path = tmp_path / "state" / "token-cache.json"
    cache = discovery.TokenCache.load(cache_path)
    # Pre-seed two exhibitions in the cache with cached tokens.
    cache.exhibitions = {
        "ex1": discovery.ExhibitionEntry(
            id="ex1",
            slug="ex1",
            title="Ex 1",
            updated_at="2026-01-01T00:00:00Z",
            contracts=[discovery.ContractRef(address="0xex1", chain="eth")],
            tokens=[
                discovery.TokenRef(chain="eth", contract="0xex1", token_id="A", exhibition_id="ex1"),
            ],
        ),
        "ex2": discovery.ExhibitionEntry(
            id="ex2",
            slug="ex2",
            title="Ex 2",
            updated_at="2026-01-01T00:00:00Z",
            contracts=[discovery.ContractRef(address="0xex2", chain="eth")],
            tokens=[
                discovery.TokenRef(chain="eth", contract="0xex2", token_id="B", exhibition_id="ex2"),
            ],
        ),
    }
    cache.save()
    cache = discovery.TokenCache.load(cache_path)  # reload to mirror runtime

    # Mock /api/exhibition-contracts -- single call up front, joined per exhibition.
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [_exhibition_contract("ex1"), _exhibition_contract("ex2")]},
        status=200,
    )
    # Mock /api/exhibitions: ex1 bumped, ex2 unchanged.
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [
                _exhibition_payload("ex1", "2026-05-12T00:00:00Z"),  # bumped
                _exhibition_payload("ex2", "2026-01-01T00:00:00Z"),  # unchanged
            ],
            "paging": {"offset": 0, "limit": 100, "total": 2},
        },
        status=200,
    )
    # ONLY register the artworks endpoint for ex1; ex2 must NOT be called.
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={"result": [_artwork("ex1", "A2")], "paging": {"offset": 0, "limit": 300, "total": 1}},
        status=200,
        match=[responses.matchers.query_param_matcher({
            "exhibitionID": "ex1",
            "offset": "0",
            "limit": "300",
            "includeActiveSwap": "true",
            "includeSuccessfulSwap": "true",
        })],
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    diag = discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    assert "ex1" in diag["exhibitions_refreshed"]
    assert "ex2" in diag["exhibitions_skipped"]

    # If we had hit /api/artworks?exhibitionID=ex2, responses would have
    # raised a "ConnectionError: not registered" because we didn't add it.

    # AND tokens from BOTH exhibitions remain available for the check phase.
    walked = {(t.exhibition_id, t.token_id) for t in cache.walk_tokens()}
    assert ("ex2", "B") in walked, "unchanged exhibition's tokens still surveyed in check phase"
    assert ("ex1", "art-ex1-A2") in walked, "bumped exhibition got its fresh tokens (tokenID == artwork.id)"


@responses.activate
def test_cache_stores_every_edition(make_cfg, tmp_path):
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [_exhibition_contract("ex1")]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex1", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                _artwork("ex1", "E1", series_id="S1"),
                _artwork("ex1", "E2", series_id="S1"),
                _artwork("ex1", "E3", series_id="S1"),
                _artwork("ex1", "E4", series_id="S2"),
                _artwork("ex1", "E5", series_id="S2"),
                _artwork("ex1", "LONE", series_id=""),  # empty -> own group
            ],
            "paging": {"offset": 0, "limit": 300, "total": 6},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    discovery.refresh_universe(client=client, cache=cache, cfg=cfg)

    cached = {t.token_id for t in cache.walk_tokens()}
    assert cached == {
        "art-ex1-E1", "art-ex1-E2", "art-ex1-E3",
        "art-ex1-E4", "art-ex1-E5", "art-ex1-LONE",
    }


@responses.activate
def test_v2_contracts_extract_tokenid_from_successfulSwap(make_cfg, tmp_path):
    """V2 exhibitions store tokenID on swap.token, not on artwork.id."""
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    v2_contract = {
        "id": "contract-ex_v2",
        "exhibitionID": "ex_v2",
        "address": "0xFFV2",
        "blockchainType": "ethereum",
        "name": "FeralfileExhibitionV2",
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [v2_contract]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_v2", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                # successful swap takes priority over active
                {
                    "id": "art-ex_v2-1",
                    "seriesID": "series-1",
                    "successfulSwap": {
                        "token": "111222333",
                        "contractAddress": "0xFFV2",
                        "blockchainType": "ethereum",
                    },
                },
                # only active swap
                {
                    "id": "art-ex_v2-2",
                    "seriesID": "series-2",
                    "swap": {
                        "token": "444555666",
                        "contractAddress": "0xFFV2",
                        "blockchainType": "ethereum",
                    },
                },
                # missing both -> skipped (no tokenID anywhere)
                {"id": "art-ex_v2-3", "seriesID": "series-3"},
            ],
            "paging": {"offset": 0, "limit": 300, "total": 3},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    diag = discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    walked = {t.token_id for t in cache.walk_tokens()}
    assert walked == {"111222333", "444555666"}
    assert diag["exhibitions_unsupported_only"] == []


@responses.activate
def test_eth_v1_only_exhibition_counted_as_unsupported(make_cfg, tmp_path):
    """ETH V1 has no working metadata endpoint on feralfile-server (the
    swap.go switch hits its default and 500s). It is skipped. Tezos V1 is
    a different code path -- exercised by the test below.
    """
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    v1_contract = {
        "id": "contract-ex_v1",
        "exhibitionID": "ex_v1",
        "address": "0xFFV1",
        "blockchainType": "ethereum",
        "name": "FeralfileExhibitionV1",
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [v1_contract]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_v1", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    # No artworks mock registered: a successful skip means we never call it.

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    diag = discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    assert diag["exhibitions_unsupported_only"] == ["ex_v1"]
    assert list(cache.walk_tokens()) == []


@responses.activate
def test_tezos_v1_exhibition_is_walked_via_tzkt(make_cfg, tmp_path):
    """Tezos V1 contracts are walkable: the Tezos check path uses TZKT
    directly with (contract, artwork.id), so the contract-version switch on
    feralfile-server is irrelevant for them.
    """
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    tz_v1 = {
        "id": "contract-ex_tz_v1",
        "exhibitionID": "ex_tz_v1",
        "address": "KT1AAAA",
        "blockchainType": "tezos",
        "name": "FeralfileExhibitionV1",
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [tz_v1]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_tz_v1", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                {"id": "100200300", "seriesID": "tz-series-A"},
                {"id": "400500600", "seriesID": "tz-series-A"},
                {"id": "700800900", "seriesID": "tz-series-B"},
            ],
            "paging": {"offset": 0, "limit": 300, "total": 3},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    diag = discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    # Cache stores every edition; series sampling happens at check time.
    walked = sorted((t.chain, t.token_id) for t in cache.walk_tokens())
    assert walked == [
        ("tezos", "100200300"),
        ("tezos", "400500600"),
        ("tezos", "700800900"),
    ]
    assert diag["exhibitions_unsupported_only"] == []


@responses.activate
def test_tezos_v2_bridged_series_skips_hex_artworks_keeps_swapped_siblings(make_cfg, tmp_path):
    """FeralfileExhibitionV2 on Tezos: most artworks have a 64-char hex
    artwork.id (bridged from Bitmark) and no swap, so they'd hit TZKT with
    `tokenId=<hex>` and get HTTP 400. But ~6% of editions DO carry a
    successful swap whose `token` is the real on-chain decimal Tezos nat.
    Discovery should skip the hex-only artworks AND ingest the swapped
    siblings in the SAME series, so the series stays checkable.
    """
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    tz_v2 = {
        "id": "contract-ex_tz_v2_bridged",
        "exhibitionID": "ex_tz_v2_bridged",
        "address": "KT1BRIDGEDV2",
        "blockchainType": "tezos",
        "name": "FeralfileExhibitionV2",
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [tz_v2]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_tz_v2_bridged", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                # Two hex-id editions of series S1 with no swap -> skipped.
                {
                    "id": "0012000bb5788cf7ce5786255686cffab551f988628b41a3630226b51500e8b8",
                    "seriesID": "S1",
                    "metadata": {"lastBitmarkOwnerBeforeBurning": "abc"},
                },
                {
                    "id": "06152000884f3da421b5456679143fdf5e520fe678fe41ef68ba6f3ba293f916",
                    "seriesID": "S1",
                    "metadata": {"lastBitmarkOwnerBeforeBurning": "def"},
                },
                # One sibling in S1 carries a tezos swap with decimal token -> kept.
                {
                    "id": "1dc915a64eb87aa834c788f6ce5d56192f5b00cc739d789892fbaf5de1ddd46e",
                    "seriesID": "S1",
                    "successfulSwap": {
                        "token": "106716394448289501808231250623241250638766369976839271699615970638945408404516",
                        "contractAddress": "KT1BRIDGEDV2",
                        "blockchainType": "tezos",
                    },
                },
                # Lone series S2 with only a hex artwork -> entirely skipped (no rep).
                {
                    "id": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                    "seriesID": "S2",
                },
            ],
            "paging": {"offset": 0, "limit": 300, "total": 4},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    discovery.refresh_universe(client=client, cache=cache, cfg=cfg)

    walked = {(t.token_id, t.series_id) for t in cache.walk_tokens()}
    assert walked == {
        # S1 survives via the swapped sibling.
        ("106716394448289501808231250623241250638766369976839271699615970638945408404516", "S1"),
    }, walked


@responses.activate
def test_tezos_bridged_artwork_uses_swap_token(make_cfg, tmp_path):
    """Artworks bridged from Bitmark to Tezos have an on-chain tokenID
    distinct from artwork.id. The Tezos-targeted swap carries the real
    Tezos tokenID; we MUST prefer that over artwork.id, otherwise the
    TZKT lookup queries the wrong token.
    """
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    tz_contract = {
        "id": "contract-ex_tz_bridge",
        "exhibitionID": "ex_tz_bridge",
        "address": "KT1BRIDGE",
        "blockchainType": "tezos",
        "name": "FeralfileExhibitionV2",  # version is irrelevant for Tezos
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [tz_contract]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_tz_bridge", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                # Bridged-from-Bitmark: swap carries the real (decimal) Tezos tokenID.
                {
                    "id": "art-bridged-1",
                    "seriesID": "bridged-series",
                    "successfulSwap": {
                        "token": "11111111111",
                        "contractAddress": "KT1BRIDGE",
                        "blockchainType": "tezos",
                    },
                },
                # Native Tezos mint: no swap; artwork.id (decimal) is the tokenID.
                {"id": "22222222222", "seriesID": "native-series"},
                # Swap targets a DIFFERENT chain (e.g. eth): the artwork was
                # migrated to the ETH contract and does NOT live on this
                # Tezos contract. It must be skipped -- falling back to
                # artwork.id here would probe TZKT for a token that does not
                # exist on KT1BRIDGE (false metadata_error).
                {
                    "id": "33333333333",
                    "seriesID": "misroute-series",
                    "successfulSwap": {
                        "token": "ignore-this-eth-token",
                        "contractAddress": "0xETH",
                        "blockchainType": "ethereum",
                    },
                },
                # Degenerate swap with no blockchainType: cannot tell where it
                # points, so conservatively keep the artwork.id path.
                {
                    "id": "44444444444",
                    "seriesID": "degenerate-swap-series",
                    "successfulSwap": {"token": "55555"},
                },
            ],
            "paging": {"offset": 0, "limit": 300, "total": 4},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    walked = {(t.chain, t.token_id, t.artwork_id) for t in cache.walk_tokens()}
    assert walked == {
        ("tezos", "11111111111", "art-bridged-1"),  # swap.token wins
        ("tezos", "22222222222", "22222222222"),     # native: artwork.id
        # misroute-series is ABSENT: its swap targets the ETH contract.
        ("tezos", "44444444444", "44444444444"),     # chainless swap: artwork.id
    }


@responses.activate
def test_v2_eth_contract_rejects_foreign_chain_swap_token(make_cfg, tmp_path):
    """An exhibition pairs an ETH V2 and a Tezos V2 contract. Each artwork's
    swap completes on exactly ONE chain. Discovery pairs every artwork with
    every supported contract, so the ETH V2 path used to grab `swap.token`
    from a Tezos-completed swap and emit
    `/api/contracts/0xETHV2/tokens/<tezos-nat>`, which the server answers
    with HTTP 404 "swap not found". The ETH V2 contract must ONLY accept a
    swap that targets the ETH contract; the Tezos sibling contract still
    ingests the Tezos swap via its own (modern) path.
    """
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    eth_v2 = {
        "id": "contract-ex_mix-eth",
        "exhibitionID": "ex_mix",
        "address": "0x7A9EaV2",
        "blockchainType": "ethereum",
        "name": "FeralfileExhibitionV2",
    }
    tz_v2 = {
        "id": "contract-ex_mix-tz",
        "exhibitionID": "ex_mix",
        "address": "KT1C4wjV2",
        "blockchainType": "tezos",
        "name": "FeralfileExhibitionV2",
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [eth_v2, tz_v2]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_mix", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                # Swap completed on Tezos -> belongs to the Tezos contract
                # only. The ETH V2 contract must NOT claim this token.
                {
                    "id": "art-tz-swapped",
                    "seriesID": "series-tz",
                    "swap": {
                        "token": "60008061227841886528127468334175341946273158132567151190527063875168015935631",
                        "contractAddress": "KT1C4wjV2",
                        "blockchainType": "tezos",
                    },
                },
                # Swap completed on ETH -> the ETH V2 contract claims it.
                {
                    "id": "art-eth-swapped",
                    "seriesID": "series-eth",
                    "successfulSwap": {
                        "token": "106716394448289501808231250623241250638766369976839271699615970638945408404521",
                        "contractAddress": "0x7A9EaV2",
                        "blockchainType": "ethereum",
                    },
                },
            ],
            "paging": {"offset": 0, "limit": 300, "total": 2},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    walked = {(t.chain, t.contract, t.token_id) for t in cache.walk_tokens()}
    assert walked == {
        # Tezos swap -> only the Tezos contract, never 0x7A9EaV2.
        ("tezos", "KT1C4wjV2", "60008061227841886528127468334175341946273158132567151190527063875168015935631"),
        # ETH swap -> the ETH V2 contract.
        ("eth", "0x7A9EaV2", "106716394448289501808231250623241250638766369976839271699615970638945408404521"),
    }, walked


@responses.activate
def test_modern_contract_never_fabricates_token_for_migrated_artwork(make_cfg, tmp_path):
    """Bitmark-migrated artworks in a dual-contract (ETH modern + Tezos)
    exhibition live ONLY on the swap's destination contract. The sibling
    contract on the other chain must return no TokenRef -- the old
    artwork.id fallback fabricated tokens on the wrong chain (sha-hash ids
    probed on the ETH metadata endpoint, decimal ids probed on TZKT),
    producing false metadata_error findings.
    """
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")

    eth_modern = {
        "id": "contract-ex_dual-eth",
        "exhibitionID": "ex_dual",
        "address": "0xMODERN",
        "blockchainType": "ethereum",
        "name": "FeralfileExhibitionV4",
    }
    tz_contract = {
        "id": "contract-ex_dual-tz",
        "exhibitionID": "ex_dual",
        "address": "KT1DEST",
        "blockchainType": "tezos",
        "name": "FeralfileExhibitionV2",  # version irrelevant on Tezos
    }
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [eth_modern, tz_contract]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={
            "result": [_exhibition_payload("ex_dual", "2026-05-12T00:00:00Z")],
            "paging": {"offset": 0, "limit": 100, "total": 1},
        },
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={
            "result": [
                # Migrated to Tezos. artwork.id is a Bitmark sha hash; the
                # ETH contract must NOT claim it via the artwork.id path
                # (there is no digit guard on ETH).
                {
                    "id": "a" * 64,
                    "seriesID": "s-to-tz",
                    "successfulSwap": {
                        "token": "123456",
                        "contractAddress": "KT1DEST",
                        "blockchainType": "tezos",
                    },
                },
                # Migrated to ETH. artwork.id is decimal, so the Tezos digit
                # guard would NOT stop the fabricated ref -- the chain guard
                # must.
                {
                    "id": "77777",
                    "seriesID": "s-to-eth",
                    "successfulSwap": {
                        "token": "999",
                        "contractAddress": "0xMODERN",
                        "blockchainType": "ethereum",
                    },
                },
                # Swap targets a same-chain contract that is NOT part of this
                # exhibition: neither contract may claim it.
                {
                    "id": "88888",
                    "seriesID": "s-foreign-addr",
                    "successfulSwap": {
                        "token": "555",
                        "contractAddress": "0xELSEWHERE",
                        "blockchainType": "ethereum",
                    },
                },
            ],
            "paging": {"offset": 0, "limit": 300, "total": 3},
        },
        status=200,
    )

    import requests as _rq
    sess = _rq.Session()
    client = discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=sess)

    discovery.refresh_universe(client=client, cache=cache, cfg=cfg)
    walked = {(t.chain, t.contract, t.token_id) for t in cache.walk_tokens()}
    assert walked == {
        ("tezos", "KT1DEST", "123456"),
        ("eth", "0xMODERN", "999"),
    }, walked
