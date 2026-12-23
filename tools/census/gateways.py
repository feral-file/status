"""Run-time gateway objects for the census public fetch.

``config.PublicGateway`` is the frozen config record (host, operator, budget,
the NAME of the env var holding a credential). ``Gateway`` is what the pool
and the fetch loop work with: it resolves the credential once, builds the
probe URL for a reference, and hands the credential to exactly one host --
its own -- so a redirect to another host never carries it. ``Circuit`` is
the cooldown ladder every gateway operator sits behind (a 429 opens it,
doubling per repeat up to a ceiling; a release probe closes it); the same
class, with different parameters, is the dedicated gateway's circuit
breaker (plan sections 3 and 12.4).

Nothing in this module logs, prints or serialises a credential: ``Gateway``'s
``repr`` shows the host and whether a credential is attached, never its
value.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from config import PublicGateway

log = logging.getLogger(__name__)

TIERS = ("primary", "backup")


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


class Gateway:
    """One gateway the census may fetch through.

    ``headers_for(url)`` returns this gateway's extra request headers (the
    credential header of a dedicated gateway: Filebase's
    ``x-filebase-gateway-token``, or ``Authorization``) when ``url``'s host is
    exactly this gateway's host, and ``None`` for any other URL -- the
    redirect walk calls it per hop, so a subdomain or cross-host redirect
    is never sent the credential.

    ``tier`` is ``backup`` (a public gateway: today's pool rules) or
    ``primary`` (a dedicated gateway: tried first, no per-window budget, a
    monthly ``Allowance``, a ``Circuit`` opened by gateway-level refusals).
    """

    __slots__ = ("host", "operator", "tier", "probes_per_hour", "min_interval_ms", "read_timeout_sec",
                 "allowance", "circuit", "transport_failures", "_headers")

    def __init__(
        self,
        host: str,
        operator: str = "",
        *,
        tier: str = "backup",
        probes_per_hour: int | None = None,
        min_interval_ms: int | None = None,
        read_timeout_sec: float | None = None,
        headers: Mapping[str, str] | None = None,
        allowance: "Allowance | None" = None,
        circuit: "Circuit | None" = None,
    ):
        self.host = host.strip().lower()
        self.operator = (operator or self.host).strip().lower()
        if tier not in TIERS:
            raise ValueError(f"gateway tier must be one of {TIERS}; got {tier!r}")
        self.tier = tier
        self.probes_per_hour = probes_per_hour
        self.min_interval_ms = min_interval_ms
        self.read_timeout_sec = read_timeout_sec  # primary: its own (long) read timeout
        self.allowance = allowance
        self.circuit = circuit
        self.transport_failures = 0
        self._headers: dict[str, str] | None = dict(headers) if headers else None

    @classmethod
    def from_config(cls, entry: PublicGateway, *, environ: Mapping[str, str] | None = None) -> "Gateway":
        """Build the run-time object; resolve ``auth_header_env`` once.

        A configured-but-missing/empty variable is a start-up error, not a
        silent 401 storm later.
        """
        environ = os.environ if environ is None else environ
        headers = None
        if entry.auth_header_env:
            value = (environ.get(entry.auth_header_env) or "").strip()
            if not value:
                raise ValueError(
                    f"census.public_gateways: {entry.host} needs the {entry.auth_header_name} value in "
                    f"${entry.auth_header_env}, which is unset or empty"
                )
            headers = {entry.auth_header_name: value}
        allowance = None
        if entry.tier == "primary":
            allowance = Allowance(
                monthly_requests=entry.monthly_requests or 0,
                monthly_egress_bytes=entry.monthly_egress_bytes or 0,
                billing_day=entry.billing_day,
            )
        return cls(
            entry.host, entry.operator, tier=entry.tier, probes_per_hour=entry.probes_per_hour,
            min_interval_ms=entry.min_interval_ms, read_timeout_sec=entry.read_timeout_sec,
            headers=headers, allowance=allowance,
        )

    @classmethod
    def wrap(cls, obj) -> "Gateway":
        """``Gateway`` as-is, a ``config.PublicGateway`` via ``from_config``."""
        if isinstance(obj, Gateway):
            return obj
        if isinstance(obj, PublicGateway):
            return cls.from_config(obj)
        raise TypeError(f"not a gateway: {obj!r}")

    @property
    def authenticated(self) -> bool:
        return self._headers is not None

    @property
    def is_primary(self) -> bool:
        return self.tier == "primary"

    def url_for(self, ipfs_ref: str) -> str | None:
        """``https://<host>/ipfs/<cid>[/path]`` for a ``<cid>[/path]`` reference."""
        from checks import ipfs_gateway_url  # local import: checks does not import this module

        return ipfs_gateway_url(f"ipfs://{ipfs_ref}", self.host)

    def headers_for(self, url: str) -> dict[str, str] | None:
        """This gateway's extra headers for ``url``: only for its own host
        AND only over https -- a same-host redirect to http:// would carry
        the credential in cleartext."""
        if self._headers is None or _host_of(url) != self.host:
            return None
        try:
            if urlparse(url).scheme.lower() != "https":
                return None
        except ValueError:
            return None
        return dict(self._headers)

    def __repr__(self) -> str:  # never the credential
        auth = " auth" if self._headers else ""
        return f"Gateway({self.host} op={self.operator} {self.tier}{auth})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Gateway) and other.host == self.host

    def __hash__(self) -> int:
        return hash(self.host)


@dataclass
class Circuit:
    """A cooldown ladder: ``open()`` starts (or, while already open,
    doubles) a cooldown from ``base`` up to ``max``; ``is_open(now)`` says
    whether requests must stay away; ``close()`` ends it.

    Used per public-gateway operator (base 15 s, max 10 min, opened by a
    429, closed by a successful release probe) and, from the tiered pool
    on, per dedicated gateway (base 5 min, max 60 min, opened by a
    gateway-level refusal, ``Retry-After`` honoured via ``at_least``).
    """

    base: float
    max: float
    until: float | None = None
    length: float | None = None
    opened: int = field(default=0)

    def __post_init__(self):
        self.base = max(0.0, self.base)
        self.max = max(self.base, self.max)

    def is_open(self, now: float) -> bool:
        return self.until is not None and self.until > now

    def awaiting_release(self, now: float) -> bool:
        """Cooldown elapsed but nobody closed it yet (a release probe is
        pending)."""
        return self.until is not None and self.until <= now

    def remaining(self, now: float) -> float:
        return max(0.0, (self.until or now) - now)

    def open(self, now: float, *, floor: float = 0.0, at_least: float | None = None) -> float:
        """Start or extend the cooldown; returns its new length.

        ``floor``: never shorter than this (a failed release probe costs at
        least a second even with a zero base). ``at_least``: the server's
        own ``Retry-After``; the ladder never undercuts it.
        """
        cur = self.length
        new = self.base if cur is None else min(cur * 2, self.max)
        new = max(new, min(floor, self.max), 0.0)
        if at_least is not None:
            new = max(new, at_least)
        self.length = new
        self.until = now + new
        self.opened += 1
        return new

    def close(self) -> None:
        self.until = None
        self.length = None


# -- primary tier: monthly allowance + persistence --


def billing_period(now: datetime, billing_day: int) -> str:
    """ISO date of the current billing period's first day (UTC). The period
    starts on ``billing_day`` of the month; before that day it is the
    previous month's."""
    d = now.astimezone(timezone.utc).date()
    day = max(1, min(28, billing_day))
    if d.day >= day:
        return date(d.year, d.month, day).isoformat()
    y, m = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
    return date(y, m, day).isoformat()


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f}MB" if n < 1e9 else f"{n / 1e9:.2f}GB"


@dataclass
class Allowance:
    """A dedicated gateway's monthly quota, accounted by the census itself.

    Exhaustion is PREDICTED: the gateway is unavailable once either counter
    reaches ``margin`` x its limit, so the census finishes on the backups
    instead of discovering a hard refusal. Counters roll over when the
    billing period changes. A limit of 0 means unmetered for that counter.
    """

    monthly_requests: int
    monthly_egress_bytes: int
    billing_day: int = 1
    margin: float = 0.85
    period: str = ""
    requests: int = 0
    egress_bytes: int = 0

    def roll(self, now: datetime) -> bool:
        """Reset the counters if the billing period changed; True if it did."""
        period = billing_period(now, self.billing_day)
        if period != self.period:
            self.period, self.requests, self.egress_bytes = period, 0, 0
            return True
        return False

    def charge(self, requests: int, egress_bytes: int) -> None:
        self.requests += max(0, requests)
        self.egress_bytes += max(0, egress_bytes)

    def exhausted(self) -> str:
        """``""`` while usable, else which counter tripped the margin."""
        if self.monthly_requests and self.requests >= self.margin * self.monthly_requests:
            return "requests"
        if self.monthly_egress_bytes and self.egress_bytes >= self.margin * self.monthly_egress_bytes:
            return "egress"
        return ""

    def describe(self) -> str:
        req = f"{self.requests:,}/{int(self.margin * self.monthly_requests):,} req" if self.monthly_requests else f"{self.requests:,} req"
        eg = f"{_mb(self.egress_bytes)}/{_mb(int(self.margin * self.monthly_egress_bytes))}" if self.monthly_egress_bytes else _mb(self.egress_bytes)
        return f"{req} {eg}"

    def to_dict(self) -> dict[str, Any]:
        return {"period": self.period, "billing_day": self.billing_day,
                "requests": self.requests, "egress_bytes": self.egress_bytes}

    def load(self, d: Mapping[str, Any]) -> None:
        """Adopt persisted counters (same billing day only; a changed
        billing day starts fresh)."""
        if d.get("billing_day") == self.billing_day and isinstance(d.get("period"), str):
            self.period = d["period"]
            self.requests = int(d.get("requests") or 0)
            self.egress_bytes = int(d.get("egress_bytes") or 0)


class UsageStore:
    """``census_gateway_usage.json``: per-host allowance counters and the
    primary circuit state, written atomically (tmp + fsync + rename, mode
    0600). One file per state dir; the census on prod-02 is its only
    writer today (plan section 4)."""

    def __init__(self, path: Path | None):
        self.path = path
        self.recorded_on = socket.gethostname()

    def load(self) -> dict[str, Any]:
        """``{"hosts": {...}, "operators": {...}}`` (empty dicts when absent)."""
        empty: dict[str, Any] = {"hosts": {}, "operators": {}}
        if self.path is None or not self.path.exists():
            return empty
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("census: gateway usage file %s unreadable (%s); starting from zero", self.path, e)
            return empty
        if not isinstance(data, dict):
            return empty
        origin = data.get("recorded_on")
        if origin and origin != self.recorded_on:
            # In a container the hostname is the container id, so this differs
            # on every `docker compose run`; the counters belong to the host's
            # egress IP and are kept. Informational only.
            log.info("census: gateway usage file was recorded on %s, this is %s; counters kept",
                     origin, self.recorded_on)
        hosts = data.get("hosts")
        operators = data.get("operators")
        return {"hosts": hosts if isinstance(hosts, dict) else {},
                "operators": operators if isinstance(operators, dict) else {}}

    def save(self, hosts: Mapping[str, Any], operators: Mapping[str, Any] | None = None) -> None:
        if self.path is None:
            return
        payload = {"recorded_on": self.recorded_on,
                   "written_at": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "hosts": dict(hosts), "operators": dict(operators or {})}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            tmp = None
            os.chmod(self.path, 0o600)
        finally:
            if tmp is not None and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
