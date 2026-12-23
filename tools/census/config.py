"""Census configuration: dataclass defaults, YAML overlay, validation.

Secrets are never in the file: the YAML names environment variables.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import yaml


log = logging.getLogger(__name__)


# -- dataclasses --


@dataclass(frozen=True)
class FeralfileConfig:
    base_url: str = "https://feralfile.com"
    exhibitions_page_size: int = 100
    artworks_page_size: int = 300


@dataclass(frozen=True)
class TezosConfig:
    tzkt_base_url: str = "https://api.tzkt.io"
    connect_timeout_sec: float = 5.0
    read_timeout_sec: float = 15.0


@dataclass(frozen=True)
class HttpConfig:
    connect_timeout_sec: float = 5.0
    read_timeout_sec: float = 15.0
    follow_redirects: int = 3


@dataclass(frozen=True)
class ConcurrencyConfig:
    feralfile_workers: int = 10
    tzkt_workers: int = 6
    media_workers: int = 10


@dataclass(frozen=True)
class AssetCheckConfig:
    accepted_media_content_types: tuple[str, ...] = (
        "image/",
        "video/",
        "audio/",
        "model/",
        "application/octet-stream",
        "text/html",
    )


def gateway_slug(gateway_host: str) -> str:
    """CSV column slug for a gateway domain: dots/hyphens become underscores.

    ``ipfs.feralfile.com`` -> ``ipfs_feralfile_com``. The census CSV header is
    GENERATED from the configured gateway list via this function so the
    columns cannot silently disagree with the config.
    """
    return gateway_host.strip().lower().replace(".", "_").replace("-", "_")


@dataclass(frozen=True)
class PublicGateway:
    """One entry of ``census.public_gateways``.

    ``operator`` groups hosts that share a request quota: a 429 from one
    cools every host with the same tag, and the fetch rotation never picks
    two hosts of the same operator for one CID. ipfs.io, dweb.link and
    trustless-gateway.link are one Cloudflare-fronted fleet (2026-09-08:
    their 429 counts moved in lockstep), so they carry the same tag.
    """

    host: str
    operator: str = ""
    # Backup only: the operator's request quota per CLOCK HOUR (the census
    # uses census.public_window_share of it). None = census.public_probes_per_hour.
    # Measured from prod-02 2026-09-09: Shipyard ~500-600 per clock hour (blocks
    # at :00 sharp), Pinata ~110 per window. The pre-2026-09 key
    # probes_per_10min is still read (x6, with a warning).
    probes_per_hour: int | None = None
    # Credential for a dedicated gateway: auth_header_env names an environment
    # variable whose value is sent as the request header auth_header_name
    # (declared last, below). Filebase dedicated gateways take an API token in
    # ``x-filebase-gateway-token`` (filebase.com/docs/ipfs/gateways/access-controls;
    # the value is the raw token); a gateway behind HTTP Basic auth takes
    # ``Authorization`` with "Basic <base64 user:pass>". The value is read once
    # at start-up (gateways.Gateway.from_config), sent ONLY to this host over
    # https (never to a redirect target on another host) and never logged or
    # written to the CSV / pool events. Empty auth_header_env = no auth.
    auth_header_env: str = ""
    # "backup" (default; a public gateway, today's pool rules) or "primary"
    # (a dedicated gateway: tried first, paced only by min_interval_ms, a
    # monthly allowance instead of a per-window budget, a circuit breaker
    # opened by 401/402/403/429/5xx).
    tier: str = "backup"
    # Primary only. min_interval_ms: spacing for this host (default
    # census.primary_min_interval_ms). monthly_*: the provider's allowance;
    # the census marks the gateway exhausted at allowance_margin x these.
    # billing_day: UTC day of month the allowance resets (1-28).
    min_interval_ms: int | None = None
    monthly_requests: int | None = None
    monthly_egress_bytes: int | None = None
    billing_day: int = 1
    # The request header the credential goes in (last: positional callers
    # predate it).
    auth_header_name: str = "Authorization"
    # Primary only: read timeout for this gateway (default
    # census.primary_read_timeout_sec). A dedicated gateway fetches an
    # unpinned CID from the IPFS network on first request, which can take
    # tens of seconds; 15 s is a mistake here (prod-02
    # 2026-09-09: two timeouts in a row opened the circuit and the run fell
    # to the throttled backups).
    read_timeout_sec: float | None = None

    def __post_init__(self):
        object.__setattr__(self, "host", self.host.strip().lower())
        object.__setattr__(self, "operator", (self.operator or self.host).strip().lower())
        object.__setattr__(self, "auth_header_env", (self.auth_header_env or "").strip())
        object.__setattr__(self, "auth_header_name", (self.auth_header_name or "Authorization").strip())
        object.__setattr__(self, "tier", (self.tier or "backup").strip().lower())


# Feral File's own IPFS nodes (peer IDs). prod-02 is the only one:
# ipfs.bitmark.com is the same node, ff-pin-1 was retired 2026-10. A provider record
# carrying one of these is "ours" -- it counts toward providers_ff, never
# toward the non-FF count that makes a file `redundant`.
FF_PEER_IDS = (
    "12D3KooWMVuQC4zVgqkuYeJ8dZtZjJR8ws13DKvE5kQtogAKg24Q",  # prod-02, ipfs.feralfile.com
)


@dataclass(frozen=True)
class CensusConfig:
    """Full-universe census scan: one CSV row per (token, resource) plus an
    aggregate-only summary.

    The CSV (schema 2) answers "if Feral File disappeared, would this file
    still be retrievable?" per CID with three signals -- our own gateway,
    ONE public gateway Feral File does not operate, and delegated routing
    (who provides the CID) -- and a verdict column. Consumers detect the
    shape by the presence of the ``verdict`` column, not by a version
    sentinel. Schema 1 (pre-2026-09: one ``<gateway>_ok`` column per
    configured gateway, every gateway probed per row) was retired in
    2026-09 (plan section 12.1); the setting
    stays so an old config fails loudly instead of silently producing a
    different CSV.
    """

    schema: int = 2
    # -- the three signals --
    # Feral File nodes by peer ID (see FF_PEER_IDS). Providers with these IDs
    # are "ours"; anything else is a third party holding the bytes.
    own_peer_ids: tuple[str, ...] = FF_PEER_IDS
    # Gateways Feral File operates. The FIRST entry is probed as the "ours"
    # column (ipfs.feralfile.com runs Gateway.NoFetch=true, so a 200 means
    # the node holds the bytes locally); every entry is excluded from the
    # public pool. ipfs.bitmark.com is the same organisation, same failure
    # domain.
    own_gateways: tuple[str, ...] = ("ipfs.feralfile.com", "ipfs.bitmark.com")
    # Our own gateways are not a public quota: per_host_min_interval_ms (1 s,
    # sized for Cloudflare-fronted public gateways) would cap the "ours"
    # signal at 0.5 CID/s on its own (when a probe was 2 HEADs) -- 13 h for
    # the universe. They get their own, tighter spacing.
    own_gateway_min_interval_ms: int = 100
    # TZKT is not a public IPFS gateway either: 1 s/token would put a 1.5 h
    # floor under the 5,320 Tezos tokens' metadata. Free tier is ~10 r/s.
    tzkt_min_interval_ms: int = 150
    # Progress heartbeat in the log (seconds; 0 disables): tokens done, rows,
    # cache hits, routing lookups, and the public pool's state per operator.
    # The census is otherwise silent between warnings, and a pool-wide
    # cooldown looks exactly like a hang from the outside.
    progress_log_interval_sec: float = 60.0
    # Delegated routing (IPIP-337 / Routing V1) endpoints, tried in order per
    # CID until one returns >= 1 provider. delegated-ipfs.dev (Shipyard's
    # someguy) covers the DHT + IPNI; cid.contact is IPNI only, so it misses
    # content our own kubo node announces to the DHT -- it is the fallback,
    # not the primary. ipfs.io/routing/v1 301s to delegated-ipfs.dev.
    routing_endpoints: tuple[str, ...] = (
        "https://delegated-ipfs.dev",
        "https://cid.contact",
    )
    routing_min_interval_ms: int = 500
    # Only count provider records that advertise a transport we can fetch
    # over (transport-bitswap / transport-ipfs-gateway-http). Off by default:
    # a peer record without protocols is still a peer that announced the CID.
    routing_require_transport: bool = False
    # How many provider peer IDs the CSV keeps per CID (';'-joined).
    provider_ids_max: int = 5
    # Public gateways from DIFFERENT operators. One CID is fetched through
    # ONE of them (round-robin), a second operator only on a content failure
    # (404/410/wrong type); a 429 cools the operator and routes around it.
    # Measured 2026-09-09 from the office network (see probe plan section 5):
    # w3s.link 301s to dweb.link (so it is
    # Shipyard's quota, not a fourth operator) and trustless-gateway.link is
    # DNS-blocked here; both left out of the default pool.
    public_gateways: tuple[PublicGateway, ...] = (
        PublicGateway("ipfs.io", "shipyard"),
        PublicGateway("dweb.link", "shipyard"),
        PublicGateway("gateway.pinata.cloud", "pinata"),
        PublicGateway("4everland.io", "4everland"),
    )
    # Distinct operators tried per CID before the public fetch is `fail`.
    # With a primary configured: the primary plus one backup second opinion.
    public_fetch_attempts: int = 2
    # Primary tier: default spacing for a dedicated gateway (not a shared
    # quota; 200 ms = 5/s), the safety factor applied to its monthly
    # allowance, and where the allowance counters + circuit state persist
    # across runs within the billing month.
    primary_min_interval_ms: int = 200
    # Primary: default read timeout (a network fetch of cold content), and how
    # many transport errors IN A ROW open the circuit (a slow fetch is not the
    # gateway refusing us; a dead gateway fails every request).
    primary_read_timeout_sec: float = 90.0
    primary_transport_failures_to_open: int = 5
    allowance_margin: float = 0.85
    # Deferred retries. A CID the primary could not fetch in time (5xx /
    # timeout) is NOT sent to the backups inline: the row is written as
    # `deferred:<primary>:<reason>` (verdict unmeasured), the reference is
    # recorded in <csv stem>.deferred.jsonl, and a background worker retries
    # it on the primary every deferred_retry_interval_sec, deferred_retries
    # times (a dedicated gateway usually finishes fetching in the background
    # after the first ask); after that the worker fetches it through the
    # backups at their own pace. The main scan never waits for these; the run
    # ends when the queue is drained and the rows are rewritten in place. An
    # interrupted run leaves them `deferred` (unmeasured) for the resume.
    deferred_retry_interval_sec: float = 600.0
    deferred_retries: int = 3
    deferred_poll_sec: float = 15.0
    gateway_usage_path: str = "~/.local/state/ff-census/census_gateway_usage.json"
    # Backup-tier pacing (plan section 7): each
    # operator has a request cap L per CLOCK HOUR (public_probes_per_hour, or
    # the entry's probes_per_hour); the pool admits a request only while
    # prev_hour_total x (1 - t/3600) + this_hour_total < public_window_share x L
    # -- the sliding-window approximation Cloudflare enforces (Shipyard blocks
    # at :00 sharp when the previous hour exceeded L). A 429 at >= 20% of the
    # configured cap lowers L to the estimate at that moment (never raised
    # again automatically; a config change or a day's age resets it); below
    # that it is not a measurement and only the cooldown applies. Requests are
    # counted per HTTP request, redirect hops included; the per-hour counts
    # persist across census-resume so an inherited hour's debt is drained
    # before the first request. (The 10-minute token bucket + AIMD of
    # 2026-09-08/09 measured these quotas and was retired, section 12.2; the
    # old key public_probes_per_10min is still read, x6, with a warning.)
    public_probes_per_hour: int = 600
    public_window_share: float = 0.8
    # Pace each operator's share evenly across the hour (one probe every
    # 3600 / (share x L) seconds) instead of burning it early and idling.
    spread_public_budget: bool = True
    # A cooled operator is release-probed with the waiting worker's own
    # reference at most once per this many seconds.
    release_probe_min_gap_sec: float = 300.0
    # A cooled-down operator is released by one probe of an UNPROBED REAL
    # reference (the CID the waiting worker is fetching) answering with a
    # content-level status; otherwise its cooldown doubles again. (The tiny
    # cooldown_probe_cid of 2026-09-08 was a cache hit at every gateway and
    # said nothing about the quota; retired, plan section 12.4.)
    # Minimum spacing between consecutive requests to the SAME host. 1000ms
    # (1 req/s/host): the 2026-09-08 census at 250ms drew 24,606 HTTP 429s
    # from ipfs.io and 24,696 from dweb.link once ~22k newly content-addressed
    # files joined the probe path in one run.
    per_host_min_interval_ms: int = 1000
    # The Ethereum JSON-RPC endpoint is not a public gateway: it gets its own
    # (tighter) spacing so a chain-sourced census is not 35k x 1s of waiting.
    eth_rpc_min_interval_ms: int = 100
    # HTTP 429 is the gateway shedding load. Instead of recording it as a
    # probe failure (which the status page would count as a gateway gap), the
    # scanner PAUSES that host (cooldown, doubling per consecutive 429 up to
    # the max) and retries the probe up to rate_limit_retries times. (The
    # adaptive host spacing -- adaptive_interval_max_ms -- was retired in
    # 2026-09, plan section 12.3: a host's spacing is its configured
    # minimum.) Counted in the summary line
    # "Rate limited: retries=N recovered=M exhausted=K". The public pool
    # adds per-OPERATOR cooldown (a 429 from dweb.link cools ipfs.io too)
    # and the fetch routes to another operator first.
    # The ceiling is 10 min: the public gateways' quota window refills on a
    # ~10-20 min cycle (2026-09-08 re-probe: ~500 tokens pass, ~1,000-1,500
    # all-429, repeat), and 120 s just re-entered the same exhausted window.
    rate_limit_retries: int = 3
    rate_limit_cooldown_ms: int = 15000
    rate_limit_cooldown_max_ms: int = 600000
    # Where Ethereum token metadata comes from. "chain" (default) reads
    # tokenURI() over JSON-RPC and fetches the document it names (ipfs://
    # via eth_doc_gateway) -- the token's own survival path, unaffected by
    # anything feralfile.com layers on top (alternativePreviewURI overlays,
    # gateway rewrites). "api" is the pre-2026-09 behaviour:
    # feralfile.com/api/contracts/<c>/tokens/<id>. Tezos always reads TZKT.
    eth_metadata_source: str = "chain"
    eth_rpc_url_env: str = "CENSUS_ETH_RPC_URL"
    eth_doc_gateway: str = "ipfs.feralfile.com"
    # Census worker pool (small on purpose; the rate limiter is the real cap).
    workers: int = 4
    # Gateway probes get their own redirect budget: dweb.link 301s to
    # <cid>.ipfs.dweb.link subdomains, which eats a hop.
    probe_follow_redirects: int = 5
    # Public gateways are load-balanced across nodes that answer
    # inconsistently: one HEAD gets a timeout / connection reset / HTTP 410
    # (ipfs.io's denylist code, observed for CIDs it served 200 a minute
    # later) and the next succeeds. A single transport-level failure is not
    # evidence the file is unavailable, so census probes retry ONCE -- after
    # a short delay, on a fresh connection -- before recording ``fail``.
    # Recovered/still-failed counts surface in the census summary so the
    # noise rate stays visible. Content-shaped failures (404, 403, wrong
    # content-type, zero length, unsafe redirect) are never retried.
    probe_retry_once: bool = True
    probe_retry_delay_ms: int = 2000
    cdn_hosts: tuple[str, ...] = ("cdn.feralfileassets.com",)
    csv_dir: str = "~/.local/state/ff-census"
    checkpoint_path: str = "~/.local/state/ff-census/census_checkpoint.json"
    checkpoint_every_tokens: int = 25


@dataclass(frozen=True)
class CacheConfig:
    path: str = "~/.local/state/ff-census/token-cache.json"
    refresh_on_updatedAt_change: bool = True


@dataclass(frozen=True)
class Config:
    feralfile: FeralfileConfig = field(default_factory=FeralfileConfig)
    tezos: TezosConfig = field(default_factory=TezosConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
    asset_check: AssetCheckConfig = field(default_factory=AssetCheckConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    census: CensusConfig = field(default_factory=CensusConfig)


# -- loaders --


def _merge_dataclass(cls, base, overrides: dict[str, Any] | None):
    """Construct a frozen dataclass instance by merging defaults with overrides.

    Nested dataclasses are recursed into when the override is itself a dict.
    Unknown keys are ignored with a YAML-tolerant policy (the operator can
    add comments / forward-compat keys without breaking the loader).
    """
    if overrides is None:
        return base
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if f.name not in overrides:
            kwargs[f.name] = getattr(base, f.name)
            continue
        v = overrides[f.name]
        current = getattr(base, f.name)
        # Recurse into nested dataclasses.
        if dataclasses.is_dataclass(current) and isinstance(v, dict):
            kwargs[f.name] = _merge_dataclass(type(current), current, v)
        elif isinstance(current, tuple) and isinstance(v, list):
            kwargs[f.name] = tuple(v)
        else:
            kwargs[f.name] = v
    return cls(**kwargs)


def _normalize_public_gateways(raw) -> tuple[PublicGateway, ...]:
    """Accept YAML ``public_gateways`` as a list of ``{host, operator}``
    mappings or bare host strings (operator defaults to the host)."""
    out: list[PublicGateway] = []
    for entry in raw or ():
        if isinstance(entry, PublicGateway):
            out.append(entry)
        elif isinstance(entry, str):
            out.append(PublicGateway(entry))
        elif isinstance(entry, dict) and isinstance(entry.get("host"), str):
            budget = entry.get("probes_per_hour")
            legacy = entry.get("probes_per_10min")
            if budget is None and legacy is not None:
                if isinstance(legacy, bool) or not isinstance(legacy, int):
                    raise ValueError(f"census.public_gateways probes_per_10min must be an integer; got {legacy!r}")
                log.warning("census.public_gateways: %s uses the retired key probes_per_10min (%s); read as probes_per_hour %s",
                            entry.get("host"), legacy, legacy * 6)
                budget = legacy * 6
            if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int)):
                raise ValueError(
                    f"census.public_gateways probes_per_hour must be an integer; got {budget!r}"
                )
            ints: dict[str, int | None] = {}
            for key in ("min_interval_ms", "monthly_requests", "monthly_egress_bytes"):
                v = entry.get(key)
                if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                    raise ValueError(f"census.public_gateways {key} must be an integer; got {v!r}")
                ints[key] = v
            bday = entry.get("billing_day", 1)
            if isinstance(bday, bool) or not isinstance(bday, int):
                raise ValueError(f"census.public_gateways billing_day must be an integer; got {bday!r}")
            rt = entry.get("read_timeout_sec")
            if rt is not None and (isinstance(rt, bool) or not isinstance(rt, (int, float))):
                raise ValueError(f"census.public_gateways read_timeout_sec must be a number; got {rt!r}")
            out.append(PublicGateway(
                entry["host"], str(entry.get("operator") or ""), budget,
                str(entry.get("auth_header_env") or ""), str(entry.get("tier") or "backup"),
                ints["min_interval_ms"], ints["monthly_requests"], ints["monthly_egress_bytes"], bday,
                auth_header_name=str(entry.get("auth_header_name") or "Authorization"),
                read_timeout_sec=float(rt) if rt is not None else None,
            ))
        else:
            raise ValueError(
                "census.public_gateways entries must be a host string or a "
                f"{{host, operator}} mapping; got {entry!r}"
            )
    return tuple(out)


def load(config_path: str | None = None) -> Config:
    """Defaults overlaid with the YAML file, validated."""
    raw: dict[str, Any] = {}
    if config_path:
        with open(config_path, "r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"config file {config_path!r} must be a YAML mapping at the top level"
                )
            if isinstance(loaded.get("census"), dict):
                c = loaded["census"]
                if "public_probes_per_hour" not in c and isinstance(c.get("public_probes_per_10min"), int) \
                        and not isinstance(c.get("public_probes_per_10min"), bool):
                    per_hour = c["public_probes_per_10min"] * 6
                    log.warning("census.public_probes_per_10min is retired; read as public_probes_per_hour %s%s",
                                per_hour, " -- above the default 600 and Shipyard's measured ~500-600/hour"
                                if per_hour > CensusConfig.public_probes_per_hour else "")
                    c["public_probes_per_hour"] = per_hour
            raw = loaded

    cfg = _merge_dataclass(Config, Config(), raw)
    cfg = dataclasses.replace(
        cfg,
        census=dataclasses.replace(
            cfg.census,
            public_gateways=_normalize_public_gateways(cfg.census.public_gateways),
        ),
    )

    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    """Raise ``ValueError`` on misconfiguration."""
    if cfg.http.follow_redirects < 0:
        raise ValueError("http.follow_redirects must be >= 0")
    if cfg.tezos.connect_timeout_sec <= 0 or cfg.tezos.read_timeout_sec <= 0:
        raise ValueError("tezos timeouts must be positive")
    if cfg.http.connect_timeout_sec <= 0 or cfg.http.read_timeout_sec <= 0:
        raise ValueError("http timeouts must be positive")
    if cfg.census.workers < 1:
        raise ValueError("census.workers must be >= 1")
    if cfg.census.per_host_min_interval_ms < 0:
        raise ValueError("census.per_host_min_interval_ms must be >= 0")
    if cfg.census.probe_follow_redirects < 1:
        raise ValueError("census.probe_follow_redirects must be >= 1")
    if cfg.census.schema != 2:
        raise ValueError(
            f"census.schema must be 2; got {cfg.census.schema!r}. Schema 1 (per-gateway "
            "columns) was retired in 2026-09"
        )
    _validate_census_v2(cfg.census)
    if cfg.census.probe_retry_delay_ms < 0:
        raise ValueError("census.probe_retry_delay_ms must be >= 0")
    if cfg.census.eth_rpc_min_interval_ms < 0:
        raise ValueError("census.eth_rpc_min_interval_ms must be >= 0")
    if cfg.census.rate_limit_retries < 0:
        raise ValueError("census.rate_limit_retries must be >= 0")
    if cfg.census.rate_limit_cooldown_ms < 0 or cfg.census.rate_limit_cooldown_max_ms < cfg.census.rate_limit_cooldown_ms:
        raise ValueError("census.rate_limit_cooldown_ms must be >= 0 and <= rate_limit_cooldown_max_ms")
    if cfg.census.eth_metadata_source not in ("chain", "api"):
        raise ValueError(
            f"census.eth_metadata_source must be 'chain' or 'api'; got {cfg.census.eth_metadata_source!r}"
        )
    if not cfg.census.eth_doc_gateway or "/" in cfg.census.eth_doc_gateway:
        raise ValueError("census.eth_doc_gateway must be a bare hostname (e.g. ipfs.feralfile.com)")
    if cfg.census.checkpoint_every_tokens < 1:
        raise ValueError("census.checkpoint_every_tokens must be >= 1")


_PEER_ID_RE = re.compile(r"^(?:[1-9A-HJ-NP-Za-km-z]{40,}|[a-z2-7]{46,})$")


def _validate_census_v2(c: CensusConfig) -> None:
    # An empty or mistyped peer list makes EVERY provider look like a third
    # party and every reachable file `redundant`: fail loudly instead.
    if not c.own_peer_ids:
        raise ValueError("census.own_peer_ids must not be empty")
    for pid in c.own_peer_ids:
        if not isinstance(pid, str) or not _PEER_ID_RE.match(pid.strip()):
            raise ValueError(f"census.own_peer_ids entry does not look like a peer ID: {pid!r}")
    if not c.own_gateways or any((not g) or "/" in g for g in c.own_gateways):
        raise ValueError("census.own_gateways must be a non-empty list of bare hostnames")
    if not c.routing_endpoints:
        raise ValueError("census.routing_endpoints must not be empty")
    for ep in c.routing_endpoints:
        if not ep.lower().startswith("https://"):
            raise ValueError(f"census.routing_endpoints entries must be https:// URLs; got {ep!r}")
    if c.routing_min_interval_ms < 0:
        raise ValueError("census.routing_min_interval_ms must be >= 0")
    if c.own_gateway_min_interval_ms < 0:
        raise ValueError("census.own_gateway_min_interval_ms must be >= 0")
    if c.tzkt_min_interval_ms < 0:
        raise ValueError("census.tzkt_min_interval_ms must be >= 0")
    if c.progress_log_interval_sec < 0:
        raise ValueError("census.progress_log_interval_sec must be >= 0")
    if c.provider_ids_max < 0:
        raise ValueError("census.provider_ids_max must be >= 0")
    if not c.public_gateways:
        raise ValueError("census.public_gateways must not be empty")
    own = {g.strip().lower() for g in c.own_gateways}
    hosts = [g.host for g in c.public_gateways]
    if len(set(hosts)) != len(hosts):
        raise ValueError(f"census.public_gateways lists a host twice: {hosts}")
    overlap = own.intersection(hosts)
    if overlap:
        raise ValueError(
            f"census.public_gateways must not include Feral File's own gateways: {sorted(overlap)}"
        )
    for g in c.public_gateways:
        if not g.host or "/" in g.host:
            raise ValueError(f"census.public_gateways host must be a bare hostname; got {g.host!r}")
        if g.probes_per_hour is not None and g.probes_per_hour < 1:
            raise ValueError(f"census.public_gateways probes_per_hour must be >= 1 for {g.host}")
        if g.auth_header_env and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", g.auth_header_env):
            raise ValueError(
                f"census.public_gateways auth_header_env must be an environment variable name; got {g.auth_header_env!r}"
            )
        if not re.match(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$", g.auth_header_name):
            raise ValueError(
                f"census.public_gateways auth_header_name must be an HTTP header name; got {g.auth_header_name!r}"
            )
        if g.tier not in ("primary", "backup"):
            raise ValueError(f"census.public_gateways tier must be primary or backup for {g.host}; got {g.tier!r}")
        if g.min_interval_ms is not None and g.min_interval_ms < 0:
            raise ValueError(f"census.public_gateways min_interval_ms must be >= 0 for {g.host}")
        if not (1 <= g.billing_day <= 28):
            raise ValueError(f"census.public_gateways billing_day must be 1-28 for {g.host}")
        if g.tier == "primary":
            if not g.auth_header_env:
                raise ValueError(f"census.public_gateways: primary {g.host} needs auth_header_env (a dedicated gateway is authenticated)")
            for key, v in (("monthly_requests", g.monthly_requests), ("monthly_egress_bytes", g.monthly_egress_bytes)):
                if v is None or v < 1:
                    raise ValueError(f"census.public_gateways: primary {g.host} needs {key} >= 1 (the provider's allowance)")
            if g.read_timeout_sec is not None and g.read_timeout_sec <= 0:
                raise ValueError(f"census.public_gateways read_timeout_sec must be > 0 for {g.host}")
        elif (g.monthly_requests is not None or g.monthly_egress_bytes is not None or g.min_interval_ms is not None
              or g.read_timeout_sec is not None):
            raise ValueError(f"census.public_gateways: min_interval_ms / monthly_* / read_timeout_sec apply to tier primary only ({g.host})")
    if not any(g.tier == "backup" for g in c.public_gateways):
        raise ValueError("census.public_gateways needs at least one backup (public) gateway")
    if not (0.0 < c.allowance_margin <= 1.0):
        raise ValueError("census.allowance_margin must be in (0, 1]")
    if c.primary_min_interval_ms < 0:
        raise ValueError("census.primary_min_interval_ms must be >= 0")
    if c.primary_read_timeout_sec <= 0:
        raise ValueError("census.primary_read_timeout_sec must be > 0")
    if c.deferred_retry_interval_sec < 0 or c.deferred_retries < 0 or c.deferred_poll_sec <= 0:
        raise ValueError("census.deferred_retry_interval_sec / deferred_retries must be >= 0 and deferred_poll_sec > 0")
    if c.primary_transport_failures_to_open < 1:
        raise ValueError("census.primary_transport_failures_to_open must be >= 1")
    if c.public_fetch_attempts < 1:
        raise ValueError("census.public_fetch_attempts must be >= 1")
    if c.public_probes_per_hour < 1:
        raise ValueError("census.public_probes_per_hour must be >= 1")
    if not (0.0 < c.public_window_share <= 1.0):
        raise ValueError("census.public_window_share must be in (0, 1]")
    if c.release_probe_min_gap_sec < 0:
        raise ValueError("census.release_probe_min_gap_sec must be >= 0")


def eth_rpc_url(cfg: Config) -> str:
    """Ethereum JSON-RPC URL for the chain-sourced census, only ever from the
    environment (the URL carries the provider key). Empty when unset."""
    return os.environ.get(cfg.census.eth_rpc_url_env, "").strip()
