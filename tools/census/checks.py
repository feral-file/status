"""Probe primitives for the census: metadata reads (chain / API / TZKT),
IPFS gateway and routing lookups, CDN health, and the redirect walk they
share. Every HTTP call uses a ``(connect, read)`` timeout.
"""

from __future__ import annotations

import ipaddress
import logging
import json
import re
import socket
import threading
from dataclasses import dataclass, field
from typing import Callable, Iterable, Literal
from urllib.parse import quote, urljoin, urlparse

import requests


log = logging.getLogger(__name__)


# -- domain types --


HostClass = Literal["feralfile", "tzkt", "media"]
UrlKind = Literal["image", "animation_url", "artifactUri", "displayUri", "thumbnailUri"]


@dataclass
class Finding:
    kind: Literal["metadata_error"]
    chain: str
    contract: str
    token_id: str
    detail: str
    evidence_url: str | None = None


@dataclass
class AssetURL:
    url: str
    kind: UrlKind


# -- URL helpers --


IPFS_SCHEME_PREFIXES = ("ipfs://", "ipfs:/", "ipfs:")
# Data URIs are inlined bytes (RFC 2397) -- no host, nothing to fetch.
# Treated as decentralized-by-construction; never probed.
DATA_URI_PREFIX = "data:"


def ipfs_gateway_url(uri: str, gateway_host: str) -> str | None:
    """Convert ``ipfs://<cid>[/path]`` to ``https://<gateway>/ipfs/<cid>[/path]``.

    Accepts the loose prefix forms (``ipfs://``, ``ipfs:/``, ``ipfs:``) and tolerates an explicit leading ``ipfs/`` path
    segment. Returns ``None`` for URIs with no content path (nothing to
    fetch).
    """
    rest: str | None = None
    for p in IPFS_SCHEME_PREFIXES:  # ordered longest-first
        if uri.startswith(p):
            rest = uri[len(p):]
            break
    if rest is None:
        return None
    rest = rest.lstrip("/")
    if rest.lower().startswith("ipfs/"):
        rest = rest[len("ipfs/"):]
    if not rest:
        return None
    return f"https://{gateway_host}/ipfs/{rest}"


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


# -- census resource classification (descriptive, not policy) --


# Path shape of a gateway-hosted IPFS object: /ipfs/<cid>[/sub/path].
_GATEWAY_IPFS_PATH_RE = re.compile(r"^/ipfs/(?P<ref>.+)$")


@dataclass(frozen=True)
class ResourceClass:
    """Census classification of one asset URL.

    ``hosting``: ``ipfs`` | ``ipfs_gateway`` | ``cdn`` | ``data_uri`` | ``other``.
    ``ipfs_ref`` is the full ``<cid>[/sub/path]`` reference (probe + cache
    key); ``cid`` is its first segment (the bare CID, for CSV filtering).
    """

    hosting: str
    host_or_gateway: str = ""
    cid: str = ""
    ipfs_ref: str = ""


def _ipfs_ref_of(rest: str) -> str:
    """Normalize the payload of an ipfs reference: strip slashes, an explicit
    leading ``ipfs/`` segment, query and fragment."""
    rest = rest.lstrip("/")
    if rest.lower().startswith("ipfs/"):
        rest = rest[len("ipfs/"):]
    rest = rest.split("?", 1)[0].split("#", 1)[0]
    return rest.rstrip("/")


def classify_resource(url: str, *, cdn_hosts: Iterable[str]) -> ResourceClass:
    """Descriptive hosting classification for the census CSV.

    Records what the URL *is*. Any http(s) URL whose path is
    ``/ipfs/<cid>[...]`` counts as ``ipfs_gateway`` regardless of host,
    checked BEFORE ``cdn_hosts`` so a CDN serving an IPFS path is classified by its CID.
    """
    for p in IPFS_SCHEME_PREFIXES:  # ordered longest-first
        if url.startswith(p):
            ref = _ipfs_ref_of(url[len(p):])
            return ResourceClass(
                hosting="ipfs",
                cid=ref.split("/", 1)[0],
                ipfs_ref=ref,
            )
    if url.startswith(DATA_URI_PREFIX):
        return ResourceClass(hosting="data_uri")

    try:
        parsed = urlparse(url)
    except ValueError:
        return ResourceClass(hosting="other")
    host = (parsed.hostname or "").lower()
    if parsed.scheme in ("http", "https") and host:
        m = _GATEWAY_IPFS_PATH_RE.match(parsed.path or "")
        if m:
            ref = _ipfs_ref_of(m.group("ref"))
            if ref:
                return ResourceClass(
                    hosting="ipfs_gateway",
                    host_or_gateway=host,
                    cid=ref.split("/", 1)[0],
                    ipfs_ref=ref,
                )
    if host and host in {h.lower() for h in cdn_hosts}:
        return ResourceClass(hosting="cdn", host_or_gateway=host)
    return ResourceClass(hosting="other", host_or_gateway=host)


_ALLOWED_SCHEMES = frozenset({"http", "https"})

# Hostnames that are always unsafe regardless of DNS resolution.
_UNSAFE_HOSTNAMES = frozenset({"localhost", "0", "[::]", "::1"})


def _is_safe_target(url: str) -> bool | None:
    """Tri-state safety verdict for a fetch/redirect target.

    - ``True``: safe to fetch.
    - ``False``: unsafe -- non-http(s) scheme, loopback/link-local/private/
      reserved/multicast address, or a literal unsafe hostname.
    - ``None``: DNS resolution FAILED. Still fail-closed (the caller must
      not fetch), but distinguishable from a genuinely unsafe target: a
      resolver hiccup is transient, and the census retry path
      (agentic-workflows#48) must be able to tell the two apart -- a ``gaierror``
      wrapped as ``unsafe_redirect_target`` used to record the CID as
      permanently unreachable with no retry.

    When not True the caller records the probe as failed with detail
    ``"unsafe_redirect_target: scheme=X host=Y"`` (False) or
    ``"dns_resolution_failed: host=Y"`` (None).
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        return False

    host = (parsed.hostname or "").lower()
    if not host:
        return False

    # Strip brackets from IPv6 literals.
    host_clean = host.strip("[]")

    if host_clean in _UNSAFE_HOSTNAMES or host_clean.endswith(".localhost"):
        return False

    # Literal IP address: check the address class directly.
    try:
        addr = ipaddress.ip_address(host_clean)
        if (
            addr.is_loopback
            or addr.is_link_local
            or addr.is_private
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            return False
        return True
    except ValueError:
        pass

    # Hostname: DNS-resolve and check every returned address.
    try:
        results = socket.getaddrinfo(host_clean, None, proto=socket.IPPROTO_TCP)
    except OSError:
        # DNS failure -> fail closed, but report it as such (None), not as
        # an unsafe target: transient resolver errors must stay retryable.
        return None

    for _family, _type, _proto, _canon, sockaddr in results:
        ip_str = sockaddr[0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            addr.is_loopback
            or addr.is_link_local
            or addr.is_private
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            return False

    return True


# -- redirect-aware classification --


@dataclass
class RedirectResolution:
    final_url: str
    chain_steps: list[tuple[str, int]]  # (host, status)
    budget_exhausted: bool = False
    terminal_status: int | None = None
    # Headers of the terminal (non-redirect) response, so a probe can judge
    # Content-Type / Content-Length without a second request to the same
    # URL: gateways count requests, and a second HEAD can land on a
    # different load-balanced node than the first (prod-02, 2026-09-08).
    terminal_headers: dict[str, str] | None = None
    # Set when the walk ended on a transport error (the URL it failed on is
    # ``final_url``): the probe reports it without re-issuing the request.
    transport_error: str = ""
    unsafe: bool = False
    unsafe_detail: str = ""


def resolve_redirect_chain(
    url: str,
    *,
    session: requests.Session,
    follow_redirects: int,
    timeout: tuple[float, float],
    headers_for: Callable[[str], dict[str, str] | None] | None = None,
) -> RedirectResolution:
    """Walk Location headers manually, one validated hop at a time.

    SSRF defence: every URL (initial and each Location target) is validated
    by ``_is_safe_target`` before being fetched. An unsafe target stops the
    chain and the caller records the probe as failed.

    ``headers_for(url)`` supplies per-hop extra headers (a dedicated
    gateway's Authorization, ``gateways.Gateway.headers_for``): it is asked
    for EVERY hop with that hop's URL, so a credential scoped to one host
    is never sent to a redirect target on another host.
    """
    steps: list[tuple[str, int]] = []
    current = url
    hops = 0
    terminal_status: int | None = None
    terminal_headers: dict[str, str] | None = None
    while True:
        # SSRF guard: validate before issuing the request.
        safe = _is_safe_target(current)
        if safe is not True:
            host = _host_of(current)
            parsed = urlparse(current)
            detail = (
                f"dns_resolution_failed: host={host}"
                if safe is None
                else f"unsafe_redirect_target: scheme={parsed.scheme} host={host}"
            )
            return RedirectResolution(
                final_url=current,
                chain_steps=steps,
                terminal_status=None,
                unsafe=True,
                unsafe_detail=detail,
            )
        try:
            resp = session.head(
                current, allow_redirects=False, timeout=timeout,
                headers=headers_for(current) if headers_for is not None else None,
            )
        except requests.RequestException as e:
            # Network error mid-chain; treat the last-known URL as terminal.
            host = _host_of(current)
            return RedirectResolution(
                final_url=current,
                chain_steps=steps,
                terminal_status=None,
                transport_error=str(e),
            )
        steps.append((_host_of(current), resp.status_code))
        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("Location")
            if not loc:
                terminal_status = resp.status_code
                terminal_headers = dict(resp.headers)
                break
            if hops >= follow_redirects:
                return RedirectResolution(
                    final_url=current,
                    chain_steps=steps,
                    budget_exhausted=True,
                    terminal_status=resp.status_code,
                )
            # Relative locations resolve against current URL.
            current = urljoin(current, loc)
            hops += 1
            continue
        terminal_status = resp.status_code
        terminal_headers = dict(resp.headers)
        break

    return RedirectResolution(
        final_url=current,
        chain_steps=steps,
        terminal_status=terminal_status,
        terminal_headers=terminal_headers,
    )


# -- host budgets --


class HostBudgets:
    """Mapping of ``host_class`` -> ``BoundedSemaphore``.

    The orchestrator constructs one of these and threads it into the check
    callbacks. Per-host caps are real here (not best-effort): every external
    call acquires the matching semaphore for its duration.
    """

    def __init__(self, *, feralfile_workers: int, tzkt_workers: int, media_workers: int):
        self._sems: dict[HostClass, threading.BoundedSemaphore] = {
            "feralfile": threading.BoundedSemaphore(feralfile_workers),
            "tzkt": threading.BoundedSemaphore(tzkt_workers),
            "media": threading.BoundedSemaphore(media_workers),
        }

    def acquire(self, host_class: HostClass):
        return self._sems[host_class]


def _with_host_budget(host_class: HostClass, budgets: HostBudgets, fn: Callable):
    sem = budgets.acquire(host_class)
    with sem:
        return fn()


# -- check: ETH metadata --


def check_eth_metadata(
    token,
    *,
    session: requests.Session,
    cfg,
    budgets: HostBudgets,
) -> tuple[Finding | None, list[AssetURL], int | None]:
    """GET https://feralfile.com/api/contracts/{addr}/tokens/{id}.

    Returns ``(metadata_error_finding_or_None, [asset_urls], http_status)``.
    ``http_status`` is ``None`` on transport error. The asset URLs are used
    by the caller for the next two checks.
    """
    base = cfg.feralfile.base_url.rstrip("/")
    url = f"{base}/api/contracts/{token.contract}/tokens/{token.token_id}"
    timeout = (cfg.http.connect_timeout_sec, cfg.http.read_timeout_sec)

    def _do():
        return session.get(url, timeout=timeout)

    try:
        resp = _with_host_budget("feralfile", budgets, _do)
    except requests.RequestException as e:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"ETH metadata fetch failed: {e!s}",
                evidence_url=url,
            ),
            [],
            None,
        )

    if resp.status_code >= 400:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"ETH metadata returned HTTP {resp.status_code}",
                evidence_url=url,
            ),
            [],
            resp.status_code,
        )
    try:
        payload = resp.json() or {}
    except ValueError as e:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"ETH metadata not JSON: {e!s}",
                evidence_url=url,
            ),
            [],
            resp.status_code,
        )

    asset_urls: list[AssetURL] = []
    for kind in ("image", "animation_url"):
        v = payload.get(kind)
        if isinstance(v, str) and v:
            asset_urls.append(AssetURL(url=v, kind=kind))  # type: ignore[arg-type]
    return None, asset_urls, resp.status_code


# -- check: ETH metadata from the chain (census default since 2026-09) --

_TOKEN_URI_SELECTOR = "0xc87b56dd"  # keccak256("tokenURI(uint256)")[:4]


def _abi_decode_string(hex_result: str) -> str:
    """Decode the ABI-encoded ``string`` return of an eth_call."""
    h = hex_result[2:] if hex_result.startswith("0x") else hex_result
    if len(h) < 128:
        raise ValueError("eth_call result too short for an ABI string")
    offset = int(h[:64], 16) * 2
    length = int(h[offset:offset + 64], 16) * 2
    data = h[offset + 64:offset + 64 + length]
    if len(data) != length:
        raise ValueError("eth_call result truncated")
    return bytes.fromhex(data).decode("utf-8", errors="replace")


def eth_token_uri(
    rpc_url: str,
    contract: str,
    token_id: str,
    *,
    session: requests.Session,
    timeout: tuple[float, float],
) -> str:
    """``tokenURI(uint256)`` via a single JSON-RPC ``eth_call``. Raises
    ``requests.RequestException`` on transport errors and ``ValueError`` on an
    RPC error / undecodable result."""
    tid = int(token_id, 16) if token_id.startswith("0x") else int(token_id)
    data = _TOKEN_URI_SELECTOR + format(tid, "064x")
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [{"to": contract, "data": data}, "latest"],
    }
    resp = session.post(rpc_url, json=body, timeout=timeout)
    if resp.status_code >= 400:
        raise ValueError(f"RPC HTTP {resp.status_code}")
    payload = resp.json()
    if payload.get("error"):
        raise ValueError(f"RPC error: {payload['error'].get('message', payload['error'])}")
    result = payload.get("result")
    if not isinstance(result, str) or not result.startswith("0x"):
        raise ValueError("RPC result is not hex")
    return _abi_decode_string(result)


def resolve_token_uri(token_uri: str, doc_gateway: str) -> str | None:
    """Turn a tokenURI into something fetchable: ``ipfs://`` goes through
    ``doc_gateway``; http(s) is used as-is; ``data:`` is returned verbatim
    (decoded by the caller); anything else is unfetchable (``None``)."""
    u = (token_uri or "").strip()
    if not u:
        return None
    low = u.lower()
    if low.startswith("ipfs:"):
        return ipfs_gateway_url(u, doc_gateway)
    if low.startswith(("http://", "https://", "data:")):
        return u
    return None


def _decode_data_uri_json(uri: str) -> dict:
    import base64
    from urllib.parse import unquote

    head, _, payload = uri.partition(",")
    raw = base64.b64decode(payload) if ";base64" in head.lower() else unquote(payload).encode()
    return json.loads(raw)


def check_eth_metadata_chain(
    token,
    *,
    session: requests.Session,
    cfg,
    budgets: HostBudgets,
    rpc_url: str,
    before_doc_fetch: Callable[[str], None] | None = None,
) -> tuple[Finding | None, list[AssetURL], int | None, str]:
    """Chain-sourced twin of ``check_eth_metadata``: read ``tokenURI`` on
    chain, fetch the document it names, extract ``image`` / ``animation_url``
    exactly as the on-chain doc has them (no gateway rewrite, no display
    overlay). Returns ``(finding_or_None, assets, doc_http_status, token_uri)``;
    ``before_doc_fetch(url)`` lets the caller pace the document host.
    """
    timeout = (cfg.http.connect_timeout_sec, cfg.http.read_timeout_sec)
    try:
        token_uri = eth_token_uri(
            rpc_url, token.contract, token.token_id, session=session, timeout=timeout
        )
    except (requests.RequestException, ValueError) as e:
        # A requests exception quotes the URL, and the RPC URL carries the
        # provider key; ``detail`` goes into the CSV this repo publishes.
        # (requests' JSONDecodeError is both classes: also name-only.)
        reason = type(e).__name__ if isinstance(e, requests.RequestException) else str(e)
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"tokenURI read failed: {reason}",
            ),
            [],
            None,
            "",
        )
    doc_url = resolve_token_uri(token_uri, cfg.census.eth_doc_gateway)
    if doc_url is None:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"tokenURI not fetchable: {token_uri[:120]!r}",
                evidence_url=token_uri,
            ),
            [],
            None,
            token_uri,
        )
    if doc_url.lower().startswith("data:"):
        try:
            payload = _decode_data_uri_json(doc_url) or {}
            status: int | None = 200
        except Exception as e:  # noqa: BLE001 - any decode problem is row data
            return (
                Finding(
                    kind="metadata_error",
                    chain=token.chain,
                    contract=token.contract,
                    token_id=token.token_id,
                    detail=f"tokenURI data: URI not JSON: {e!s}",
                    evidence_url=token_uri[:200],
                ),
                [],
                None,
                token_uri,
            )
    else:
        if before_doc_fetch is not None:
            before_doc_fetch(doc_url)

        def _do():
            return session.get(doc_url, timeout=timeout)

        try:
            resp = _with_host_budget("media", budgets, _do)
        except requests.RequestException as e:
            return (
                Finding(
                    kind="metadata_error",
                    chain=token.chain,
                    contract=token.contract,
                    token_id=token.token_id,
                    detail=f"tokenURI doc fetch failed: {e!s}",
                    evidence_url=doc_url,
                ),
                [],
                None,
                token_uri,
            )
        status = resp.status_code
        if status >= 400:
            return (
                Finding(
                    kind="metadata_error",
                    chain=token.chain,
                    contract=token.contract,
                    token_id=token.token_id,
                    detail=f"tokenURI doc returned HTTP {status}",
                    evidence_url=doc_url,
                ),
                [],
                status,
                token_uri,
            )
        try:
            payload = resp.json() or {}
        except ValueError as e:
            return (
                Finding(
                    kind="metadata_error",
                    chain=token.chain,
                    contract=token.contract,
                    token_id=token.token_id,
                    detail=f"tokenURI doc not JSON: {e!s}",
                    evidence_url=doc_url,
                ),
                [],
                status,
                token_uri,
            )
    asset_urls: list[AssetURL] = []
    for kind in ("image", "animation_url"):
        v = payload.get(kind) if isinstance(payload, dict) else None
        if isinstance(v, str) and v:
            asset_urls.append(AssetURL(url=v, kind=kind))  # type: ignore[arg-type]
    return None, asset_urls, status, token_uri


# -- check: Tezos metadata --


def check_tezos_metadata(
    token,
    *,
    session: requests.Session,
    cfg,
    budgets: HostBudgets,
) -> tuple[Finding | None, list[AssetURL], int | None]:
    """Query TZKT for token metadata.

    GET ``{tzkt_base_url}/v1/tokens?contract=&tokenId=``.
    Returns ``(finding_or_None, [asset_urls], http_status)``; ``http_status``
    is ``None`` on transport error.
    """
    base = cfg.tezos.tzkt_base_url.rstrip("/")
    url = f"{base}/v1/tokens"
    params = {"contract": token.contract, "tokenId": token.token_id}
    timeout = (cfg.tezos.connect_timeout_sec, cfg.tezos.read_timeout_sec)

    def _do():
        return session.get(url, params=params, timeout=timeout)

    try:
        resp = _with_host_budget("tzkt", budgets, _do)
    except requests.RequestException as e:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"TZKT fetch failed: {e!s}",
                evidence_url=url,
            ),
            [],
            None,
        )
    if resp.status_code >= 400:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"TZKT returned HTTP {resp.status_code}",
                evidence_url=url,
            ),
            [],
            resp.status_code,
        )
    try:
        payload = resp.json() or []
    except ValueError as e:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail=f"TZKT response not JSON: {e!s}",
                evidence_url=url,
            ),
            [],
            resp.status_code,
        )
    if not isinstance(payload, list) or not payload:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail="TZKT returned no token records",
                evidence_url=url,
            ),
            [],
            resp.status_code,
        )
    metadata = (payload[0] or {}).get("metadata") or {}
    if not metadata:
        return (
            Finding(
                kind="metadata_error",
                chain=token.chain,
                contract=token.contract,
                token_id=token.token_id,
                detail="TZKT record has no metadata block",
                evidence_url=url,
            ),
            [],
            resp.status_code,
        )
    asset_urls: list[AssetURL] = []
    for kind in ("artifactUri", "displayUri", "thumbnailUri"):
        v = metadata.get(kind)
        if isinstance(v, str) and v:
            asset_urls.append(AssetURL(url=v, kind=kind))  # type: ignore[arg-type]
    return None, asset_urls, resp.status_code


# -- check: centralized host classification (with redirect awareness) --


# -- check: media load --


def _probe_media_url(
    url: str,
    *,
    session: requests.Session,
    cfg,
    budgets: HostBudgets,
    timeout: tuple[float, float],
    accepted_prefixes: tuple[str, ...],
    follow_redirects: int | None = None,
    headers_for: Callable[[str], dict[str, str] | None] | None = None,
    capture: dict | None = None,
) -> tuple[bool, str | None, str, int | None, str]:
    """Probe ONE concrete http(s) URL for reachability.

    ``capture`` (a dict, optional) receives accounting facts about the
    probe: ``requests`` (HTTP requests issued, redirect hops included),
    ``header_bytes`` (size of the terminal response's status line +
    headers -- what a provider can meter for a HEAD), ``body_bytes`` (the
    range-GET's byte, if one was needed) and ``retry_after`` (seconds, from
    the terminal response's Retry-After header, else None).

    Returns ``(ok, failure_detail, evidence_url, http_status, content_type)``.
    ``ok=True`` means the URL passed every acceptance gate (200/206, accepted
    content-type, non-zero content-length when present); ``failure_detail``
    is then None. ``http_status`` is ``None`` when no response was obtained
    (transport error / SSRF-blocked before fetch).

    One request per probe: the redirect walk's terminal response is judged
    directly (plus a range-GET only when the host rejects HEAD with
    405/501); a transport error during the walk is the answer too. Public
    gateways meter requests, so this halves the quota a probe costs, and it
    removes the case where a second HEAD lands on a different load-balanced
    node than the first. The flip side: the old second HEAD was a free
    second look that could mask a flaky first answer (a 404 from one node,
    200 from the next); now the first answer is the verdict, and the
    census's retry / route-around rules decide what happens to it.

    ``follow_redirects=None`` uses ``cfg.http.follow_redirects`` (the
    alerting path's budget); the census passes its own larger budget for
    gateway probes (dweb.link 301s to a ``<cid>.ipfs.dweb.link`` subdomain).

    SSRF guard: the initial URL and every redirect hop are validated by
    ``resolve_redirect_chain``; an unsafe target fails the probe with the
    ``unsafe_redirect_target: ...`` detail, a failed DNS resolution with
    ``dns_resolution_failed: host=...`` (fail-closed, but distinguishable
    so the census retry can treat it as transient).
    """
    redirect_budget = (
        follow_redirects if follow_redirects is not None else cfg.http.follow_redirects
    )

    # Resolve the redirect chain manually so we can SSRF-check every hop.
    # check_centralized_hosts already ran this chain for allowlisted hosts;
    # we re-run here to obtain the terminal URL for the actual HEAD/GET
    # (cheap: the chain is typically 0-1 hops and results are not cached
    # between checks by design).
    def _resolve():
        return resolve_redirect_chain(
            url,
            session=session,
            follow_redirects=redirect_budget,
            timeout=timeout,
            headers_for=headers_for,
        )

    try:
        resolution = _with_host_budget("media", budgets, _resolve)
    except requests.RequestException as e:
        return False, f"HEAD failed: {e!s}", url, None, ""
    if capture is not None:
        # Every hop the walk got an answer for, plus the hop that failed in
        # transport (it was sent); an SSRF/DNS refusal before any request = 0.
        capture["requests"] = len(resolution.chain_steps) + (1 if resolution.transport_error else 0)
        capture["header_bytes"] = _header_bytes(resolution.terminal_status, resolution.terminal_headers)
        capture["body_bytes"] = 0
        capture["retry_after"] = _retry_after(resolution.terminal_headers)

    if resolution.unsafe:
        return False, resolution.unsafe_detail, resolution.final_url, None, ""

    if resolution.budget_exhausted:
        return (
            False,
            f"redirect chain exceeded budget of {redirect_budget} hops",
            resolution.final_url,
            resolution.terminal_status,
            "",
        )

    # The redirect walk already received the terminal response: judge it
    # instead of asking the same URL again (one request per probe; a second
    # HEAD may land on a different load-balanced node). Only when the walk
    # ended without a response in hand is a HEAD issued here.
    terminal_url = resolution.final_url
    if resolution.transport_error:
        return False, f"HEAD failed: {resolution.transport_error}", terminal_url, None, ""
    if resolution.terminal_status is not None and resolution.terminal_headers is not None:
        status = resolution.terminal_status
        headers = {k.lower(): v for k, v in resolution.terminal_headers.items()}
    else:
        def _head(u=terminal_url):
            return session.head(u, allow_redirects=False, timeout=timeout,
                                headers=headers_for(u) if headers_for is not None else None)

        try:
            resp = _with_host_budget("media", budgets, _head)
        except requests.RequestException as e:
            return False, f"HEAD failed: {e!s}", terminal_url, None, ""
        status = resp.status_code
        headers = {k.lower(): v for k, v in resp.headers.items()}
        if capture is not None:
            capture["requests"] += 1
            capture["header_bytes"] = _header_bytes(status, headers)
            capture["retry_after"] = _retry_after(headers)
    ctype = (headers.get("content-type") or "").lower()
    clen_raw = headers.get("content-length")
    clen = int(clen_raw) if (clen_raw or "").isdigit() else None

    # Some hosts reject HEAD with 405; fall back to a 1-byte GET.
    if status in (405, 501):
        def _range_get(u=terminal_url):
            extra = headers_for(u) if headers_for is not None else None
            return session.get(
                u,
                headers={"Range": "bytes=0-0", **(extra or {})},
                allow_redirects=False,
                timeout=timeout,
            )
        try:
            resp = _with_host_budget("media", budgets, _range_get)
        except requests.RequestException as e:
            return False, f"range-GET failed: {e!s}", terminal_url, status, ctype
        if capture is not None:
            capture["requests"] += 1
            capture["header_bytes"] = _header_bytes(resp.status_code, resp.headers)
            capture["body_bytes"] = len(resp.content or b"")
            capture["retry_after"] = _retry_after(resp.headers)
        status = resp.status_code
        ctype = (resp.headers.get("Content-Type") or "").lower()
        clen_raw = resp.headers.get("Content-Length")
        clen = int(clen_raw) if (clen_raw or "").isdigit() else None

    if status not in (200, 206):
        return False, f"HTTP {status} from media host", terminal_url, status, ctype
    if clen == 0:
        return False, "media content-length is zero", terminal_url, status, ctype
    if ctype and not any(ctype.startswith(p) for p in accepted_prefixes):
        return False, f"unexpected content-type: {ctype}", terminal_url, status, ctype
    return True, None, terminal_url, status, ctype


def _header_bytes(status: int | None, headers) -> int:
    """Approximate wire size of a response's status line + headers."""
    if status is None or headers is None:
        return 0
    n = len(f"HTTP/1.1 {status} OK\r\n")
    for k, v in dict(headers).items():
        n += len(str(k)) + len(str(v)) + 4  # ": " + CRLF
    return n + 2


def _retry_after(headers) -> float | None:
    """Retry-After in seconds (delta-seconds form only; an HTTP-date is
    ignored)."""
    if not headers:
        return None
    raw = next((v for k, v in dict(headers).items() if str(k).lower() == "retry-after"), None)
    if raw is None:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


# -- census schema 2: artwork-independence primitives --


# Transport protocols a fetcher can actually pull bytes over. Used only when
# census.routing_require_transport is set.
_FETCHABLE_TRANSPORTS = ("transport-bitswap", "transport-ipfs-gateway-http")

# Routing endpoint answers that mean "ask again later", not "no providers".
_ROUTING_UNMEASURED_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
# A provider list is a few KB; anything past this is a broken or hostile
# endpoint, not an answer (the response is streamed and cut off here).
_ROUTING_MAX_BODY_BYTES = 4 * 1024 * 1024
# CID charset guard (belt and braces: the census only ever passes the first
# path segment of a classified ipfs reference, and the URL is quoted too).
# Accepts the multibase forms gateways accept: base58btc (Qm...), base32 in
# either case (bafy..., BAFY...), base16 (f...), base64/base64url (m/M/u/U).
# Any length: identity CIDs are short.
_CID_RES = (
    re.compile(r"^[1-9A-HJ-NP-Za-km-z]+$"),
    re.compile(r"^[a-z2-7]+$", re.IGNORECASE),
    re.compile(r"^f[0-9a-f]+$", re.IGNORECASE),
    re.compile(r"^[mMuU][A-Za-z0-9+/=_-]+$"),
)


def _looks_like_cid(cid: str) -> bool:
    return bool(cid) and any(r.match(cid) for r in _CID_RES)


def _read_capped(resp: requests.Response, cap: int) -> bytes | None:
    """Body of a streamed response, or None once it exceeds ``cap``."""
    buf = bytearray()
    for chunk in resp.iter_content(chunk_size=64 * 1024):
        buf.extend(chunk)
        if len(buf) > cap:
            return None
    return bytes(buf)


@dataclass
class ProviderResult:
    """Who provides a CID, per delegated routing (IPIP-337 ``/routing/v1``).

    ``status``: ``ok`` (an endpoint answered definitively -- possibly with
    zero providers) or ``unmeasured`` (every endpoint was rate-limited,
    errored, or unreachable: NEVER reported as ``0 providers``).
    ``source`` is the host of the endpoint whose answer was used.
    ``rate_limited_hosts`` lets the caller cool those hosts down.
    """

    status: str = "unmeasured"
    total: int = 0
    ff: int = 0
    non_ff: int = 0
    ids: list[str] = field(default_factory=list)
    source: str = ""
    detail: str = ""
    rate_limited_hosts: list[str] = field(default_factory=list)


def _parse_provider_records(payload, *, require_transport: bool) -> list[str]:
    """Peer IDs out of a Routing V1 ``{"Providers": [...]}`` document.

    Accepts the ``peer`` schema (IPIP-337, someguy + cid.contact today) and the
    legacy ``bitswap`` schema; both carry ``ID``. Records without an ID are
    ignored; duplicate IDs (one peer advertising several transports) collapse.
    """
    providers = payload.get("Providers") if isinstance(payload, dict) else None
    if not isinstance(providers, list):
        return []
    ids: list[str] = []
    for rec in providers:
        if not isinstance(rec, dict):
            continue
        pid = rec.get("ID")
        if not isinstance(pid, str) or not pid:
            continue
        if require_transport:
            protos = rec.get("Protocols")
            if not isinstance(protos, list) or not any(
                isinstance(x, str) and x.lower() in _FETCHABLE_TRANSPORTS for x in protos
            ):
                continue
        if pid not in ids:
            ids.append(pid)
    return ids


def lookup_providers(
    cid: str,
    *,
    endpoints: Iterable[str],
    own_peer_ids: Iterable[str],
    session: requests.Session,
    timeout: tuple[float, float],
    before_request: Callable[[str], None] | None = None,
    require_transport: bool = False,
    max_ids: int = 5,
) -> ProviderResult:
    """``GET {endpoint}/routing/v1/providers/{cid}`` on each endpoint in order.

    Stops at the first endpoint that returns >= 1 NON-Feral-File provider
    (more data could only confirm that answer). An endpoint that answers
    200 with no providers, or 404 (IPNI-only endpoints answer that for
    content only announced to the DHT), or "only Feral File" is asked
    past, so a later endpoint can still add a third-party record.

    Authority is ordered: the FIRST definitive answer is the verdict when
    no endpoint before it was inconclusive; endpoints after it that fail
    (429, 5xx, transport, DNS/SSRF refusal, oversized body) are recorded
    in ``detail`` but cannot turn a clean primary answer into
    ``unmeasured`` -- otherwise a bad hour on the IPNI-only fallback would
    empty the ``ff_only`` bucket the census exists to count. Conversely an
    inconclusive endpoint BEFORE the first definitive answer makes the
    lookup ``unmeasured`` unless a non-FF provider turns up: a 429 from
    the DHT-capable primary plus "nobody" / "only Feral File" from the
    IPNI-only fallback is an under-count, not a verdict (plan section 3).

    Follows at most one redirect (ipfs.io 301s its routing path to
    delegated-ipfs.dev), SSRF-checking the target like every other fetch.
    ``before_request(host)`` runs before each request (the census's
    per-host pacing hook).
    """
    own = {p.strip() for p in own_peer_ids if p and p.strip()}
    result = ProviderResult()
    errors: list[str] = []
    inconclusive = 0
    if not _looks_like_cid(cid or ""):
        result.detail = "not-a-cid"
        return result
    # First definitive answer (FF-only providers, or none at all) and
    # whether every endpoint asked before it answered definitively too.
    best: ProviderResult | None = None
    best_clean = False
    last_source = ""
    for endpoint in endpoints:
        url = f"{endpoint.rstrip('/')}/routing/v1/providers/{quote(cid, safe='')}"
        host = _host_of(url)
        payload = None
        not_found = False
        hops = 0
        while True:  # the request plus at most one redirect
            if hops > 1:
                errors.append(f"{host}:too_many_redirects")
                break
            hops += 1
            if not url.lower().startswith("https://"):
                errors.append(f"{host}:redirect_downgraded_to_http")
                break
            safe = _is_safe_target(url)
            if safe is None:
                errors.append(f"{host}:dns_resolution_failed")
                break
            if not safe:
                errors.append(f"{host}:unsafe_target")
                break
            if before_request is not None:
                before_request(_host_of(url))
            try:
                resp = session.get(
                    url,
                    headers={"Accept": "application/json"},
                    allow_redirects=False,
                    timeout=timeout,
                    stream=True,
                )
            except requests.RequestException as e:
                errors.append(f"{host}:{type(e).__name__}")
                break
            if resp.status_code != 200:
                resp.close()
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                url = urljoin(url, resp.headers["Location"])
                continue
            if resp.status_code == 404:
                last_source = _host_of(url)  # "no providers known here"
                not_found = True
                break
            if resp.status_code == 429:
                result.rate_limited_hosts.append(_host_of(url))
                errors.append(f"{host}:HTTP 429")
                break
            if resp.status_code in _ROUTING_UNMEASURED_STATUSES or resp.status_code >= 500:
                errors.append(f"{host}:HTTP {resp.status_code}")
                break
            if resp.status_code != 200:
                errors.append(f"{host}:HTTP {resp.status_code}")
                break
            try:
                body = _read_capped(resp, _ROUTING_MAX_BODY_BYTES)
            except requests.RequestException as e:
                errors.append(f"{host}:{type(e).__name__}")
                break
            finally:
                resp.close()
            if body is None:
                errors.append(f"{host}:response_too_large")
                break
            try:
                payload = json.loads(body)
            except ValueError:
                errors.append(f"{host}:bad_json")
                break
            last_source = _host_of(url)
            break
        if payload is None and not not_found:
            inconclusive += 1
            continue
        ids = [] if payload is None else _parse_provider_records(payload, require_transport=require_transport)
        ff = [p for p in ids if p in own]
        found = ProviderResult(
            status="ok",
            total=len(ids),
            ff=len(ff),
            non_ff=len(ids) - len(ff),
            ids=ids[: max(0, max_ids)],
            source=last_source,
        )
        if found.non_ff >= 1:
            found.detail = ";".join(errors)
            found.rate_limited_hosts = result.rate_limited_hosts
            return found
        # "nobody" / "only Feral File": the first such answer is the
        # candidate verdict (an FF-only answer beats a "nobody" of equal
        # standing); keep asking, an IPNI-only endpoint may know a copy.
        clean = inconclusive == 0
        if best is None or (clean and not best_clean) or (clean == best_clean and best.total == 0 < found.total):
            best = found
            best_clean = clean
    if best is not None and best_clean:
        best.detail = ";".join(errors)
        best.rate_limited_hosts = result.rate_limited_hosts
        return best
    result.detail = ";".join(errors)
    return result


@dataclass
class FetchResult:
    """Outcome of fetching one CID path through the public gateway pool.

    ``status``: ``ok`` (bytes served by ``gateway``), ``fail`` (enough
    distinct operators gave a content answer -- 404/410/wrong type -- to
    call it), ``unmeasured`` (every operator was rate-limited, cooling
    down, out of budget, or answered with a transport error: NOT evidence
    about the file), or ``deferred`` (the primary could not fetch it in
    time; a background worker retries it later and the row is rewritten).
    ``attempts`` lists ``host:outcome`` in order.
    """

    status: str
    gateway: str = ""
    attempts: list[str] = field(default_factory=list)

    @property
    def cell(self) -> str:
        """CSV cell: ``ok:<gateway>[;<host>:<reason>;...]`` (the gateway that
        served it, then any earlier failed attempts -- evidence for
        calibrating the pool), ``fail:<host>:<reason>;...``,
        ``unmeasured[:<host>:<reason>;...]``, ``deferred:<host>:<reason>``.
        Consumers take the gateway as the text between ``ok:`` and the first
        ``;``."""
        tail = ";".join(self.attempts)
        if self.status == "ok":
            return f"ok:{self.gateway}" + (f";{tail}" if tail else "")
        return f"{self.status}:{tail}" if tail else self.status


# Probe outcomes that say nothing about the content (route to another
# operator, never count toward a content failure): transport errors, DNS,
# and the transient HTTP statuses. Unlike the ours probe's one retry (which
# treats a 410 as transient, agentic-workflows#48), 410 here IS a
# content answer: the plan (section 4.1) counts 404/410/wrong type as
# content failures, and a second operator is asked before ``fail``.
_FETCH_TRANSIENT_HTTP = {408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524}


def _short_reason(detail: str | None, status: int | None) -> str:
    d = detail or "probe failed"
    # Detail first: redirect-budget exhaustion carries the last 3xx as its
    # status, and must stay distinguishable from a 3xx on the terminal HEAD.
    if d.startswith("redirect chain exceeded"):
        return "redirect-budget"
    if status is not None:
        return str(status)
    if d.startswith("HEAD failed") or d.startswith("range-GET failed"):
        return "transport"
    if d.startswith("dns_resolution_failed"):
        return "dns"
    if d.startswith("unsafe_redirect_target"):
        return "unsafe-redirect"
    return d.split(":", 1)[0].replace(" ", "-")[:32]


# What one probe answer means for the fetch loop (the rules of
# ``fetch_from_public_gateway``'s docstring, as data):
#   ok               the gateway served the bytes;
#   rate_limited     HTTP 429: the operator is shedding load;
#   inconclusive     this HOST said nothing about the content (transport,
#                    DNS, SSRF refusal, transient HTTP, a terminal 3xx);
#   content_failure  a verdict-grade answer that is not the content
#                    (404/410/403, wrong type, zero length, redirect loop).
def classify_public_outcome(ok: bool, reason: str, status: int | None) -> str:
    if ok:
        return "ok"
    if status == 429:
        return "rate_limited"
    if reason != "redirect-budget" and (
        status is None or status in _FETCH_TRANSIENT_HTTP or 300 <= status < 400
    ):
        return "inconclusive"
    return "content_failure"


# The same answer read for a PRIMARY (dedicated) gateway, plan section 2 as
# corrected on prod-02 2026-09-09 (Filebase answers 504 for a CID it cannot
# fetch from the network in time -- 6% of ours -- which is about THAT CID,
# not about us):
#   gateway_refusal  401/402/403/429 -- the gateway said no to us: open its
#                    circuit and go to the backups;
#   inconclusive     any 5xx, transport / DNS / SSRF / 3xx / redirect budget,
#                    408/425 -- no evidence about the content: ask one backup
#                    for a second opinion; N in a row open the circuit
#                    (census.primary_transport_failures_to_open);
#   content_failure  404/410, wrong type, zero length;
#   ok.
def classify_primary_outcome(ok: bool, reason: str, status: int | None) -> str:
    if ok:
        return "ok"
    if status in (401, 402, 403, 429):
        return "gateway_refusal"
    if status is None or 300 <= status < 400 or status >= 500 or reason == "redirect-budget" \
            or status in _FETCH_TRANSIENT_HTTP:
        return "inconclusive"
    return "content_failure"


@dataclass
class ProbeAnswer:
    """One gateway probe, classified for the fetch loop plus the facts the
    primary tier accounts for."""

    kind: str
    reason: str
    status: int | None
    requests: int = 1
    egress_bytes: int = 0
    retry_after: float | None = None


def probe_gateway(
    gw,
    ipfs_ref: str,
    *,
    session: requests.Session,
    cfg,
    budgets: HostBudgets,
    timeout: tuple[float, float],
    accepted_prefixes: tuple[str, ...],
    follow_redirects: int,
) -> ProbeAnswer:
    """One probe of ``ipfs_ref`` through ``gw`` (a ``gateways.Gateway``),
    classified per ``classify_primary_outcome`` for a primary and
    ``classify_public_outcome`` otherwise. The gateway's own headers go to
    its own host only."""
    gw_url = gw.url_for(ipfs_ref)
    if gw_url is None:
        return ProbeAnswer("content_failure", "unparseable-ipfs-reference", None, requests=0)
    capture: dict = {}
    ok, detail, _evidence, status, _ctype = _probe_media_url(
        gw_url,
        session=session,
        cfg=cfg,
        budgets=budgets,
        timeout=timeout,
        accepted_prefixes=accepted_prefixes,
        follow_redirects=follow_redirects,
        headers_for=gw.headers_for,
        capture=capture,
    )
    reason = _short_reason(detail, status)
    classify = classify_primary_outcome if getattr(gw, "is_primary", False) else classify_public_outcome
    return ProbeAnswer(
        classify(ok, reason, status), reason, status,
        requests=int(capture.get("requests", 1)),
        egress_bytes=int(capture.get("header_bytes") or 0) + int(capture.get("body_bytes") or 0),
        retry_after=capture.get("retry_after"),
    )


def fetch_from_public_gateway(
    ipfs_ref: str,
    *,
    pool,
    session: requests.Session,
    cfg,
    budgets: HostBudgets,
    timeout: tuple[float, float],
    accepted_prefixes: tuple[str, ...],
    follow_redirects: int,
    attempts: int = 2,
    before_request: Callable[[str], None] | None = None,
    tiers: tuple[str, ...] = ("primary", "backup"),
    defer_inconclusive: bool = False,
) -> FetchResult:
    """Fetch ``<cid>[/path]`` through ONE gateway Feral File does not operate.

    ``tiers`` limits the pass (``("primary",)`` for a deferred retry,
    ``("backup",)`` for the deferred backup phase). ``defer_inconclusive``:
    a primary that cannot fetch the CID in time (5xx / timeout), or a
    primary that is merely cooling, answers ``deferred`` instead of asking
    the backups now -- the census's deferred worker takes it from there.

    Two tiers (plan section 3). ``pool`` supplies
    both: ``pool.primaries()`` (available dedicated gateways, in order) and
    ``pool.pick(exclude_operators, exclude_hosts, probe_ref, wait)`` (the
    public gateways: rotation, cooldown, budget) -- and takes the reports
    (``primary_answered``, ``mark_rate_limited``, ``mark_ok``).

    Primary tier, per ``classify_primary_outcome``:

    - ok -> ``ok:<primary>``; the backups are never asked;
    - a gateway refusal (401/402/403/429) opens the primary's circuit; N
      inconclusive answers in a row (5xx, transport, timeouts) do too; the
      CID goes to the next primary, then to the backups -- the primary
      never waits;
    - a content failure (404/410/wrong type) or an inconclusive answer
      (Filebase's 504 for a CID it could not fetch in time, a timeout) asks
      ONE backup for a second opinion, only if a backup is available right
      now (no waiting for a cooldown): ok -> ``ok:<backup>;<primary>:504``;
      content failure on both -> ``fail``; nothing available, or only one
      verdict-grade answer -> ``unmeasured``.

    Backup tier (no primary configured or none available), per
    ``classify_public_outcome``:

    - ok on the first gateway that serves the bytes;
    - a CONTENT failure (404/410/403, wrong content-type, zero length, a
      redirect chain that exceeds the budget) moves to another operator;
      after ``attempts`` distinct content failures the fetch is ``fail``;
    - HTTP 429 cools that operator (pool) and routes around it -- it never
      counts toward ``attempts``, and the operator's other host may still
      serve this CID after the release. Transport errors, DNS / SSRF refusals,
      transient statuses and a terminal 3xx (a 30x without Location) are
      inconclusive too, but they only exclude that HOST -- one node's
      answer, the operator's other host is still worth asking;
    - when the pool has nothing left: ``fail`` if a content failure was
      seen and every operator was actually asked, else ``unmeasured``.
      One 404 with an operator we could not ask is an incomplete
      measurement, not a verdict.

    The reference itself is what a cooled operator's release probe fetches
    (an unprobed real CID; a cached tiny CID says nothing about a quota).
    """
    if not ipfs_ref or ipfs_gateway_url(f"ipfs://{ipfs_ref}", "x") is None:
        return FetchResult("fail", attempts=["unparseable-ipfs-reference"])

    def probe(gw) -> ProbeAnswer:
        if before_request is not None:
            before_request(gw.host)
        rt = getattr(gw, "read_timeout_sec", None)
        return probe_gateway(
            gw, ipfs_ref, session=session, cfg=cfg, budgets=budgets,
            timeout=(timeout[0], rt) if rt else timeout,
            accepted_prefixes=accepted_prefixes, follow_redirects=follow_redirects,
        )

    outcomes: list[str] = []
    rounds = 0
    while True:
        rounds += 1
        result = _fetch_once(ipfs_ref, pool=pool, probe=probe, attempts=attempts, outcomes=outcomes,
                             tiers=tiers, defer=defer_inconclusive)
        if result.status != "unmeasured" or rounds >= 3 or "primary" not in tiers or defer_inconclusive:
            return result
        # Nothing could answer right now. With a primary that is merely
        # cooling (circuit open, or half-open in another worker's hands) the
        # honest move is to wait for it -- minutes -- rather than record the
        # CID as unmeasured while the backups sit in hour-long cooldowns
        # (prod-02 2026-09-09 08:59: 700 unmeasured rows a minute).
        if not pool.wait_for_primary():
            return result


def _fetch_once(ipfs_ref: str, *, pool, probe, attempts: int, outcomes: list[str],
                tiers: tuple[str, ...] = ("primary", "backup"), defer: bool = False) -> FetchResult:
    """One pass over the requested tiers (see ``fetch_from_public_gateway``)."""
    # -- primary tier --
    primaries = list(pool.primaries()) if "primary" in tiers else []
    if "primary" in tiers and not primaries and defer:
        cooling = pool.primary_cooling()
        if cooling:
            return FetchResult("deferred", attempts=outcomes + [f"{h}:circuit-open" for h in cooling])
    for gw in primaries:
        try:
            answer = probe(gw)
        except BaseException:
            pool.primary_abandoned(gw)
            raise
        pool.primary_answered(gw, answer)
        if answer.kind == "ok":
            pool.mark_ok(gw.host)
            return FetchResult("ok", gateway=gw.host, attempts=outcomes)
        outcomes.append(f"{gw.host}:{answer.reason}")
        if answer.kind == "gateway_refusal":
            continue  # the pool opened the circuit; next primary, then the backups
        if "backup" not in tiers:
            return FetchResult("unmeasured", attempts=outcomes)  # a primary-only retry: not this time
        if answer.kind == "inconclusive" and defer:
            # No evidence yet (504 / timeout): the gateway is still fetching;
            # the deferred worker asks again later.
            return FetchResult("deferred", attempts=outcomes)
        # Content failure, or no evidence (504 / timeout: the gateway could
        # not fetch THIS CID in time): one second opinion from a backup that
        # is available right now, never a wait.
        second = pool.pick(probe_ref=ipfs_ref, wait=False)
        if second is None:
            pool.note_second_opinion(gw, answer, None, None)
            return FetchResult("unmeasured", attempts=outcomes)
        answer2 = probe(second)
        pool.backup_answered(second, answer2)
        pool.note_second_opinion(gw, answer, second, answer2)
        if answer2.kind == "ok":
            pool.mark_ok(second.host)
            return FetchResult("ok", gateway=second.host, attempts=outcomes)
        outcomes.append(f"{second.host}:{answer2.reason}")
        if answer2.kind == "content_failure" and answer.kind == "content_failure":
            return FetchResult("fail", attempts=outcomes)  # two verdict-grade answers
        if answer2.kind == "rate_limited":
            pool.mark_rate_limited(second.host, retry_after=answer2.retry_after)
        return FetchResult("unmeasured", attempts=outcomes)  # one 404 + one timeout is not a verdict

    # -- backup tier: no primary configured, or every primary unavailable --
    if "backup" not in tiers:
        return FetchResult("unmeasured", attempts=outcomes)
    tried: set[str] = set()        # operators that gave a verdict-grade answer
    tried_hosts: set[str] = set()  # hosts that answered inconclusively
    content_failures = 0
    inconclusive = 0
    while True:
        gw = pool.pick(exclude_operators=tried, exclude_hosts=tried_hosts, probe_ref=ipfs_ref)
        if gw is None:
            break
        tried_hosts.add(gw.host)
        answer = probe(gw)
        pool.backup_answered(gw, answer)
        if answer.kind == "ok":
            pool.mark_ok(gw.host)
            return FetchResult("ok", gateway=gw.host, attempts=outcomes)
        outcomes.append(f"{gw.host}:{answer.reason}")
        if answer.kind == "rate_limited":
            # The pool cools the whole operator; this CID may still be served
            # by the operator's other host once it is released (with two
            # operators left, excluding the operator meant every 429 waited
            # out the other one's cooldown -- prod-02 2026-09-09 03:00).
            pool.mark_rate_limited(gw.host, retry_after=answer.retry_after)
            inconclusive += 1
            continue
        if answer.kind == "inconclusive":
            inconclusive += 1  # host excluded; the operator's other hosts remain
            continue
        tried.add(gw.operator)
        content_failures += 1
        if content_failures >= attempts:
            return FetchResult("fail", attempts=outcomes)
    if content_failures and not inconclusive and tried >= pool.operators():
        # Every operator answered, all with content failures (fewer than
        # ``attempts`` operators exist): that is a verdict, not a gap.
        return FetchResult("fail", attempts=outcomes)
    return FetchResult("unmeasured", attempts=outcomes)


# -- orchestration helper --
