"""Exhibitions + artworks discovery + token cache management.

Hits the Feral File public API:
  - ``GET /api/exhibitions?offset=&limit=`` -- paginated list. Exhibitions in
    this response do NOT carry contract info; contracts live on a separate
    route.
  - ``GET /api/exhibition-contracts`` -- flat list of all exhibition contract
    bindings, returned in one shot. We index by exhibitionID and join into
    the exhibition cache before walking artworks.
  - ``GET /api/artworks?exhibitionID=&offset=&limit=`` -- artworks for one
    exhibition. The upstream server hard-caps ``limit`` at 300; we honor
    that here.

The on-chain token id depends on the contract version, mirroring the
server's `getEthTokenMetadata` switch:
  - V3, V4*, Airdrop: tokenID = artwork.id (the artwork's own id field).
  - V2:               tokenID = swap.token (from `successfulSwap`, fall
                      back to active `swap`). Requires
                      `includeSuccessfulSwap=true` + `includeActiveSwap=true`
                      on the artworks call.
  - V1 / unknown:     the server's metadata endpoint 500s, so we skip them
                      and record the count in diagnostics.

The cache holds the full exhibition -> contracts -> tokens universe. The
*delta* check controls only whether ``/api/artworks`` is re-fetched for a
given exhibition; the check phase still walks EVERY cached token every
run (principle #6).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import requests
from urllib.parse import quote


log = logging.getLogger(__name__)


# -- domain types --


@dataclass
class TokenRef:
    chain: str  # "eth" | "tezos"
    contract: str
    token_id: str
    exhibition_id: str
    artwork_id: str | None = None
    series_id: str | None = None


@dataclass
class ContractRef:
    address: str
    chain: str
    name: str | None = None


@dataclass
class ExhibitionEntry:
    id: str
    slug: str | None
    title: str | None
    updated_at: str | None
    contracts: list[ContractRef] = field(default_factory=list)
    tokens: list[TokenRef] = field(default_factory=list)
    # Artworks that produced no TokenRef on any supported contract AND whose
    # single-artwork re-fetch (see refresh_universe) also resolved nothing --
    # e.g. Bitmark-era works not yet swapped, or a re-fetch that errored.
    # Pure bookkeeping for the "universe never shrinks silently" accounting;
    # they are re-fetched again on the NEXT refresh of their exhibition (an
    # artwork can become resolvable later -- e.g. swapped, or parked in a
    # bridge contract -- and a cached negative must not mask that).
    unresolved_artwork_ids: list[str] = field(default_factory=list)


# -- client --


class FeralFileClient:
    """Thin paginated client over feralfile.com public routes."""

    def __init__(self, *, base_url: str, http_cfg, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.http_cfg = http_cfg
        self.session = session or requests.Session()
        self._timeout = (
            float(http_cfg.connect_timeout_sec),
            float(http_cfg.read_timeout_sec),
        )

    def list_exhibitions(self, *, page_size: int = 100) -> Iterator[dict[str, Any]]:
        offset = 0
        while True:
            url = f"{self.base_url}/api/exhibitions"
            params = {"offset": offset, "limit": page_size}
            resp = self.session.get(url, params=params, timeout=self._timeout)
            resp.raise_for_status()
            payload = resp.json() or {}
            result = payload.get("result") or []
            for ex in result:
                yield ex
            paging = payload.get("paging") or {}
            total = paging.get("total")
            if total is None:
                if len(result) < page_size:
                    break
            else:
                offset += len(result)
                if offset >= total or not result:
                    break
                continue
            offset += len(result)

    def list_exhibition_contracts(self) -> Iterator[dict[str, Any]]:
        """GET /api/exhibition-contracts.

        Returns the full set in one shot (no pagination params accepted by
        the upstream). Each entry carries `exhibitionID`, `address`,
        `blockchainType`, `name`. We index this client-side into the
        exhibition map before walking artworks.
        """
        url = f"{self.base_url}/api/exhibition-contracts"
        resp = self.session.get(url, timeout=self._timeout)
        resp.raise_for_status()
        payload = resp.json() or {}
        for c in payload.get("result", []) or []:
            yield c

    def get_artwork(self, artwork_id: str) -> dict[str, Any] | None:
        """GET /api/artworks/<id> with BOTH swap relations included.

        The LIST endpoint ignores ``includeSuccessfulSwap`` (its request DTO
        has no such field), so list rows only ever carry the ACTIVE swap
        (payment/processing/complete). A token whose completed swap is no
        longer the active one -- observed when tokens move into an
        FF-controlled bridge contract -- extracts to nothing from the list
        payload alone. The single-artwork endpoint does support the flag;
        this is the recovery path (agentic-workflows#47).
        """
        url = f"{self.base_url}/api/artworks/{quote(str(artwork_id), safe='')}"
        params = {"includeActiveSwap": "true", "includeSuccessfulSwap": "true"}
        resp = self.session.get(url, params=params, timeout=self._timeout)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        result = (resp.json() or {}).get("result")
        return result if isinstance(result, dict) else None

    def list_artworks(self, *, exhibition_id: str, page_size: int = 300) -> Iterator[dict[str, Any]]:
        # Server caps limit at 300; we never request more.
        capped = min(page_size, 300)
        offset = 0
        while True:
            url = f"{self.base_url}/api/artworks"
            # V2 exhibitions store the on-chain tokenID on the swap relation,
            # not on the artwork itself. Asking for both swap variants on
            # every call keeps a single client path for modern + V2 -- the
            # extra payload is small and modern artworks just ignore it.
            params = {
                "exhibitionID": exhibition_id,
                "offset": offset,
                "limit": capped,
                "includeActiveSwap": "true",
                "includeSuccessfulSwap": "true",
            }
            resp = self.session.get(url, params=params, timeout=self._timeout)
            resp.raise_for_status()
            payload = resp.json() or {}
            result = payload.get("result") or []
            for art in result:
                yield art
            paging = payload.get("paging") or {}
            total = paging.get("total")
            if total is None:
                if len(result) < capped:
                    break
            else:
                offset += len(result)
                if offset >= total or not result:
                    break
                continue
            offset += len(result)


# -- cache --


# v2 (2026-05): tokens carry series_id. v1 caches are rebuilt on load.
CACHE_VERSION = 2


class TokenCache:
    """Local JSON snapshot of the discovered universe.

    Corruption is non-fatal (log + rebuild).
    """

    def __init__(self, path: Path, exhibitions: dict[str, ExhibitionEntry], synced_at: str | None):
        self.path = Path(path)
        self.exhibitions = exhibitions
        self.synced_at = synced_at

    @classmethod
    def load(cls, path: str | Path) -> "TokenCache":
        p = Path(path)
        if not p.exists():
            return cls(path=p, exhibitions={}, synced_at=None)
        try:
            with p.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (json.JSONDecodeError, OSError) as e:
            log.warning(
                "token-cache.json unreadable (%s); rebuilding from scratch", e
            )
            return cls(path=p, exhibitions={}, synced_at=None)

        if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
            log.warning(
                "token-cache.json schema mismatch (version=%r); rebuilding",
                raw.get("version") if isinstance(raw, dict) else None,
            )
            return cls(path=p, exhibitions={}, synced_at=None)

        exh_blob = raw.get("exhibitions") or {}
        exhibitions: dict[str, ExhibitionEntry] = {}
        for ex_id, payload in exh_blob.items():
            if not isinstance(payload, dict):
                continue
            contracts = []
            for c in payload.get("contracts", []) or []:
                if not isinstance(c, dict):
                    continue
                contracts.append(
                    ContractRef(
                        address=str(c.get("address", "")),
                        chain=str(c.get("chain", "")),
                        name=c.get("name"),
                    )
                )
            tokens = []
            for t in payload.get("tokens", []) or []:
                if not isinstance(t, dict):
                    continue
                tokens.append(
                    TokenRef(
                        chain=str(t.get("chain", "")),
                        contract=str(t.get("contract_address", "")),
                        token_id=str(t.get("token_id", "")),
                        exhibition_id=str(ex_id),
                        artwork_id=t.get("artwork_id"),
                        series_id=t.get("series_id"),
                    )
                )
            exhibitions[str(ex_id)] = ExhibitionEntry(
                id=str(ex_id),
                slug=payload.get("slug"),
                title=payload.get("title"),
                updated_at=payload.get("updatedAt"),
                contracts=contracts,
                tokens=tokens,
                # Absent in caches written before agentic-workflows#47's fix: treated as
                # "nothing known", so every unresolved artwork gets one fetch.
                unresolved_artwork_ids=[
                    str(a) for a in payload.get("unresolved_artwork_ids", []) or []
                ],
            )
        return cls(path=p, exhibitions=exhibitions, synced_at=raw.get("synced_at"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "synced_at": self.synced_at or datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "exhibitions": {
                ex_id: {
                    "slug": ex.slug,
                    "title": ex.title,
                    "updatedAt": ex.updated_at,
                    "contracts": [
                        {"address": c.address, "chain": c.chain, "name": c.name}
                        for c in ex.contracts
                    ],
                    "tokens": [
                        {
                            "token_id": t.token_id,
                            "contract_address": t.contract,
                            "chain": t.chain,
                            "artwork_id": t.artwork_id,
                            "series_id": t.series_id,
                        }
                        for t in ex.tokens
                    ],
                    "unresolved_artwork_ids": list(ex.unresolved_artwork_ids),
                }
                for ex_id, ex in self.exhibitions.items()
            },
        }
        tmp_dir = str(self.path.parent)
        fd, tmp_path = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=tmp_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None  # rename consumed it
            os.chmod(self.path, 0o600)
            dir_fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def walk_tokens(self) -> Iterator[TokenRef]:
        for ex in self.exhibitions.values():
            for t in ex.tokens:
                yield t


# -- universe walk + delta refresh --


def _coerce_chain(blockchain_type: str | None) -> str:
    if not blockchain_type:
        return ""
    v = blockchain_type.strip().lower()
    if v in ("eth", "ethereum"):
        return "eth"
    if v in ("tez", "tezos", "xtz"):
        return "tezos"
    return v


def _index_exhibition_contracts(rows: Iterator[dict[str, Any]]) -> dict[str, list[ContractRef]]:
    """Index the /api/exhibition-contracts result into exhibitionID -> contracts."""
    out: dict[str, list[ContractRef]] = {}
    for c in rows:
        if not isinstance(c, dict):
            continue
        exhibition_id = c.get("exhibitionID") or c.get("exhibition_id")
        addr = c.get("address")
        if not exhibition_id or not addr:
            continue
        chain = _coerce_chain(c.get("blockchainType"))
        out.setdefault(str(exhibition_id), []).append(
            ContractRef(address=str(addr), chain=chain, name=c.get("name"))
        )
    return out


# Contract name buckets matching the server's metadata-endpoint switch
# (feral-file-server/api/swap.go:getEthTokenMetadata):
#   - "modern" -> tokenID is the artwork's id field (V3+, V4*, Airdrop)
#   - "v2"     -> tokenID is the swap's token field (V2)
#   - everything else (V1, unknown) -> the server returns 500; we skip.
_MODERN_CONTRACT_NAMES = frozenset({
    "FeralfileExhibitionV3",
    "FeralfileExhibitionV4",
    "FeralfileExhibitionV4_2",
    "FeralfileExhibitionV4_3",
    "FeralfileExhibitionV4_4",
    "FeralfileExhibitionV4_5",
    "FeralFileAirdropV1",
})
_V2_CONTRACT_NAMES = frozenset({"FeralfileExhibitionV2"})


def _contract_kind(name: str | None, chain: str) -> str:
    """Return "modern", "v2", or "unsupported" for a contract.

    Tezos contracts (any version) are always "modern" because the Tezos
    check path bypasses feralfile-server entirely and queries TZKT with
    ``(contract, artwork.id)``. The contract-version switch matters only
    on the ETH side, where the server's metadata endpoint dispatches:
      - V3+/V4*/Airdrop   -> tokenID = artwork.id     -> "modern"
      - V2                -> tokenID = swap.token     -> "v2"
      - V1 / unknown      -> server 500s              -> "unsupported"
    """
    if chain == "tezos":
        return "modern"
    if not name:
        return "unsupported"
    if name in _MODERN_CONTRACT_NAMES:
        return "modern"
    if name in _V2_CONTRACT_NAMES:
        return "v2"
    return "unsupported"


def _extract_artwork_token(art: dict[str, Any], contract: ContractRef, exhibition_id: str, *, kind: str) -> TokenRef | None:
    """Map an /api/artworks payload to a ``TokenRef`` for one contract.

    Token-id resolution mirrors the server's metadata endpoint and TZKT
    semantics:
      - kind == "v2" (ETH V2): tokenID = swap.token (successfulSwap, falling
        back to active swap). The V2 metadata path queries Swap by
        (contract, token).
      - kind == "modern":
        * A swap records WHERE the artwork was migrated: it lives on the
          swap's (blockchainType, contractAddress) destination and ONLY
          there. Swap targets THIS contract -> tokenID = swap.token.
        * Swap targets a DIFFERENT chain or contract -> the artwork does
          not exist on this contract; return None. Falling back to
          artwork.id here fabricates a token on the wrong chain (a
          Bitmark artwork migrated to Tezos would be probed on the ETH
          sibling contract with its sha-hash artwork.id and vice versa),
          producing false metadata_error findings.
        * No swap (native ETH V3+/V4*/Airdrop, native Tezos mint) ->
          tokenID = artwork.id -- the same id the server's
          Artwork.Get(ID, ExhibitionID) lookup uses on the ETH path, and
          the same id TZKT indexes on the Tezos path for native mints.
        * Swap present but missing `blockchainType` (degenerate data) ->
          conservative fallback to artwork.id, matching the no-swap path.
    """
    if kind == "v2":
        # An exhibition can pair the same artwork with several contracts
        # (e.g. an ETH V2 and a Tezos V2 contract). The artwork's swap
        # belongs to exactly one of them; `swap.token` is an on-chain id
        # scoped to (swap.contractAddress, swap.blockchainType). Attributing
        # a Tezos swap's token to the ETH contract makes the server's
        # Swap-by-(contract, token) lookup miss -> HTTP 404 "swap not
        # found". Only accept a swap that targets THIS contract -- mirrors
        # the chain guard already applied in the "modern" branch below.
        swap = art.get("successfulSwap") or art.get("swap")
        if not isinstance(swap, dict):
            return None
        swap_chain = _coerce_chain(swap.get("blockchainType"))
        if swap_chain and swap_chain != contract.chain:
            return None
        swap_addr = swap.get("contractAddress")
        if swap_addr and str(swap_addr).lower() != contract.address.lower():
            return None
        token_id = swap.get("token")
    elif kind == "modern":
        token_id = None
        swap = art.get("successfulSwap") or art.get("swap")
        if isinstance(swap, dict):
            swap_chain = _coerce_chain(swap.get("blockchainType"))
            if swap_chain:
                # The swap names the migration destination. If it is not
                # THIS contract, the artwork does not live here -- do NOT
                # invent a token from artwork.id on the wrong chain.
                if swap_chain != contract.chain:
                    return None
                swap_addr = swap.get("contractAddress")
                if swap_addr and str(swap_addr).lower() != contract.address.lower():
                    return None
                if swap.get("token"):
                    token_id = swap["token"]
        if not token_id:
            token_id = art.get("id")
    else:
        return None

    if not token_id:
        return None

    token_id_str = str(token_id)
    # TZKT requires tokenId to be a decimal nat. FeralfileExhibitionV2 on
    # Tezos (artworks bridged from Bitmark) exposes no swap data, so
    # artwork.id ends up being a 64-char sha hash that TZKT 400s on.
    if contract.chain == "tezos" and not token_id_str.isdigit():
        return None

    series_id = art.get("seriesID")
    return TokenRef(
        chain=contract.chain,
        contract=contract.address,
        token_id=token_id_str,
        exhibition_id=exhibition_id,
        artwork_id=str(art.get("id") or ""),
        series_id=str(series_id) if series_id else None,
    )


def refresh_universe(
    *,
    client: FeralFileClient,
    cache: TokenCache,
    cfg,
) -> dict[str, Any]:
    """Walk exhibitions and update the cache.

    Returns a dict of diagnostics for the run summary::
      {
        "exhibitions_seen": int,
        "exhibitions_refreshed": list[str],
        "exhibitions_skipped": list[str],
        "exhibitions_unsupported_only": list[str],  # V1/unknown; metadata 500s
        "tokens_total": int,
        "tokens_recovered_by_refetch": int,   # resolved only via get_artwork
        "artworks_unresolved": int,           # no token on any contract (whole cache)
        "artworks_refetch_failed": int,       # get_artwork errored this run
        "exhibitions_shrunk": list[str],      # refreshed to FEWER tokens than cached
      }

    A refreshed exhibition may legitimately hold artworks that resolve to no
    token (e.g. Bitmark-era works not yet swapped). But the LIST payload can
    also hide a real token: it never carries ``successfulSwap`` (the list DTO
    ignores that flag), so a token whose completed swap stopped being the
    ACTIVE swap -- tokens parked in an FF bridge contract -- would silently
    drop out of the universe (agentic-workflows#47: 21 Tezos works, census 34,987 vs
    35,008). Every artwork that resolves to nothing is therefore re-fetched
    once via the single-artwork endpoint (which does honor
    ``includeSuccessfulSwap``) on every refresh of its exhibition; negative
    results are recorded in the cache for accounting, and the counts are
    surfaced so the universe can never shrink silently.
    """
    exhibitions_seen = 0
    refreshed: list[str] = []
    skipped: list[str] = []
    unsupported_only: list[str] = []
    shrunk: list[str] = []
    recovered_by_refetch = 0
    refetch_failed = 0

    # Fetch the global contract map up front. The /api/exhibitions list does
    # not include contracts; they live on a separate route and join by
    # exhibitionID. One call, then in-memory lookup per exhibition.
    contracts_by_exhibition = _index_exhibition_contracts(
        client.list_exhibition_contracts()
    )

    for ex_payload in client.list_exhibitions(page_size=cfg.feralfile.exhibitions_page_size):
        exhibitions_seen += 1
        ex_id = str(ex_payload.get("id") or "")
        if not ex_id:
            continue

        updated_at = ex_payload.get("updatedAt")
        slug = ex_payload.get("slug")
        title = ex_payload.get("title")
        contracts = contracts_by_exhibition.get(ex_id, [])

        prev = cache.exhibitions.get(ex_id)
        needs_refresh = (
            prev is None
            or (cfg.cache.refresh_on_updatedAt_change and prev.updated_at != updated_at)
        )

        if needs_refresh:
            tokens: list[TokenRef] = []
            resolved_ids: set[str] = set()
            walked_ids: list[str] = []
            # Pair each contract with its resolution kind ("modern" -> use
            # artwork.id; "v2" -> use swap.token). Drop "unsupported"
            # (V1 / unknown -- server's metadata endpoint 500s on those).
            supported = [
                (c, _contract_kind(c.name, c.chain))
                for c in contracts
                if _contract_kind(c.name, c.chain) != "unsupported"
            ]
            if supported:
                # Store every edition in the cache, tagged with series_id.
                # Multi-chain exhibitions (eth + tezos) get one ref per
                # chain so both metadata endpoints are exercised.
                for art in client.list_artworks(
                    exhibition_id=ex_id, page_size=cfg.feralfile.artworks_page_size
                ):
                    art_id = str(art.get("id") or "")
                    if art_id and art_id not in resolved_ids:
                        walked_ids.append(art_id)
                    for c, kind in supported:
                        tok = _extract_artwork_token(art, c, ex_id, kind=kind)
                        if tok is not None:
                            tokens.append(tok)
                            if art_id:
                                resolved_ids.add(art_id)
            elif contracts:
                # Exhibition only has unsupported contracts (V1 or unknown).
                # The server's metadata endpoint returns 500 for those, so we
                # cannot meaningfully check them; record for diagnostics.
                unsupported_only.append(ex_id)
            # Second pass: an artwork with no token on ANY supported contract
            # may still hold one behind ``successfulSwap`` (invisible in list
            # payloads). Re-fetch each such artwork on EVERY refresh of its
            # exhibition -- a cached negative must not mask an artwork that
            # became resolvable since the last walk (swapped, or parked in a
            # bridge contract; the updatedAt change that triggers the refresh
            # is the only signal we get). Known cost: the re-fetch recurs on
            # every refresh of the exhibition -- for the Bitmark-era
            # exhibitions (~5k not-yet-swapped works, 2026-09 count) that is
            # ~5k serial GETs on a first run (empty cache) and a few hundred when one of
            # those exhibitions' updatedAt changes; delta runs touch nothing
            # else. Deliberate trade-off: a cap or TTL would reopen the
            # masked-recovery hole this block exists to close.
            # dict.fromkeys dedupes ids that appear twice under shifting
            # offset pagination.
            unresolved = list(dict.fromkeys(a for a in walked_ids if a not in resolved_ids))
            still_unresolved: list[str] = []
            if supported:
                for art_id in unresolved:
                    try:
                        payload = client.get_artwork(art_id)
                    except requests.RequestException as e:
                        # Counted, remembered, retried next refresh -- an
                        # errored re-fetch must not let a token vanish from
                        # every diagnostic at once.
                        refetch_failed += 1
                        still_unresolved.append(art_id)
                        log.warning(
                            "refresh: get_artwork(%s) failed (%s); counted unresolved, retried next refresh",
                            art_id, e,
                        )
                        continue
                    recovered_here = False
                    if payload:
                        for c, kind in supported:
                            tok = _extract_artwork_token(payload, c, ex_id, kind=kind)
                            if tok is not None:
                                tokens.append(tok)
                                recovered_here = True
                    if recovered_here:
                        recovered_by_refetch += 1
                    else:
                        still_unresolved.append(art_id)

            prev_count = len(prev.tokens) if prev is not None else None
            if prev_count is not None and len(tokens) < prev_count:
                shrunk.append(ex_id)
                log.warning(
                    "refresh: exhibition %s (%s) shrank from %d to %d tokens -- "
                    "verify before trusting a census built on this cache",
                    ex_id, title, prev_count, len(tokens),
                )

            cache.exhibitions[ex_id] = ExhibitionEntry(
                id=ex_id,
                slug=slug,
                title=title,
                updated_at=updated_at,
                contracts=contracts,
                tokens=tokens,
                unresolved_artwork_ids=still_unresolved,
            )
            refreshed.append(ex_id)
        else:
            # Preserve cached tokens; update only the lightweight metadata.
            cache.exhibitions[ex_id] = ExhibitionEntry(
                id=ex_id,
                slug=slug,
                title=title,
                updated_at=updated_at,
                contracts=contracts,
                tokens=prev.tokens,
                unresolved_artwork_ids=prev.unresolved_artwork_ids,
            )
            skipped.append(ex_id)

    cache.synced_at = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cache.save()

    return {
        "exhibitions_seen": exhibitions_seen,
        "exhibitions_refreshed": refreshed,
        "exhibitions_skipped": skipped,
        "exhibitions_unsupported_only": unsupported_only,
        "tokens_total": sum(len(ex.tokens) for ex in cache.exhibitions.values()),
        "tokens_recovered_by_refetch": recovered_by_refetch,
        # Whole-cache scope, matching tokens_total (not just this run's walk).
        "artworks_unresolved": sum(
            len(ex.unresolved_artwork_ids) for ex in cache.exhibitions.values()
        ),
        "artworks_refetch_failed": refetch_failed,
        "exhibitions_shrunk": shrunk,
    }
