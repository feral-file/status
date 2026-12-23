"""Issue #47: the universe must not silently drop contract-held tokens.

The /api/artworks LIST endpoint ignores ``includeSuccessfulSwap`` (its
request DTO has no such field), so list rows carry only the ACTIVE swap.
A token whose completed swap is no longer active -- observed when tokens
move into an FF-controlled bridge contract -- extracts to nothing from the
list payload and used to vanish from the census (21 Tezos works,
2026-08-25). Every artwork that resolves to no token now gets ONE
single-artwork re-fetch (that endpoint honors the flag); negatives are
remembered in the cache; shrink and recovery counts surface in diag.
"""

from __future__ import annotations

import json

import responses

import discovery


TEZOS_V2 = "KT1C4wTEST"
SHA_ID = "81cfe74a" * 8  # 64-hex artwork id, as Bitmark-era works have


def _exhibition(ex_id, updated_at="2026-08-01T00:00:00Z"):
    return {"id": ex_id, "slug": f"s-{ex_id}", "title": f"E {ex_id}", "updatedAt": updated_at}


def _mock_universe(cfg, *, artworks, contract_name="FeralfileExhibitionV2", chain="tezos", updated_at="2026-08-01T00:00:00Z"):
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibition-contracts",
        json={"result": [{
            "id": "c-ex1", "exhibitionID": "ex1", "address": TEZOS_V2,
            "blockchainType": chain, "name": contract_name,
        }]},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/exhibitions",
        json={"result": [_exhibition("ex1", updated_at)], "paging": {"offset": 0, "limit": 100, "total": 1}},
        status=200,
    )
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks",
        json={"result": artworks, "paging": {"offset": 0, "limit": 300, "total": len(artworks)}},
        status=200,
    )


def _single_artwork_calls(cfg, art_id):
    prefix = f"{cfg.feralfile.base_url}/api/artworks/{art_id}"
    return [c for c in responses.calls if c.request.url.startswith(prefix)]


@responses.activate
def test_contract_held_token_recovered_via_single_fetch(make_cfg, tmp_path):
    """List payload hides the completed swap; the single fetch resolves it."""
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")
    # List row: no swap at all (the completed swap is not the ACTIVE one),
    # artwork.id is a sha hash -> tezos extraction yields nothing.
    _mock_universe(cfg, artworks=[{"id": SHA_ID, "seriesID": "s1"}])
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks/{SHA_ID}",
        json={"result": {
            "id": SHA_ID, "seriesID": "s1",
            "successfulSwap": {
                "token": "724467221050",
                "contractAddress": TEZOS_V2,
                "blockchainType": "tezos",
            },
        }},
        status=200,
    )

    diag = discovery.refresh_universe(client=_client(cfg), cache=cache, cfg=cfg)

    toks = list(cache.walk_tokens())
    assert [(t.chain, t.contract, t.token_id) for t in toks] == [("tezos", TEZOS_V2, "724467221050")]
    assert diag["tokens_recovered_by_refetch"] == 1
    assert diag["artworks_unresolved"] == 0
    assert cache.exhibitions["ex1"].unresolved_artwork_ids == []


@responses.activate
def test_unresolved_artwork_recorded_and_refetched_on_next_refresh(make_cfg, tmp_path):
    """A token-less artwork is recorded, and a cached negative never masks a
    later recovery: the next refresh of the exhibition re-fetches it (the
    artwork may have been swapped or bridge-parked since -- the exact #47
    condition arising AFTER the first walk)."""
    cfg = make_cfg()
    cache_path = tmp_path / "state" / "token-cache.json"
    cache = discovery.TokenCache.load(cache_path)
    _mock_universe(cfg, artworks=[{"id": SHA_ID, "seriesID": "s1"}])
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks/{SHA_ID}",
        json={"result": {"id": SHA_ID, "seriesID": "s1"}},  # still no swap
        status=200,
    )

    diag = discovery.refresh_universe(client=_client(cfg), cache=cache, cfg=cfg)
    assert list(cache.walk_tokens()) == []
    assert diag["artworks_unresolved"] == 1
    assert cache.exhibitions["ex1"].unresolved_artwork_ids == [SHA_ID]
    assert len(_single_artwork_calls(cfg, SHA_ID)) == 1

    # Negative result survives the cache round-trip...
    reloaded = discovery.TokenCache.load(cache_path)
    assert reloaded.exhibitions["ex1"].unresolved_artwork_ids == [SHA_ID]

    # ...and the next refresh re-fetches it. This time the artwork HAS a
    # completed swap (became bridge-held after the first walk): recovered.
    responses.calls.reset()
    _mock_universe(cfg, artworks=[{"id": SHA_ID, "seriesID": "s1"}], updated_at="2026-08-02T00:00:00Z")
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks/{SHA_ID}",
        json={"result": {"id": SHA_ID, "seriesID": "s1", "successfulSwap": {
            "token": "724467221050", "contractAddress": TEZOS_V2, "blockchainType": "tezos"}}},
        status=200,
    )
    diag = discovery.refresh_universe(client=_client(cfg), cache=reloaded, cfg=cfg)
    assert len(_single_artwork_calls(cfg, SHA_ID)) == 1
    assert [t.token_id for t in reloaded.walk_tokens()] == ["724467221050"]
    assert diag["tokens_recovered_by_refetch"] == 1
    assert diag["artworks_unresolved"] == 0


@responses.activate
def test_refetch_error_is_counted_and_remembered(make_cfg, tmp_path):
    """An errored get_artwork must not erase the artwork from every diagnostic."""
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")
    _mock_universe(cfg, artworks=[{"id": SHA_ID, "seriesID": "s1"}])
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks/{SHA_ID}",
        json={"error": "boom"},
        status=500,
    )

    diag = discovery.refresh_universe(client=_client(cfg), cache=cache, cfg=cfg)
    assert diag["artworks_refetch_failed"] == 1
    assert diag["artworks_unresolved"] == 1
    assert cache.exhibitions["ex1"].unresolved_artwork_ids == [SHA_ID]


@responses.activate
def test_duplicate_list_rows_fetched_once(make_cfg, tmp_path):
    """The same artwork id twice in a page (shifting offset pagination) must
    not double-fetch or double-count."""
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")
    _mock_universe(cfg, artworks=[{"id": SHA_ID, "seriesID": "s1"}, {"id": SHA_ID, "seriesID": "s1"}])
    responses.add(
        method=responses.GET,
        url=f"{cfg.feralfile.base_url}/api/artworks/{SHA_ID}",
        json={"result": {"id": SHA_ID, "seriesID": "s1", "successfulSwap": {
            "token": "724467221050", "contractAddress": TEZOS_V2, "blockchainType": "tezos"}}},
        status=200,
    )

    diag = discovery.refresh_universe(client=_client(cfg), cache=cache, cfg=cfg)
    assert len(_single_artwork_calls(cfg, SHA_ID)) == 1
    assert diag["tokens_recovered_by_refetch"] == 1
    assert [t.token_id for t in cache.walk_tokens()] == ["724467221050"]


@responses.activate
def test_shrunk_exhibition_reported(make_cfg, tmp_path):
    """A refresh that loses tokens lands in diag[exhibitions_shrunk]."""
    cfg = make_cfg()
    cache = discovery.TokenCache.load(tmp_path / "state" / "token-cache.json")
    cache.exhibitions["ex1"] = discovery.ExhibitionEntry(
        id="ex1", slug=None, title="E ex1", updated_at="2026-07-01T00:00:00Z",
        contracts=[discovery.ContractRef(address=TEZOS_V2, chain="tezos", name="FeralfileExhibitionV2")],
        tokens=[
            discovery.TokenRef(chain="tezos", contract=TEZOS_V2, token_id="1", exhibition_id="ex1", artwork_id="a1"),
            discovery.TokenRef(chain="tezos", contract=TEZOS_V2, token_id="2", exhibition_id="ex1", artwork_id="a2"),
        ],
    )
    # Refresh (updatedAt changed) returns only one resolvable artwork; the
    # other is gone entirely.
    _mock_universe(
        cfg,
        artworks=[{"id": "a1", "seriesID": "s1", "successfulSwap": {
            "token": "1", "contractAddress": TEZOS_V2, "blockchainType": "tezos"}}],
        updated_at="2026-08-02T00:00:00Z",
    )

    diag = discovery.refresh_universe(client=_client(cfg), cache=cache, cfg=cfg)
    assert diag["exhibitions_shrunk"] == ["ex1"]
    assert len(list(cache.walk_tokens())) == 1


def _client(cfg):
    return discovery.FeralFileClient(base_url=cfg.feralfile.base_url, http_cfg=cfg.http)
