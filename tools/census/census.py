"""Full-universe token census.

  python3 census.py [--config config.yaml] [--resume] [--verbose]

Measurement, not remediation: the census walks EVERY token (every
edition), classifies each metadata/media resource's hosting, measures
every CID-bearing resource ONCE per CID (our own gateway, one public
gateway Feral File does not operate, and delegated routing -- who provides
the CID -- folded into a per-file verdict), health-checks CDN/other URLs
once, and writes one CSV row per (token, resource) plus
``census_summary.md`` next to the CSV.

Pacing is per-host, not global: a small worker pool plus
``HostRateLimiter`` (minimum interval between consecutive requests to the
SAME host, metadata endpoints included). ``HostBudgets`` semaphores are
still passed to the check primitives but are effectively inert at census
worker counts -- the rate limiter is the real control.

Interruption safety: rows are flushed per token; a checkpoint (atomic
tmp+fsync+rename) records which tokens' rows are on disk. Resume first
COMPACTS the CSV -- header passed through unconditionally, data rows kept
only if their identity is in the checkpoint's completed set -- so a kill
between checkpoints can never produce duplicate rows. Identity is the
4-part census key (chain/contract/token_id lowercased + exhibition_id
verbatim); ONE shared key function builds both the checkpoint entries and
the compaction comparison keys.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import requests

import checks
from gateways import Circuit, Gateway, UsageStore
import config as config_module
import discovery
from checks import _host_of
from config import Config, gateway_slug


log = logging.getLogger(__name__)


class CensusCheckpointError(Exception):
    """Checkpoint/CSV pairing is unusable for a safe resume.

    Raised on missing/corrupt checkpoint, missing CSV, or a CSV header that
    does not match the configured gateway columns. Resume refuses to guess:
    silently rescanning into a mismatched CSV risks duplicate or lost rows.
    """


# -- CSV schema --

_COLUMNS_PRE = (
    "chain",
    "contract",
    "token_id",
    "exhibition",
    "resource",
    "url",
    "hosting",
    "host_or_gateway",
    "cid",
)
_COLUMNS_POST = ("http_status", "content_type", "detail")


# Measurement columns (between the shared prefix and suffix). They follow
# the "ours" column, named from census.own_gateways[0] via ``gateway_slug``
# so the CSV cannot silently disagree with the config. Consumers
# (feral-file/status build.py) detect this shape -- schema 2 -- by the
# presence of ``verdict``; the pre-2026-09 schema 1 (one ``<gateway>_ok``
# column per probed gateway, no verdict) is no longer produced, and
# ``compact_csv`` refuses to resume into one.
_V2_MEASURE_COLUMNS = (
    "public_fetch",
    "providers_total",
    "providers_ff",
    "providers_nonff",
    "provider_ids",
    "verdict",
)


def csv_header_v2(own_gateway: str) -> list[str]:
    """CSV header: one "ours" column + public fetch + providers + verdict."""
    return (
        list(_COLUMNS_PRE)
        + [f"{gateway_slug(own_gateway)}_ok"]
        + list(_V2_MEASURE_COLUMNS)
        + list(_COLUMNS_POST)
    )


# -- verdicts --

VERDICTS = ("redundant", "independent", "ff_only", "unreachable", "unmeasured")

# Worst-first, for consumers rolling files up to a work: a known
# unreachable/ff_only file outranks an unmeasured one (the finding is real,
# the unmeasured file can only make it worse), and unmeasured outranks any
# positive claim (a rate limit must never become a permanence claim).
VERDICT_SEVERITY = {
    "unreachable": 0,
    "ff_only": 1,
    "unmeasured": 2,
    "independent": 3,
    "redundant": 4,
}


def verdict(ours: str, public: str, providers: checks.ProviderResult) -> str:
    """Per-file verdict from the three signals (plan section 2).

    ``ours``/``public``: ``ok`` | ``fail`` | ``unmeasured``.

    - ``unmeasured``: any signal ended in a rate limit / transport error;
    - ``redundant``: public fetch ok and >= 1 non-Feral-File provider --
      survives Feral File disappearing today;
    - ``independent``: public fetch ok, but every known provider is ours
      (or routing knows none): retrievable through public infrastructure,
      only known copy is ours;
    - ``ff_only``: our gateway serves it, public infrastructure cannot;
    - ``unreachable``: nobody serves it.
    """
    if "unmeasured" in (ours, public) or providers.status != "ok":
        return "unmeasured"
    if public == "ok":
        return "redundant" if providers.non_ff >= 1 else "independent"
    return "ff_only" if ours == "ok" else "unreachable"


def verdict_from_row(row: dict[str, str], own_col: str, public_status: str) -> str:
    """Re-derive a row's verdict once its public fetch is known (the deferred
    rewrite): the ours cell and the provider counts are already in the row."""
    cell = row.get(own_col, "") or ""
    if cell == "ok":
        ours = "ok"
    elif cell and (_rate_limited(cell) or _retryable_probe_failure(cell)):
        ours = "unmeasured"
    elif cell:
        ours = "fail"
    else:
        ours = "unmeasured"
    total = row.get("providers_total", "") or ""
    providers = SimpleNamespace(status="ok" if total.isdigit() else "unmeasured",
                                non_ff=int(row.get("providers_nonff") or 0))
    return verdict(ours, "unmeasured" if public_status == "deferred" else public_status, providers)


def worst_verdict(verdicts) -> str:
    """Work-level verdict = the worst of its files (VERDICT_SEVERITY order)."""
    vs = [v for v in verdicts if v in VERDICT_SEVERITY]
    return min(vs, key=VERDICT_SEVERITY.__getitem__) if vs else ""


def census_key(
    chain: str, contract: str, token_id: str, exhibition_id: str
) -> tuple[str, str, str, str]:
    """4-part token identity for checkpoint + compaction membership.

    chain/contract/token_id are lowercased; ``exhibition_id`` is verbatim. The
    CSV keeps checksummed mixed-case addresses in its cells -- BOTH sides of every
    membership test must go through this one function.
    ``walk_tokens()`` yields per-exhibition, so the same on-chain token
    under two exhibitions completes independently.
    """
    return (chain.lower(), contract.lower(), token_id.lower(), exhibition_id)


# -- pacing --


class HostRateLimiter:
    """Minimum interval between consecutive requests to the same host.

    ``wait(host)`` reserves the next slot under the lock (so concurrent
    same-host callers each get a distinct slot -- no TOCTOU double-fire),
    then sleeps OUTSIDE the lock so different hosts never serialize.
    """

    def __init__(
        self,
        min_interval_ms: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        host_overrides: dict[str, int] | None = None,
    ):
        self._interval = max(0, min_interval_ms) / 1000.0
        self._base: dict[str, float] = {
            (h or "").lower(): max(0, ms) / 1000.0 for h, ms in (host_overrides or {}).items()
        }
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}
        self._clock = clock
        self._sleep = sleeper

    def interval_for(self, host: str) -> float:
        host = (host or "").lower()
        return self._base.get(host, self._interval)

    def wait(self, host: str) -> None:
        host = (host or "").lower()
        if not host:
            return
        with self._lock:
            interval = self._base.get(host, self._interval)
            if interval <= 0 and host not in self._next_allowed:
                return
            now = self._clock()
            slot = max(now, self._next_allowed.get(host, now))
            self._next_allowed[host] = slot + interval
        delay = slot - now
        if delay > 0:
            self._sleep(delay)

    def pause(self, host: str, seconds: float) -> None:
        """A host shed load (HTTP 429): push its next slot out by ``seconds``.
        The spacing itself never changes -- a host's interval is its
        configured minimum (the adaptive doubling/halving of PR #52 was
        retired with plan section 12.3)."""
        host = (host or "").lower()
        if not host:
            return
        with self._lock:
            now = self._clock()
            self._next_allowed[host] = max(now, self._next_allowed.get(host, now)) + max(0.0, seconds)


class SingleFlightCache:
    """Per-key single-flight memoization for probe results.

    Editions in a series share URLs/CIDs; the first caller computes, and
    concurrent or later callers for the same key reuse the result without
    issuing another probe. Exceptions are stored on the Future so waiters
    re-raise (the census call sites convert them to fail-soft row details;
    nobody hangs).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._futures: dict[Any, Future] = {}
        self.hits = 0

    def get_or_compute(self, key: Any, compute: Callable[[], Any]) -> Any:
        with self._lock:
            fut = self._futures.get(key)
            if fut is None:
                fut = Future()
                self._futures[key] = fut
                is_owner = True
            else:
                is_owner = False
                self.hits += 1
        if not is_owner:
            return fut.result()
        try:
            result = compute()
        except BaseException as e:
            fut.set_exception(e)
            raise
        fut.set_result(result)
        return result


class PublicGatewayPool:
    """Rotation, per-operator cooldown and a per-operator probe budget for
    the public fetch.

    ``pick(exclude_operators, exclude_hosts)`` returns the next gateway in
    round-robin order whose operator is (a) not excluded (nor its host), (b) not cooling down, and
    (c) still within its hourly quota -- and charges one request.

    The quota model (plan section 7) is the sliding-window approximation
    Cloudflare enforces over fixed clock hours: with L the operator's cap
    per clock hour (``probes_per_hour``, or the entry's own), ``prev`` the
    previous clock hour's request count and ``cur`` this hour's, a request
    is admitted iff ``prev * (1 - t/3600) + cur < share * L`` (t = seconds
    into the hour, ``share`` = ``window_share``). A 429 lowers L to the
    estimate at that moment (never below 20% of the configured value, never
    raised again automatically). Requests are counted per HTTP request,
    redirect hops included (``backup_answered``); the counts persist across
    runs through ``UsageStore`` so an inherited hour's debt is drained
    before the first request of a resume.
    An operator that answered 429 cools down (a ``gateways.Circuit``:
    doubling per repeat, capped); when its cooldown elapses it is only
    RELEASED after ``cooldown_probe(host, ref)`` -- one request for the
    UNPROBED REAL reference the waiting worker is fetching -- reports that
    the host answered at content level again, otherwise the cooldown
    doubles again. If every eligible operator is cooling or out of
    budget, ``pick`` WAITS for the earliest one to come back rather than
    skipping the CID: a full census then cannot exceed a known quota. Only
    a COOLDOWN wait that outlasts ``max_wait_sec`` (the 429 ladder ceiling)
    leaves a CID unmeasured; a pacing slot is always waited for, and a
    budget refill whenever the pool may wait at all (``max_wait_sec`` > 0),
    each up to one clock hour per call -- the quota is the point.
    Excluded-only leftovers return ``None`` at once.

    The budget is fixed: the configured cap is the cap. (An adaptive AIMD
    budget with per-429 request-count diagnostics lived here from PR #57
    to the 2026-09 refactor; it measured the public gateways' quotas --
    plan section 1 -- and was retired once the
    answer was known, section 12.2.)

    Tier ``primary`` (dedicated gateways, plan section 3) sits in front of
    all that: ``primaries()`` lists the ones available now (circuit closed,
    allowance not reached), in config order, with no rotation and no
    per-window budget; ``primary_answered`` accounts every answer (requests
    and egress toward the monthly allowance, persisted through
    ``UsageStore``), opens the gateway's ``Circuit`` on a gateway-level
    refusal or two transport errors in a row, and closes it on the first
    content-level answer after the cooldown (half-open: the next fetch IS
    the release probe).
    """

    def __init__(
        self,
        gateways,
        *,
        cooldown_sec: float,
        cooldown_max_sec: float,
        probes_per_hour: int,
        window_share: float = 0.8,
        probe_min_gap_sec: float = 300.0,
        cooldown_probe: Callable[[str, str], Any] | None = None,  # -> bool, or (bool, requests)
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        max_wait_sec: float | None = None,
        event_sink: Callable[[dict], None] | None = None,
        spread: bool = True,
        allowance_margin: float = 0.85,
        primary_cooldown_sec: float = 300.0,
        primary_cooldown_max_sec: float = 3600.0,
        primary_read_timeout_sec: float | None = None,
        primary_transport_threshold: int = 5,
        usage: UsageStore | None = None,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(tz=timezone.utc),
    ):
        # config.PublicGateway records are wrapped (credentials resolved
        # once, here); Gateway objects are taken as they are.
        wrapped = [Gateway.wrap(g) for g in gateways]
        self._primaries: list[Gateway] = [g for g in wrapped if g.is_primary]
        self._gws: list[Gateway] = [g for g in wrapped if not g.is_primary]
        self._by_host: dict[str, Gateway] = {g.host: g for g in wrapped}
        self._wall = wall_clock
        self._usage = usage
        self._usage_dirty = 0
        self._primary_transport_threshold = max(1, primary_transport_threshold)
        for g in self._primaries:
            g.circuit = Circuit(base=primary_cooldown_sec, max=primary_cooldown_max_sec)
            if g.read_timeout_sec is None and primary_read_timeout_sec:
                g.read_timeout_sec = primary_read_timeout_sec
            if g.allowance is not None:
                g.allowance.margin = allowance_margin
                g.allowance.roll(self._wall())
        self.primary_exhausted: dict[str, str] = {}  # host -> which counter
        self._half_open: set[str] = set()  # primaries being release-probed by one worker
        self._cool_base = max(0.0, cooldown_sec)
        self._cool_max = max(self._cool_base, cooldown_max_sec)
        # One circuit per operator: the cooldown ladder a 429 opens and a
        # release probe closes.
        self._circuits: dict[str, Circuit] = {}
        self._cap = max(1, probes_per_hour)
        self._share = min(1.0, max(0.01, window_share))
        self._probe_gap = max(0.0, probe_min_gap_sec)
        # Per-operator cap override: the quota is shared by every host of an
        # operator, so the smallest explicit value among its hosts wins;
        # operators without one use the default.
        self._cap_by_op: dict[str, int] = {}
        for g in self._gws:
            if g.probes_per_hour is not None:
                cur = self._cap_by_op.get(g.operator)
                self._cap_by_op[g.operator] = max(1, g.probes_per_hour if cur is None else min(cur, g.probes_per_hour))
        # Clock-hour window state per operator (wall-clock aligned).
        self._hour_start: dict[str, float] = {}
        self._cur: dict[str, int] = {}
        self._prev: dict[str, int] = {}
        self._learned: dict[str, int] = {}  # L lowered by a 429, per operator
        self._last_probe_at: dict[str, float] = {}
        self._events = event_sink
        # Spread the window's budget evenly instead of letting it burn in the
        # first two minutes and idling for eight (prod-02 2026-09-09): one
        # probe per operator every window/cap seconds.
        self._spread = spread
        self._last_charge: dict[str, float] = {}
        self.paced_sec = 0.0  # time slept on pacing (not on 429 / budget)
        self._probe = cooldown_probe
        self._clock = clock
        self._sleep = sleeper
        self._max_wait = self._cool_max if max_wait_sec is None else max_wait_sec
        self._lock = threading.Lock()
        self._rr = 0
        self._probing: set[str] = set()
        # Counters for the summary.
        self.rate_limited = 0
        self.cooldowns_released = 0
        self.cooldowns_extended = 0
        self.rate_limited_probe_failures = 0
        self.waited_sec = 0.0
        self.picks_by_host: Counter = Counter()
        self.ok_by_host: Counter = Counter()
        self._load_usage()  # last: runs before the pool is shared, so no lock is taken

    def operators(self) -> set[str]:
        return {g.operator for g in self._gws}

    def gateway_for(self, host: str) -> Gateway | None:
        return self._by_host.get((host or "").lower())

    def _circuit(self, op: str) -> Circuit:
        c = self._circuits.get(op)
        if c is None:
            c = self._circuits[op] = Circuit(base=self._cool_base, max=self._cool_max)
        return c

    # -- primary tier --

    @property
    def has_primaries(self) -> bool:
        return bool(self._primaries)

    def backup_hosts(self) -> set[str]:
        return {g.host for g in self._gws}

    def primaries(self) -> list[Gateway]:
        """Dedicated gateways usable right now, in config order: circuit not
        open (an elapsed cooldown counts as usable -- the next fetch is the
        release probe) and allowance not reached."""
        out = []
        now = self._clock()
        with self._lock:
            wall = self._wall()
            for g in self._primaries:
                if g.circuit is not None and g.circuit.is_open(now):
                    continue
                if g.allowance is not None:
                    if g.allowance.roll(wall):
                        self.primary_exhausted.pop(g.host, None)
                    if g.allowance.exhausted():
                        continue
                if g.circuit is not None and g.circuit.awaiting_release(now):
                    # Half-open: ONE worker's fetch is the release probe; the
                    # others stay on the backups until it has answered, so a
                    # gateway still refusing is not hit by every worker at
                    # once (and the ladder not doubled N times).
                    if g.host in self._half_open:
                        continue
                    self._half_open.add(g.host)
                out.append(g)
        return out

    def wait_for_primary(self) -> bool:
        """Sleep until a primary can be tried again: the earliest circuit
        closing (its remaining cooldown, at most the ladder ceiling), or a
        short poll while another worker holds the half-open probe. False
        when no primary will come back on its own (none configured, or
        every one exhausted for the month)."""
        with self._lock:
            now = self._clock()
            earliest: float | None = None
            for g in self._primaries:
                if g.allowance is not None and g.allowance.exhausted():
                    continue
                if g.circuit is not None and g.circuit.is_open(now):
                    until = g.circuit.until or now
                elif g.host in self._half_open:
                    until = now + self._PROBE_POLL_SEC
                else:
                    return False  # usable right now: the pass already asked it; nothing to wait for
                earliest = until if earliest is None else min(earliest, until)
            if earliest is None:
                return False
            delay = max(0.0, earliest - now)
            self.waited_sec += delay
        if delay > 0:
            self._sleep(delay)
        return True

    def primary_cooling(self) -> list[str]:
        """Primaries that will come back on their own (circuit open, or a
        half-open probe held by another worker) -- the reason a fetch may
        be deferred rather than sent to the backups."""
        now = self._clock()
        with self._lock:
            return [g.host for g in self._primaries
                    if not (g.allowance is not None and g.allowance.exhausted())
                    and ((g.circuit is not None and g.circuit.is_open(now)) or g.host in self._half_open)]

    def any_primary_usable(self) -> bool:
        """Non-mutating: is some primary usable right now (does not take the
        half-open slot)?"""
        now = self._clock()
        with self._lock:
            return any(
                not (g.allowance is not None and g.allowance.exhausted())
                and not (g.circuit is not None and g.circuit.is_open(now))
                and g.host not in self._half_open
                for g in self._primaries
            )

    def primary_abandoned(self, gw: Gateway) -> None:
        """The worker holding a half-open probe died before answering."""
        with self._lock:
            self._half_open.discard(gw.host)

    def primary_answered(self, gw: Gateway, answer) -> None:
        """Account one primary probe: allowance (requests + egress), the
        circuit (refusal opens it; two transport errors in a row open it;
        a content-level answer after the cooldown closes it), persistence.
        ``answer`` is a ``checks.ProbeAnswer``."""
        ev = None
        ev2 = None
        with self._lock:
            now = self._clock()
            self._half_open.discard(gw.host)
            circuit = gw.circuit if gw.circuit is not None else Circuit(base=0.0, max=0.0)
            was_awaiting = circuit.awaiting_release(now)
            if gw.allowance is not None:
                gw.allowance.charge(answer.requests, answer.egress_bytes)
                what = gw.allowance.exhausted()
                if what and gw.host not in self.primary_exhausted:
                    self.primary_exhausted[gw.host] = what
                    ev2 = self._event("primary_exhausted", gw.operator, host=gw.host, counter=what,
                                      usage=gw.allowance.describe())
            if answer.kind == "gateway_refusal":
                gw.transport_failures = 0
                length = circuit.open(now, at_least=answer.retry_after)
                ev = self._event("primary_circuit_open", gw.operator, host=gw.host,
                                 status=answer.status, reason=answer.reason,
                                 retry_after_s=answer.retry_after, cooldown_s=round(length))
            elif answer.kind == "inconclusive":
                gw.transport_failures += 1
                if gw.transport_failures >= self._primary_transport_threshold:
                    gw.transport_failures = 0
                    length = circuit.open(now)
                    ev = self._event("primary_circuit_open", gw.operator, host=gw.host,
                                     status=answer.status, reason=answer.reason, cooldown_s=round(length))
            else:  # ok / content_failure: the gateway is answering
                gw.transport_failures = 0
                if was_awaiting:
                    circuit.close()
                    ev = self._event("primary_circuit_close", gw.operator, host=gw.host)
            self._usage_dirty += 1
        self._send(ev2)
        self._send(ev)
        self._maybe_flush()

    def note_second_opinion(self, primary: Gateway, answer, backup: Gateway | None, answer2) -> None:
        self._send(self._event(
            "primary_second_opinion", primary.operator, host=primary.host,
            primary_reason=answer.reason,
            backup=backup.host if backup is not None else None,
            backup_reason=answer2.reason if answer2 is not None else None,
            backup_kind=answer2.kind if answer2 is not None else "unavailable",
        ))

    def _load_usage(self) -> None:
        if self._usage is None:
            return
        data = self._usage.load()
        hosts = data["hosts"]
        now = self._clock()
        wall = self._wall()
        wall_ts = wall.timestamp()
        for op, d in data["operators"].items():
            if op not in self.operators() or not isinstance(d, dict):
                continue
            start = float(d.get("hour_start") or 0.0)
            this_start = wall_ts - (wall_ts % self._W)
            # The hour's real debt is kept whatever the config says; only the
            # learned cap is tied to the configured value (and expires after a
            # day: the operator's quota may have changed since).
            same_config = d.get("config_cap") == self.cap_for(op)
            recent = start >= this_start - 24 * self._W
            if start == this_start:
                self._hour_start[op] = start
                self._cur[op] = int(d.get("cur") or 0)
                self._prev[op] = int(d.get("prev") or 0)
            elif start == this_start - self._W:
                self._hour_start[op] = this_start
                self._cur[op] = 0
                self._prev[op] = int(d.get("cur") or 0)
            if same_config and recent and d.get("learned_cap") is not None:
                self._learned[op] = int(d["learned_cap"])
        for g in self._primaries:
            d = hosts.get(g.host)
            if not isinstance(d, dict):
                continue
            if g.allowance is not None:
                g.allowance.load(d)
                g.allowance.roll(wall)
                what = g.allowance.exhausted()
                if what:
                    self.primary_exhausted[g.host] = what
            circ = d.get("circuit")
            if isinstance(circ, dict) and g.circuit is not None:
                remaining = float(circ.get("open_for_s") or 0.0) - (wall.timestamp() - float(circ.get("opened_at_epoch") or 0.0))
                if remaining > 0:
                    # Exactly what the file recorded: the remaining time and
                    # the ladder position (never below base, so a truncated
                    # file cannot leave a zero-length breaker).
                    g.circuit.until = now + remaining
                    g.circuit.length = max(g.circuit.base, float(circ.get("length_s") or 0.0))

    def flush_usage(self) -> None:
        """Write the primary counters + circuit state and the backups'
        per-hour counts (every 100 requests, and at the end of a run)."""
        if self._usage is None:
            return
        with self._lock:
            now = self._clock()
            wall = self._wall()
            wall_ts = wall.timestamp()
            operators: dict[str, dict] = {}
            for op in self.operators():
                self._roll_locked(op, wall_ts)
                operators[op] = {"hour_start": self._hour_start[op], "cur": self._cur[op], "prev": self._prev[op],
                                 "learned_cap": self._learned.get(op), "config_cap": self.cap_for(op)}
            hosts: dict[str, dict] = {}
            for g in self._primaries:
                d: dict = {}
                if g.allowance is not None:
                    d.update(g.allowance.to_dict())
                if g.circuit is not None and g.circuit.until is not None:
                    d["circuit"] = {
                        "opened_at_epoch": wall.timestamp(),
                        "open_for_s": g.circuit.remaining(now),
                        "length_s": g.circuit.length,
                    }
                hosts[g.host] = d
        try:
            self._usage.save(hosts, operators)
        except OSError as e:
            log.warning("census: could not write gateway usage file: %s", e)

    def primary_report(self) -> list[str]:
        """One summary line per primary: usage against the allowance and
        the circuit state."""
        now = self._clock()
        lines = []
        with self._lock:
            for g in self._primaries:
                usage = g.allowance.describe() if g.allowance is not None else "unmetered"
                state = "ok"
                if g.host in self.primary_exhausted:
                    state = f"exhausted ({self.primary_exhausted[g.host]})"
                elif g.circuit is not None and g.circuit.is_open(now):
                    state = f"circuit-open {g.circuit.remaining(now) / 60:.0f}m"
                lines.append(f"{g.operator} ({g.host}): {state} {usage}")
        return lines

    _W = 3600.0  # the clock-hour window

    def cap_for(self, op: str) -> int:
        """Configured cap L per clock hour for an operator (explicit per-host
        value, else the pool default)."""
        return self._cap_by_op.get(op, self._cap)

    def effective_cap(self, op: str) -> int:
        """What the pool admits per hour: ``share`` x min(configured L,
        L learned from a 429)."""
        L = self.cap_for(op)
        learned = self._learned.get(op)
        if learned is not None:
            L = min(L, learned)
        return max(1, int(self._share * L))

    def _wall_ts(self) -> float:
        return self._wall().timestamp()

    def _roll_locked(self, op: str, wall_ts: float) -> float:
        """Align ``op``'s counters to the clock hour containing ``wall_ts``;
        returns the seconds into that hour."""
        start = wall_ts - (wall_ts % self._W)
        had = self._hour_start.get(op)
        if had is None:
            self._hour_start[op] = start
            self._cur.setdefault(op, 0)
            self._prev.setdefault(op, 0)
        elif start > had:
            self._prev[op] = self._cur.get(op, 0) if start - had < 2 * self._W else 0
            self._cur[op] = 0
            self._hour_start[op] = start
        elif start < had:
            # The wall clock stepped backwards (NTP): keep the counters of
            # the hour we were in; never re-open a spent hour.
            return 0.0
        return wall_ts - start

    def _estimate_locked(self, op: str, t: float) -> float:
        return self._prev.get(op, 0) * (1.0 - t / self._W) + self._cur.get(op, 0)

    def _event(self, kind: str, op: str, **fields) -> dict | None:
        """Build an event (under the lock when counts need it); the caller
        sends it with _send AFTER releasing the lock so file I/O never
        blocks other workers or the heartbeat."""
        if self._events is None:
            return None
        ev = {
            "t": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "event": kind,
            "operator": op,
        }
        ev.update(fields)
        return ev

    def _send(self, ev: dict | None) -> None:
        if ev is None or self._events is None:
            return
        try:
            self._events(ev)
        except Exception:  # never let bookkeeping break a probe
            log.debug("pool event sink failed", exc_info=True)

    def _used_locked(self, op: str, wall_ts: float) -> int:
        """Requests charged to ``op`` in the current clock hour."""
        self._roll_locked(op, wall_ts)
        return self._cur.get(op, 0)

    def _budget_ok(self, op: str, now: float, wall_ts: float) -> tuple[bool, float | None, str]:
        """``(admitted, when to retry, why)`` for one more request; ``why``
        is ``"budget"`` (the hour is spent) or ``"pace"`` (the next spread
        slot) -- both are waited for regardless of the cooldown deadline."""
        t = self._roll_locked(op, wall_ts)
        limit = self.effective_cap(op)
        prev, cur = self._prev.get(op, 0), self._cur.get(op, 0)
        if self._estimate_locked(op, t) >= limit:
            if cur >= limit or prev <= 0:
                # This hour is spent: after the boundary the estimate is
                # cur * (1 - t'/W), below the limit once t' > W (1 - limit/cur).
                t2 = self._W * (1.0 - limit / cur) if cur > 0 else 0.0
                delay = (self._W - t) + t2
            else:
                # prev * (1 - t'/W) + cur < limit  <=>  t' > W (1 - (limit - cur)/prev)
                t_star = self._W * (1.0 - (limit - cur) / prev)
                delay = max(0.0, t_star - t)
            return False, now + delay + 1e-3, "budget"
        slot = self._pace_slot(op)
        if slot is not None and now < slot:
            return False, slot, "pace"
        return True, None, ""

    def _pace_slot(self, op: str) -> float | None:
        """Earliest time the next paced probe may go out, or None."""
        if not self._spread or op not in self._last_charge:
            return None
        return self._last_charge[op] + self._W / max(1, self.effective_cap(op))

    def _charge_locked(self, op: str, now: float, wall_ts: float, *, n: int = 1, pace: bool = True) -> None:
        self._roll_locked(op, wall_ts)
        self._cur[op] = self._cur.get(op, 0) + n
        self._usage_dirty += n
        if pace:
            self._last_charge[op] = now

    def backup_answered(self, gw: Gateway, answer) -> None:
        """A backup probe cost ``answer.requests`` HTTP requests (redirect
        hops included); ``pick`` charged one, charge the rest."""
        extra = max(0, int(getattr(answer, "requests", 1)) - 1)
        if extra:
            with self._lock:
                self._charge_locked(gw.operator, self._clock(), self._wall_ts(), n=extra, pace=False)
        self._maybe_flush()

    def _maybe_flush(self) -> None:
        with self._lock:
            due = self._usage_dirty >= 100
            if due:
                self._usage_dirty = 0
        if due:
            self.flush_usage()

    def pick(self, exclude_operators=(), exclude_hosts=(), probe_ref: str = "", wait: bool = True) -> Gateway | None:
        """Next eligible BACKUP gateway (see the class docstring).
        ``probe_ref`` is the reference the caller is about to fetch: a cooled
        operator whose cooldown has elapsed is release-probed with it.
        ``wait=False`` (a primary's second opinion): never sleep -- not for a
        cooldown, not for a budget refill, not for pacing; ``None`` at once
        when nothing is eligible right now."""
        exclude = set(exclude_operators)
        exclude_hosts = set(exclude_hosts)
        deadline = self._clock() + (self._max_wait if wait else 0.0)
        # Operators whose release probe failed during this call are left
        # alone until their new cooldown ends (never re-probed in a tight
        # loop, even with a zero cooldown ceiling) -- but they still count
        # as "back later", so the call waits for them instead of dropping
        # them (prod-02 2026-09-09 03:00: four workers each waited out the
        # other operator's cooldown while nobody re-probed shipyard).
        failed_probe: dict[str, float] = {}
        paced_this_call = 0.0  # budget/pacing waits are deadline-exempt up to one hour per call
        while True:
            to_probe: Gateway | None = None
            earliest: float | None = None
            earliest_is_pace = False   # a spread slot: accounted as pacing
            earliest_is_quota = False  # a spent hour or a spread slot: never a reason to drop the CID
            probing_seen = False
            chosen: Gateway | None = None
            with self._lock:
                now = self._clock()
                wall_ts = self._wall_ts()
                n = len(self._gws)
                for i in range(n):
                    gw = self._gws[(self._rr + i) % n]
                    op = gw.operator
                    if op in exclude or gw.host in exclude_hosts:
                        continue
                    retry_at = failed_probe.get(op)
                    if retry_at is not None:
                        if now < retry_at:
                            if earliest is None or retry_at < earliest:
                                earliest, earliest_is_pace, earliest_is_quota = retry_at, False, False
                            continue
                        del failed_probe[op]
                    if op in self._probing:
                        probing_seen = True  # another worker is verifying it: worth a short wait
                        continue
                    circuit = self._circuits.get(op)
                    if circuit is not None and circuit.until is not None:
                        if circuit.is_open(now):
                            if earliest is None or circuit.until < earliest:
                                earliest, earliest_is_pace, earliest_is_quota = circuit.until, False, False
                            continue
                        if self._probe is not None:
                            last = self._last_probe_at.get(op)
                            if last is not None and now - last < self._probe_gap:
                                # At most one release probe per gap.
                                gap_until = last + self._probe_gap
                                if earliest is None or gap_until < earliest:
                                    earliest, earliest_is_pace, earliest_is_quota = gap_until, False, False
                                continue
                            # The release probe is a public request too:
                            # it is charged to the operator's quota.
                            self._probing.add(op)
                            self._last_probe_at[op] = now
                            self._charge_locked(op, now, wall_ts, pace=False)
                            to_probe = gw
                            break
                        # No probe configured: time alone releases.
                        circuit.close()
                    ok, refill, why = self._budget_ok(op, now, wall_ts)
                    if not ok:
                        if earliest is None or refill < earliest:
                            earliest, earliest_is_pace, earliest_is_quota = refill, why == "pace", True
                        continue
                    self._charge_locked(op, now, wall_ts)
                    self._rr = (self._rr + i + 1) % n
                    self.picks_by_host[gw.host] += 1
                    chosen = gw
                    break
            if chosen is not None:
                self._maybe_flush()
                return chosen
            if to_probe is not None:
                released = False
                probe_requests = 1
                try:
                    res = self._probe(to_probe.host, probe_ref)
                    if isinstance(res, tuple):
                        released, probe_requests = bool(res[0]), max(1, int(res[1]))
                    else:
                        released = bool(res)
                finally:
                    with self._lock:
                        op_ = to_probe.operator
                        self._probing.discard(op_)
                        if probe_requests > 1:  # redirect hops of the probe (dweb.link 301s)
                            self._charge_locked(op_, self._clock(), self._wall_ts(), n=probe_requests - 1, pace=False)
                        if released:
                            self._circuit(op_).close()
                            self.cooldowns_released += 1
                            ev = self._event("cooldown_release", op_, host=to_probe.host)
                        else:
                            # Never re-probe in a tight loop: a failed probe
                            # costs at least a second of cooldown even when
                            # the configured base is 0.
                            length = self._circuit(op_).open(self._clock(), floor=1.0)
                            self.cooldowns_extended += 1
                            self.rate_limited_probe_failures += 1
                            ev = self._event("cooldown_extended", op_, host=to_probe.host,
                                             cooldown_s=round(length))
                    self._send(ev)
                if not released:
                    with self._lock:
                        until = self._circuit(to_probe.operator).until
                        if until is None:
                            until = self._clock()
                    failed_probe[to_probe.operator] = max(until, self._clock() + self._PROBE_POLL_SEC)
                continue
            if earliest is None and not probing_seen:
                return None  # nothing eligible now or later (all excluded)
            now = self._clock()
            if earliest is None or earliest > now + self._PROBE_POLL_SEC and probing_seen:
                earliest = now + self._PROBE_POLL_SEC  # poll for the probe outcome
                earliest_is_pace = earliest_is_quota = False
            # A quota wait (a spread slot, or the hour being spent) is the
            # design working, never a reason to give the CID up, whatever the
            # 429 cooldown ceiling (``max_wait_sec``, sized for the ladder, is
            # far below an hour) -- but under contention a worker can lose the
            # slot race repeatedly, so the exemption stops after one hour of
            # such waiting per call.
            pace_exempt = (wait and paced_this_call < self._W
                           and (earliest_is_pace or (earliest_is_quota and self._max_wait > 0)))
            if earliest > deadline and not pace_exempt:
                return None
            delay = max(0.0, earliest - now)
            with self._lock:
                if earliest_is_pace:
                    self.paced_sec += delay  # deliberate spacing, not throttling
                else:
                    self.waited_sec += delay
                if earliest_is_quota:
                    paced_this_call += delay
            self._sleep(delay)

    _PROBE_POLL_SEC = 0.5

    def _extend_locked(self, op: str, *, floor: float = 0.0) -> float:
        return self._circuit(op).open(self._clock(), floor=floor)

    def mark_rate_limited(self, host: str, retry_after: float | None = None) -> None:
        """A host answered 429: open its operator's circuit (doubling per
        consecutive 429 in the same episode, capped; never shorter than
        ``retry_after``) and, from the request estimate at this moment,
        learn a lower hourly cap L for the operator."""
        gw = self.gateway_for(host)
        op = gw.operator if gw is not None else host.lower()
        with self._lock:
            now = self._clock()
            self.rate_limited += 1
            # Same episode while the operator is cooling OR waiting for its
            # release probe (the circuit stays until the probe passes).
            already_cooling = self._circuit(op).until is not None
            length = self._circuit(op).open(now, at_least=retry_after)
            learned = None
            if not already_cooling:
                # Learn L from a MEASUREMENT: the estimate at the moment of the
                # 429 (a block onset at :00 gives the previous hour's total;
                # mid-hour, the sliding estimate). Below 20% of the configured
                # cap there is no measurement -- a foreign source on the same
                # IP, or a fresh block -- so nothing is learned and only the
                # cooldown (Retry-After) applies.
                t = self._roll_locked(op, self._wall_ts())
                observed = int(self._estimate_locked(op, t))
                if observed >= max(1, int(0.2 * self.cap_for(op))) and observed < self.cap_for(op) \
                        and observed < self._learned.get(op, self.cap_for(op)):
                    self._learned[op] = learned = observed
            ev = self._event("rate_limited", op, host=host.lower(),
                             already_cooling=already_cooling,
                             cooldown_s=round(length), retry_after_s=retry_after,
                             learned_cap=learned)
        self._send(ev)

    def mark_ok(self, host: str) -> None:
        with self._lock:
            self.ok_by_host[host] += 1

    def cooling(self) -> dict[str, float]:
        """Operators currently cooling down -> seconds remaining (diagnostics)."""
        with self._lock:
            now = self._clock()
            return {op: c.remaining(now) for op, c in self._circuits.items() if c.is_open(now)}

    def describe(self) -> str:
        """One-line state per operator for the progress heartbeat:
        ``shipyard=cooling 412s pinata=budget 0/150 4everland=ok 87/300``;
        with a primary tier: ``primary: filebase=ok 12,340/850,000 req
        11.2MB/870MB | backup: shipyard=paced 41/150``."""
        with self._lock:
            now = self._clock()
            parts = []
            primaries = []
            for g in self._primaries:
                if g.host in self.primary_exhausted:
                    state = f"exhausted ({self.primary_exhausted[g.host]})"
                elif g.circuit is not None and g.circuit.is_open(now):
                    state = f"circuit-open {g.circuit.remaining(now) / 60:.0f}m"
                else:
                    state = "ok"
                usage = f" {g.allowance.describe()}" if g.allowance is not None else ""
                primaries.append(f"{g.operator}={state}{usage}")
            wall_ts = self._wall_ts()
            for op in sorted({g.operator for g in self._gws}):
                circuit = self._circuits.get(op)
                t = self._roll_locked(op, wall_ts)
                used = int(round(self._estimate_locked(op, t)))  # inherited debt included
                cap = self.effective_cap(op)
                if op in self._probing:
                    parts.append(f"{op}=probing")
                elif circuit is not None and circuit.is_open(now):
                    parts.append(f"{op}=cooling {circuit.remaining(now):.0f}s")
                elif circuit is not None and circuit.awaiting_release(now) and self._probe is not None:
                    parts.append(f"{op}=awaiting-release")
                elif used >= cap:
                    parts.append(f"{op}=budget {used}/{cap}")
                elif (slot := self._pace_slot(op)) is not None and slot > now:
                    parts.append(f"{op}=paced {used}/{cap}")
                else:
                    parts.append(f"{op}=ok {used}/{cap}")
            if primaries:
                return "primary: " + " ".join(primaries) + " | backup: " + " ".join(parts)
            return " ".join(parts)


# -- checkpoint --


@dataclass
class CensusCheckpoint:
    csv_path: str
    completed: set[tuple[str, str, str, str]] = field(default_factory=set)
    started_at: str = ""

    def save_atomic(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "csv_path": self.csv_path,
            "completed": sorted(list(k) for k in self.completed),
            "started_at": self.started_at,
        }
        fd, tmp_path = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
            os.chmod(path, 0o600)
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @classmethod
    def load(cls, path: Path) -> "CensusCheckpoint":
        if not path.exists():
            raise CensusCheckpointError(
                f"no census checkpoint at {path}; cannot resume. "
                "Run --census (without --census-resume) to start fresh."
            )
        try:
            with path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (json.JSONDecodeError, OSError) as e:
            raise CensusCheckpointError(f"census checkpoint unreadable: {e}") from e
        if not isinstance(raw, dict) or not isinstance(raw.get("csv_path"), str):
            raise CensusCheckpointError("census checkpoint has the wrong shape")
        completed_raw = raw.get("completed")
        if not isinstance(completed_raw, list):
            raise CensusCheckpointError("census checkpoint 'completed' must be a list")
        completed: set[tuple[str, str, str, str]] = set()
        for entry in completed_raw:
            if not isinstance(entry, list) or len(entry) != 4:
                raise CensusCheckpointError(
                    f"census checkpoint entry has the wrong shape: {entry!r}"
                )
            completed.add(tuple(str(x) for x in entry))
        return cls(
            csv_path=raw["csv_path"],
            completed=completed,
            started_at=str(raw.get("started_at") or ""),
        )


def compact_csv(
    csv_path: Path,
    completed: set[tuple[str, str, str, str]],
    header: list[str],
) -> int:
    """Rewrite the CSV keeping the header plus completed-token rows only.

    Called before a resume appends: rows written after the last checkpoint
    belong to tokens NOT in ``completed`` and are dropped (those tokens get
    re-scanned), which is what makes kill-anywhere resume duplicate-free.
    Short/garbled trailing rows (SIGKILL mid-flush) fail the length check
    and are dropped. Returns the number of data rows kept.
    """
    if not csv_path.exists():
        raise CensusCheckpointError(
            f"checkpoint references missing CSV {csv_path}; cannot resume"
        )
    kept = 0
    fd, tmp_path = tempfile.mkstemp(
        prefix=csv_path.name + ".", suffix=".tmp", dir=str(csv_path.parent)
    )
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as src, os.fdopen(
            fd, "w", encoding="utf-8", newline=""
        ) as dst:
            reader = csv.reader(src)
            writer = csv.writer(dst)
            try:
                existing_header = next(reader)
            except StopIteration:
                raise CensusCheckpointError(f"CSV {csv_path} is empty; cannot resume")
            if existing_header != header:
                raise CensusCheckpointError(
                    f"CSV {csv_path} header does not match the configured census "
                    "columns (own gateway / schema); the config changed since this "
                    "run started, or the CSV is a pre-2026-09 schema-1 census. "
                    "Start a fresh --census instead of resuming."
                )
            writer.writerow(header)
            for row in reader:
                if len(row) != len(header):
                    continue  # truncated/garbled trailing row
                if census_key(row[0], row[1], row[2], row[3]) in completed:
                    writer.writerow(row)
                    kept += 1
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_path, csv_path)
        tmp_path = None
        os.chmod(csv_path, 0o600)
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return kept


# -- deferred retries --


@dataclass
class DeferredEntry:
    ref: str
    cid: str
    attempts: int = 0
    next_at: float = 0.0        # wall epoch of the next primary retry
    state: str = "primary"      # primary (retrying) | backup (handed to the backups) | done
    status: str = ""            # FetchResult.status once done
    cell: str = ""              # FetchResult.cell once done
    first_cell: str = ""        # what the row says meanwhile (deferred:<host>:<reason>)


class DeferredQueue:
    """References the primary could not fetch in time, retried later.

    Persisted as ``<csv stem>.deferred.jsonl`` (append-only, latest line per
    reference wins) so a resume picks them up. State machine per reference:
    ``primary`` (retry on the primary every ``retry_interval`` seconds, up to
    ``max_retries`` times) -> ``backup`` (the deferred worker fetches it
    through the backups at their own pace) -> ``done`` (the CSV rows carrying
    the reference are rewritten with the result).
    """

    def __init__(self, path: Path | None, *, retry_interval: float, max_retries: int,
                 clock: Callable[[], float] = time.time):
        self.path = path
        self._interval = max(0.0, retry_interval)
        self._max = max(0, max_retries)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, DeferredEntry] = {}
        self.resolved_by_primary = 0
        self.resolved_by_backup = 0

    def load(self) -> int:
        if self.path is None or not self.path.exists():
            return 0
        n = 0
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    e = DeferredEntry(**{k: d[k] for k in DeferredEntry.__dataclass_fields__ if k in d})
                except (ValueError, TypeError):
                    continue
                self._entries[e.ref] = e
                n += 1
        return len(self._entries)

    def _append(self, e: DeferredEntry) -> None:
        if self.path is None:
            return
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(e.__dict__, sort_keys=True) + "\n")
        except OSError as exc:
            log.warning("census: could not write the deferred file: %s", exc)

    def add(self, ref: str, cid: str, first_cell: str) -> None:
        with self._lock:
            if ref in self._entries:
                return
            e = DeferredEntry(ref=ref, cid=cid, next_at=self._clock() + self._interval, first_cell=first_cell)
            if self._max == 0:
                e.state = "backup"
            self._entries[ref] = e
            self._append(e)

    def get(self, ref: str) -> DeferredEntry | None:
        with self._lock:
            return self._entries.get(ref)

    def due_primary(self, now: float | None = None) -> list[DeferredEntry]:
        now = self._clock() if now is None else now
        with self._lock:
            return [e for e in self._entries.values() if e.state == "primary" and e.next_at <= now]

    def due_backup(self) -> list[DeferredEntry]:
        with self._lock:
            return [e for e in self._entries.values() if e.state == "backup"]

    def record_primary(self, ref: str, result) -> None:
        """A primary-only retry answered: ok -> done; else count the attempt,
        and after ``max_retries`` hand the reference to the backups."""
        with self._lock:
            e = self._entries.get(ref)
            if e is None or e.state != "primary":
                return
            if result.status == "ok":
                e.state, e.status, e.cell = "done", "ok", result.cell
                self.resolved_by_primary += 1
            else:
                e.attempts += 1
                if e.attempts >= self._max:
                    e.state = "backup"
                else:
                    e.next_at = self._clock() + self._interval
            self._append(e)

    def record_backup(self, ref: str, result) -> None:
        with self._lock:
            e = self._entries.get(ref)
            if e is None or e.state != "backup":
                return
            e.state, e.status = "done", result.status
            # Keep the primary's evidence in the cell: ok:<backup>;<primary>:504
            tail = e.first_cell.split(":", 1)[1] if ":" in e.first_cell else ""
            if result.status == "ok":
                e.cell = result.cell + (f";{tail}" if tail else "")
            else:
                e.cell = f"{result.status}:{tail}" + (f";{';'.join(result.attempts)}" if result.attempts else "")
            if result.status == "ok":
                self.resolved_by_backup += 1
            self._append(e)

    def counts(self) -> dict[str, int]:
        with self._lock:
            c = Counter(e.state for e in self._entries.values())
            done_status = Counter(e.status for e in self._entries.values() if e.state == "done")
            return {"total": len(self._entries), "primary": c.get("primary", 0), "backup": c.get("backup", 0),
                    "done": c.get("done", 0), "ok": done_status.get("ok", 0), "fail": done_status.get("fail", 0),
                    "unmeasured": done_status.get("unmeasured", 0)}

    def all_done(self) -> bool:
        with self._lock:
            return all(e.state == "done" for e in self._entries.values())

    def next_due_in(self) -> float:
        """Seconds until the next primary retry is due (0 when something is
        due or a backup fetch is pending; a large value when idle)."""
        now = self._clock()
        with self._lock:
            waits = [max(0.0, e.next_at - now) for e in self._entries.values() if e.state == "primary"]
            if any(e.state == "backup" for e in self._entries.values()):
                return 0.0
            return min(waits) if waits else 3600.0

    def describe(self) -> str:
        c = self.counts()
        return f"deferred: primary-retry={c['primary']} backup={c['backup']} done={c['done']}"


# -- summary --


@dataclass
class CensusSummary:
    csv_path: str = ""
    tokens_total: int = 0
    tokens_scanned: int = 0
    tokens_skipped_resume: int = 0
    rows_written: int = 0
    metadata_errors: int = 0
    hosting_counts: dict[str, int] = field(default_factory=dict)
    gateway_domain_counts: dict[str, int] = field(default_factory=dict)
    gateway_results: dict[str, dict[str, int]] = field(default_factory=dict)
    cdn_healthy: int = 0
    cdn_unhealthy: int = 0
    other_healthy: int = 0
    other_unhealthy: int = 0
    probe_cache_hits: int = 0
    probe_retries_recovered: int = 0
    probe_retries_still_failed: int = 0
    rate_limited_retries: int = 0
    rate_limited_recovered: int = 0
    rate_limited_exhausted: int = 0
    eth_metadata_source: str = ""
    verdict_counts: dict[str, int] = field(default_factory=dict)
    public_fetch_by_gateway: dict[str, int] = field(default_factory=dict)
    public_fetch_failed: int = 0
    public_fetch_unmeasured: int = 0
    public_fetch_deferred: int = 0
    deferred: dict[str, int] = field(default_factory=dict)
    deferred_path: str = ""
    public_rate_limited: int = 0
    public_cooldowns_released: int = 0
    public_cooldowns_extended: int = 0
    public_waited_sec: float = 0.0
    public_paced_sec: float = 0.0
    primary_report: list[str] = field(default_factory=list)
    public_fetch_fallback_rows: int = 0
    pool_events_path: str = ""
    routing_lookups: int = 0
    routing_by_source: dict[str, int] = field(default_factory=dict)
    routing_rate_limited: int = 0
    routing_unmeasured: int = 0
    universe_recovered_by_refetch: int = 0
    universe_unresolved: int = 0
    universe_refetch_failed: int = 0
    elapsed_sec: float = 0.0
    interrupted: bool = False

    def lines(self) -> list[str]:
        """Aggregate summary lines shared by census_summary.md and the card."""
        out = [
            f"Tokens scanned: {self.tokens_scanned}/{self.tokens_total}"
            + (f" ({self.tokens_skipped_resume} resumed as complete)" if self.tokens_skipped_resume else ""),
            f"Rows written: {self.rows_written}",
            f"Metadata errors: {self.metadata_errors}",
            "Hosting: "
            + (
                ", ".join(
                    f"{k}={v}" for k, v in sorted(self.hosting_counts.items())
                )
                or "none"
            ),
        ]
        if self.gateway_domain_counts:
            out.append(
                "Gateway domains (ipfs_gateway rows): "
                + ", ".join(
                    f"{k}={v}" for k, v in sorted(self.gateway_domain_counts.items())
                )
            )
        for gw, res in self.gateway_results.items():
            line = f"IPFS via {gw}: ok={res.get('ok', 0)} fail={res.get('fail', 0)}"
            if "unmeasured" in res:
                line += f" unmeasured={res['unmeasured']}"
            out.append(line)
        out.append(
            "Verdicts (CSV rows): "
            + " ".join(f"{v}={self.verdict_counts.get(v, 0)}" for v in VERDICTS)
        )
        out.append(
            "Public fetch by gateway (CSV rows): "
            + (
                ", ".join(
                    f"{k}={v}" for k, v in sorted(self.public_fetch_by_gateway.items())
                )
                or "none"
            )
            + f"; fail={self.public_fetch_failed} unmeasured={self.public_fetch_unmeasured}"
        )
        out.append(
            f"Public pool: 429={self.public_rate_limited}"
            f" cooldowns-released={self.public_cooldowns_released}"
            f" cooldowns-extended={self.public_cooldowns_extended}"
            f" waited={self.public_waited_sec:.0f}s (throttled/budget)"
            f" paced={self.public_paced_sec:.0f}s (deliberate spacing)"
        )
        for line in self.primary_report:
            out.append(f"Primary usage: {line}; fell back to backups for {self.public_fetch_fallback_rows} rows")
        if self.deferred:
            d = self.deferred
            out.append(
                "Deferred (primary could not fetch in time): "
                f"refs={d.get('total', 0)} resolved-by-primary={d.get('resolved_by_primary', 0)}"
                f" resolved-by-backup={d.get('resolved_by_backup', 0)} fail={d.get('fail', 0)}"
                f" unmeasured={d.get('unmeasured', 0)} still-pending={d.get('primary', 0) + d.get('backup', 0)}"
                f" rows-still-deferred={self.public_fetch_deferred}"
                + (f"; file={self.deferred_path}" if self.deferred_path else "")
            )
        if self.pool_events_path:
            out.append(f"Pool events: {self.pool_events_path}")
        out.append(
            "Routing (distinct CIDs): "
            + (
                ", ".join(
                    f"endpoint={k} answered={v}" for k, v in sorted(self.routing_by_source.items())
                )
                or "endpoint=none"
            )
            + f"; lookups={self.routing_lookups} 429={self.routing_rate_limited}"
            f" unmeasured={self.routing_unmeasured}"
        )
        out.append(f"CDN health: ok={self.cdn_healthy} fail={self.cdn_unhealthy}")
        out.append(f"Other-host health: ok={self.other_healthy} fail={self.other_unhealthy}")
        out.append(
            "Universe: recovered-by-refetch="
            f"{self.universe_recovered_by_refetch} unresolved-artworks={self.universe_unresolved}"
            f" refetch-failed={self.universe_refetch_failed}"
        )
        out.append(f"Probe cache hits: {self.probe_cache_hits}")
        out.append(
            "Probe retries: recovered="
            f"{self.probe_retries_recovered} still-failed={self.probe_retries_still_failed}"
        )
        out.append(
            "Rate limited: retries="
            f"{self.rate_limited_retries} recovered={self.rate_limited_recovered}"
            f" exhausted={self.rate_limited_exhausted}"
        )
        if self.eth_metadata_source:
            out.append(f"ETH metadata source: {self.eth_metadata_source}")
        out.append(f"Elapsed: {self.elapsed_sec:.0f}s")
        out.append(f"CSV: {self.csv_path}")
        if self.interrupted:
            out.insert(0, "INTERRUPTED -- partial results; resume with --census-resume")
        return out


# -- per-token scan --


# HTTP statuses that public gateways emit transiently (load-balanced nodes
# answering inconsistently). 410 is ipfs.io's denylist code but has been
# observed for content served 200 a minute later -- treat it like a timeout
# for retry purposes (agentic-workflows#48). 429 is
# deliberately absent: it is the gateway shedding load, and an immediate
# second attempt doubles the volume it just refused -- leave those to the
# next census run. 520-524 are Cloudflare origin-error codes: two of the
# three default gateways (ipfs.io, dweb.link) are Cloudflare-fronted, and a
# 522/524 is the canonical transient fault for such an origin.
_TRANSIENT_HTTP_STATUSES = {408, 410, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524}


def _retryable_probe_failure(result: str) -> bool:
    """True when a ``fail: ...`` probe result is worth one retry.

    Transport-level failures (connect/read errors on the initial HEAD, the
    redirect walk, or the range-GET fallback), DNS resolution failures
    (``dns_resolution_failed`` -- the SSRF guard reports a resolver error
    distinctly from an unsafe target precisely so it can be retried here),
    and transient HTTP statuses (_TRANSIENT_HTTP_STATUSES, incl. the
    Cloudflare 52x origin errors) qualify. Content-shaped verdicts
    (404/403, unexpected content-type, zero content-length, unsafe
    redirect, redirect budget) do not: retrying them measures nothing.
    """
    detail = result[len("fail: "):] if result.startswith("fail: ") else result
    if detail.startswith(("HEAD failed", "range-GET failed", "dns_resolution_failed")):
        return True
    m = re.match(r"HTTP (\d+) from media host", detail)
    if not m:
        return False
    status = int(m.group(1))
    # A terminal 3xx is a 30x without Location (or a node answering a
    # re-issued HEAD differently): node inconsistency, not a content verdict.
    return status in _TRANSIENT_HTTP_STATUSES or 300 <= status < 400


def _rate_limited(result: str) -> bool:
    """True for the gateway's load-shedding answer (HTTP 429). Not an
    immediate-retry case (see _TRANSIENT_HTTP_STATUSES): handled by the
    cooldown path in _TokenScanner._retry_on_429."""
    return "HTTP 429 from media host" in result


class _TokenScanner:
    """Bundles the shared probe machinery used by every census worker."""

    def __init__(self, cfg: Config, session: requests.Session):
        self.cfg = cfg
        self.session = session
        self.eth_rpc_url = config_module.eth_rpc_url(cfg) if cfg.census.eth_metadata_source == "chain" else ""
        overrides: dict[str, int] = {}
        if self.eth_rpc_url:
            overrides[_host_of(self.eth_rpc_url)] = cfg.census.eth_rpc_min_interval_ms
        # Hosts that are not a public gateway quota get their own spacing:
        # our own gateways, TZKT and the routing endpoints.
        for own in cfg.census.own_gateways:
            overrides[own.strip().lower()] = cfg.census.own_gateway_min_interval_ms
        overrides[_host_of(cfg.tezos.tzkt_base_url)] = cfg.census.tzkt_min_interval_ms
        for ep in cfg.census.routing_endpoints:
            overrides[_host_of(ep)] = cfg.census.routing_min_interval_ms
        # A dedicated gateway is not a shared quota: its own spacing.
        for g in cfg.census.public_gateways:
            if g.tier == "primary":
                overrides[g.host] = (
                    cfg.census.primary_min_interval_ms if g.min_interval_ms is None else g.min_interval_ms
                )
        self.limiter = HostRateLimiter(
            cfg.census.per_host_min_interval_ms,
            host_overrides=overrides,
        )
        self.cache = SingleFlightCache()
        # 429 accounting (see _retry_on_429): host pauses issued, how many
        # retries came back ok, how many probes gave up.
        self.rate_limited_retries = 0
        self.rate_limited_recovered = 0
        self.rate_limited_exhausted = 0
        # The check primitives require a HostBudgets; at census worker counts
        # the semaphores are effectively inert -- the rate limiter is the
        # real control.
        self.budgets = checks.HostBudgets(
            feralfile_workers=cfg.concurrency.feralfile_workers,
            tzkt_workers=cfg.concurrency.tzkt_workers,
            media_workers=cfg.concurrency.media_workers,
        )
        # One "ours" gateway (first of own_gateways), one public fetch,
        # one routing lookup per CID.
        self.own_gateway = cfg.census.own_gateways[0].strip().lower()
        self.own_col = f"{gateway_slug(self.own_gateway)}_ok"
        self.header = csv_header_v2(self.own_gateway)
        self.pool = PublicGatewayPool(
            cfg.census.public_gateways,
            cooldown_sec=cfg.census.rate_limit_cooldown_ms / 1000.0,
            cooldown_max_sec=cfg.census.rate_limit_cooldown_max_ms / 1000.0,
            probes_per_hour=cfg.census.public_probes_per_hour,
            window_share=cfg.census.public_window_share,
            probe_min_gap_sec=cfg.census.release_probe_min_gap_sec,
            cooldown_probe=self._cooldown_probe,
            event_sink=self._pool_event,
            spread=cfg.census.spread_public_budget,
            allowance_margin=cfg.census.allowance_margin,
            primary_read_timeout_sec=cfg.census.primary_read_timeout_sec,
            primary_transport_threshold=cfg.census.primary_transport_failures_to_open,
            usage=UsageStore(Path(os.path.expanduser(cfg.census.gateway_usage_path))
                             if cfg.census.gateway_usage_path else None),
        )
        self.pool_events_path: Path | None = None
        self._pool_events_lock = threading.Lock()
        # Set by run_census: references the primary could not fetch in time
        # are deferred here instead of going to the backups inline.
        self.deferred: DeferredQueue | None = None
        self.routing_lookups = 0
        self.routing_rate_limited = 0
        self.routing_unmeasured = 0
        self.routing_by_source: Counter = Counter()
        self._timeout = (cfg.http.connect_timeout_sec, cfg.http.read_timeout_sec)
        self._accepted = tuple(
            s.lower() for s in cfg.asset_check.accepted_media_content_types
        )
        self._feralfile_host = _host_of(cfg.feralfile.base_url)
        self._tzkt_host = _host_of(cfg.tezos.tzkt_base_url)
        # Probe-retry accounting (see _probe_gateway): recovered = the retry
        # passed; still_failed = the retry failed too. Surfaced in the summary
        # so gateway jitter stays measurable even though recovered probes
        # record a plain "ok" in the CSV.
        self.retry_recovered = 0
        self.retry_still_failed = 0
        self._retry_lock = threading.Lock()

    # - probes -

    def _probe_gateway(self, ipfs_ref: str, gateway: str) -> str:
        """Return ``ok`` or ``fail: <reason>`` for one (ref, gateway) pair."""

        def attempt(session: requests.Session, gw_url: str) -> str:
            self.limiter.wait(gateway)
            ok, detail, _evidence, _status, _ctype = checks._probe_media_url(
                gw_url,
                session=session,
                cfg=self.cfg,
                budgets=self.budgets,
                timeout=self._timeout,
                accepted_prefixes=self._accepted,
                follow_redirects=self.cfg.census.probe_follow_redirects,
            )
            if ok:
                return "ok"
            if detail and detail.startswith("redirect chain exceeded budget"):
                return "fail: redirect-budget-exhausted"
            return f"fail: {detail}"

        def compute() -> str:
            gw_url = checks.ipfs_gateway_url(f"ipfs://{ipfs_ref}", gateway)
            if gw_url is None:
                return "fail: unparseable ipfs reference"
            first = self._probe_with_429_budget(gateway, lambda: attempt(self.session, gw_url))
            if (
                first == "ok"
                or not self.cfg.census.probe_retry_once
                or not _retryable_probe_failure(first)
            ):
                return first
            # One retry, short delay, FRESH connection: gateway fleets answer
            # inconsistently per node, and a new session dodges a broken
            # keep-alive connection (agentic-workflows#48).
            time.sleep(self.cfg.census.probe_retry_delay_ms / 1000.0)
            retry_session = requests.Session()
            retry_session.headers.update(self.session.headers)
            retry_session.verify = self.session.verify
            try:
                second = self._probe_with_429_budget(gateway, lambda: attempt(retry_session, gw_url))
            finally:
                retry_session.close()
            with self._retry_lock:
                if second == "ok":
                    self.retry_recovered += 1
                else:
                    self.retry_still_failed += 1
            if second == "ok":
                # Plain "ok" on purpose: downstream consumers
                # (feral-file/status build.py, census-rescan) compare == "ok".
                # The retry rate lives in the summary counters instead.
                return "ok"
            return f"{second} (after retry)"

        try:
            return self.cache.get_or_compute((ipfs_ref, gateway), compute)
        except Exception as e:  # fail-soft: an odd probe crash is row data
            return f"fail: probe raised {type(e).__name__}: {e}"

    def _note_rate_limit(self, host: str, cooldown_sec: float) -> None:
        with self._retry_lock:
            self.rate_limited_retries += 1
        log.warning("census: %s answered HTTP 429; pausing it for %.0fs", host, cooldown_sec)
        self.limiter.pause(host, cooldown_sec)

    def _retry_on_429(
        self,
        attempt: Callable[[], Any],
        *,
        rate_limited_hosts: Callable[[Any], list[str]],
        ok: Callable[[Any], bool],
        observe: Callable[[Any], None] | None = None,
    ) -> Any:
        """Run ``attempt``; while its result names rate-limited hosts, pause
        each of them (cooldown doubling per consecutive 429, capped) and try
        again, up to ``rate_limit_retries`` times. Anything that is not a 429
        is returned as-is for the caller's own retry logic. ``observe`` sees
        every result (the routing lookup counts 429s per attempt).

        One algorithm for the ours probe, the CDN/other probe and the routing
        lookup; the public fetch has its own rules in the pool. The hosts
        this guards (ipfs.feralfile.com, TZKT, the RPC endpoint, the routing
        endpoints, CDN hosts) are not a public gateway quota."""
        result = attempt()
        if observe is not None:
            observe(result)
        budget = self.cfg.census.rate_limit_retries
        cooldown = self.cfg.census.rate_limit_cooldown_ms / 1000.0
        while (hosts := rate_limited_hosts(result)) and budget > 0:
            for host in hosts:
                self._note_rate_limit(host, cooldown)
            cooldown = min(cooldown * 2, self.cfg.census.rate_limit_cooldown_max_ms / 1000.0)
            budget -= 1
            result = attempt()
            if observe is not None:
                observe(result)
            with self._retry_lock:
                if ok(result):
                    self.rate_limited_recovered += 1
                elif budget == 0 and rate_limited_hosts(result):
                    self.rate_limited_exhausted += 1
        return result

    def _probe_with_429_budget(self, host: str, attempt: Callable[[], str]) -> str:
        """``_retry_on_429`` for a gateway probe: ``ok`` | ``fail: ...``."""
        return self._retry_on_429(
            attempt,
            rate_limited_hosts=lambda r: [host] if _rate_limited(r) else [],
            ok=lambda r: r == "ok",
        )

    def _probe_direct(self, url: str) -> tuple[bool, str | None, int | None, str]:
        """Health-probe one CDN/other URL: (ok, detail, status, content_type)."""

        def one() -> tuple[bool, str | None, int | None, str]:
            self.limiter.wait(_host_of(url))
            ok, detail, _evidence, status, ctype = checks._probe_media_url(
                url,
                session=self.session,
                cfg=self.cfg,
                budgets=self.budgets,
                timeout=self._timeout,
                accepted_prefixes=self._accepted,
            )
            return ok, detail, status, ctype

        def compute() -> tuple[bool, str | None, int | None, str]:
            host = _host_of(url)
            return self._retry_on_429(
                one,
                rate_limited_hosts=lambda r: [host] if (not r[0]) and r[2] == 429 else [],
                ok=lambda r: bool(r[0]),
            )

        try:
            return self.cache.get_or_compute(("url", url), compute)
        except Exception as e:
            return False, f"probe raised {type(e).__name__}: {e}", None, ""

    # - per-CID measurement -

    def _pool_event(self, ev: dict) -> None:
        """Append one pool event as a JSON line next to the CSV (set by
        run_census); flushed per line so a killed run keeps its history."""
        if self.pool_events_path is None:
            return
        with self._pool_events_lock:
            with self.pool_events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, sort_keys=True) + "\n")

    def _cooldown_probe(self, host: str, ipfs_ref: str) -> tuple[bool, int]:
        """Is ``host`` serving again? One probe of the waiting worker's own
        (unprobed) reference through it. Released when the answer is at
        content level -- 200/206 or a content failure such as 404 -- and
        not when it is a 429, a transient status or a transport error. A
        content answer means the gateway is answering; the fetch loop
        then asks it for real."""
        gw = self.pool.gateway_for(host)
        if gw is None or not ipfs_ref:
            return False, 0
        self.limiter.wait(host)
        answer = checks.probe_gateway(
            gw, ipfs_ref,
            session=self.session, cfg=self.cfg, budgets=self.budgets,
            timeout=self._timeout, accepted_prefixes=self._accepted,
            follow_redirects=self.cfg.census.probe_follow_redirects,
        )
        # Released on a real answer: the bytes, or a 404/410 for THIS content.
        # A 401/403 is a block page (4everland from prod-02, Pinata during a
        # block): the operator is still refusing us, and releasing on it
        # would let the fetch loop count the same 403 as a content verdict.
        released = answer.kind == "ok" or (answer.kind == "content_failure" and answer.status in (404, 410))
        log.info("census: release probe via %s -> %s (%s)", host, "released" if released else "still limited", answer.reason)
        return released, answer.requests

    def _lookup_providers(self, cid: str) -> checks.ProviderResult:
        """Delegated-routing lookup for one bare CID, single-flight, with the
        same 429 cooldown/retry budget as the probes. Never returns
        ``0 providers`` for a rate-limited answer: that is ``unmeasured``."""

        def once() -> checks.ProviderResult:
            return checks.lookup_providers(
                cid,
                endpoints=self.cfg.census.routing_endpoints,
                own_peer_ids=self.cfg.census.own_peer_ids,
                session=self.session,
                timeout=self._timeout,
                before_request=self.limiter.wait,
                require_transport=self.cfg.census.routing_require_transport,
                max_ids=self.cfg.census.provider_ids_max,
            )

        def count_429s(r: checks.ProviderResult) -> None:
            # 429s count on every attempt, whether or not a later endpoint
            # rescued the lookup.
            with self._retry_lock:
                self.routing_rate_limited += len(r.rate_limited_hosts)

        def compute() -> checks.ProviderResult:
            with self._retry_lock:
                self.routing_lookups += 1
            res = self._retry_on_429(
                once,
                rate_limited_hosts=lambda r: list(r.rate_limited_hosts) if r.status != "ok" else [],
                ok=lambda r: r.status == "ok",
                observe=count_429s,
            )
            with self._retry_lock:
                if res.status == "ok":
                    if res.source:
                        self.routing_by_source[res.source] += 1
                else:
                    self.routing_unmeasured += 1
            return res

        try:
            return self.cache.get_or_compute(("providers", cid), compute)
        except Exception as e:  # fail-soft: unmeasured, never a claim
            return checks.ProviderResult(
                status="unmeasured", detail=f"lookup raised {type(e).__name__}: {e}"
            )

    def _fetch_via(self, ipfs_ref: str, *, tiers: tuple[str, ...], defer: bool) -> checks.FetchResult:
        return checks.fetch_from_public_gateway(
            ipfs_ref,
            pool=self.pool,
            session=self.session,
            cfg=self.cfg,
            budgets=self.budgets,
            timeout=self._timeout,
            accepted_prefixes=self._accepted,
            follow_redirects=self.cfg.census.probe_follow_redirects,
            attempts=self.cfg.census.public_fetch_attempts,
            before_request=self.limiter.wait,
            tiers=tiers,
            defer_inconclusive=defer,
        )

    def fetch_primary_only(self, ipfs_ref: str) -> checks.FetchResult:
        """A deferred retry: the primary alone, nothing deferred, no waiting."""
        return self._fetch_via(ipfs_ref, tiers=("primary",), defer=False)

    def fetch_backup_only(self, ipfs_ref: str) -> checks.FetchResult:
        """The deferred backup phase: the public gateways at their own pace."""
        return self._fetch_via(ipfs_ref, tiers=("backup",), defer=False)

    def _fetch_public(self, ipfs_ref: str) -> checks.FetchResult:
        def compute() -> checks.FetchResult:
            res = self._fetch_via(ipfs_ref, tiers=("primary", "backup"), defer=self.deferred is not None)
            if res.status == "deferred" and self.deferred is not None:
                self.deferred.add(ipfs_ref, ipfs_ref.split("/", 1)[0], res.cell)
            return res  # 429s: the pool owns the operator cooldown

        try:
            return self.cache.get_or_compute(("public", ipfs_ref), compute)
        except Exception as e:
            return checks.FetchResult("unmeasured", attempts=[f"probe-raised:{type(e).__name__}"])

    def measure_ref(self, ipfs_ref: str, cid: str) -> dict[str, str]:
        """Column values for one CID-bearing reference: ours,
        public fetch, providers, verdict, plus a routing note in ``detail``.
        Single-flight per reference (editions share media)."""

        def compute() -> dict[str, str]:
            providers = self._lookup_providers(cid)
            ours_cell = self._probe_gateway(ipfs_ref, self.own_gateway)
            if ours_cell == "ok":
                ours = "ok"
            elif _rate_limited(ours_cell) or _retryable_probe_failure(ours_cell):
                # 429 after the cooldown budget, or a transport/DNS/transient
                # HTTP failure that survived the one retry: no evidence
                # about the file (plan section 2), never `unreachable`.
                ours = "unmeasured"
            else:
                ours = "fail"
            public = self._fetch_public(ipfs_ref)
            values: dict[str, str] = {
                self.own_col: ours_cell,
                "public_fetch": public.cell,
                "verdict": verdict(ours, "unmeasured" if public.status == "deferred" else public.status, providers),
            }
            if providers.status == "ok":
                values.update(
                    providers_total=str(providers.total),
                    providers_ff=str(providers.ff),
                    providers_nonff=str(providers.non_ff),
                    provider_ids=";".join(providers.ids),
                    detail=f"routing={providers.source}" if providers.source else "",
                )
            else:
                values.update(
                    providers_total="",
                    providers_ff="",
                    providers_nonff="",
                    provider_ids="",
                    detail="routing=unmeasured" + (f":{providers.detail}" if providers.detail else ""),
                )
            return values

        try:
            return self.cache.get_or_compute(("measure", ipfs_ref), compute)
        except Exception as e:
            return {
                self.own_col: "",
                "public_fetch": "unmeasured",
                "verdict": "unmeasured",
                "detail": f"measure raised {type(e).__name__}: {e}",
            }

    # - rows -

    def _row(self, token, **values) -> dict[str, str]:
        row = {col: "" for col in self.header}
        row.update(
            chain=token.chain,
            contract=token.contract,
            token_id=token.token_id,
            exhibition=token.exhibition_id,
        )
        row.update({k: "" if v is None else str(v) for k, v in values.items()})
        return row

    def scan_token(self, token) -> list[dict[str, str]]:
        """All CSV rows for one token: metadata row + one row per asset."""
        if token.chain == "eth" and self.eth_rpc_url:
            # Chain-sourced: tokenURI() over JSON-RPC, then the document it
            # names. The row's url is the tokenURI itself (what a wallet
            # follows), host_or_gateway the host the doc was fetched from.
            self.limiter.wait(_host_of(self.eth_rpc_url))
            finding, assets, status, token_uri = checks.check_eth_metadata_chain(
                token,
                session=self.session,
                cfg=self.cfg,
                budgets=self.budgets,
                rpc_url=self.eth_rpc_url,
                before_doc_fetch=lambda u: self.limiter.wait(_host_of(u)),
            )
            endpoint_url = token_uri
            doc_url = checks.resolve_token_uri(token_uri, self.cfg.census.eth_doc_gateway) or ""
            endpoint_host = _host_of(doc_url) if not doc_url.lower().startswith("data:") else "data"
        elif token.chain == "eth":
            endpoint_host = self._feralfile_host
            endpoint_url = (
                f"{self.cfg.feralfile.base_url.rstrip('/')}"
                f"/api/contracts/{token.contract}/tokens/{token.token_id}"
            )
            self.limiter.wait(endpoint_host)
            finding, assets, status = checks.check_eth_metadata(
                token, session=self.session, cfg=self.cfg, budgets=self.budgets
            )
        elif token.chain == "tezos":
            endpoint_host = self._tzkt_host
            endpoint_url = (
                f"{self.cfg.tezos.tzkt_base_url.rstrip('/')}/v1/tokens"
                f"?contract={token.contract}&tokenId={token.token_id}"
            )
            self.limiter.wait(endpoint_host)
            finding, assets, status = checks.check_tezos_metadata(
                token, session=self.session, cfg=self.cfg, budgets=self.budgets
            )
        else:
            return [
                self._row(
                    token,
                    resource="metadata",
                    hosting="other",
                    detail=f"unsupported chain: {token.chain!r}",
                )
            ]

        rows = [
            self._row(
                token,
                resource="metadata",
                url=endpoint_url,
                hosting="other",
                host_or_gateway=endpoint_host,
                http_status=status,
                detail=finding.detail if finding else "",
            )
        ]
        if finding is not None:
            return rows  # fail-soft: no assets to enumerate; next token proceeds

        for asset in assets:
            rc = checks.classify_resource(asset.url, cdn_hosts=self.cfg.census.cdn_hosts)
            values: dict[str, Any] = dict(
                resource=asset.kind,
                url=asset.url,  # ALWAYS the original URL as found in metadata
                hosting=rc.hosting,
                host_or_gateway=rc.host_or_gateway,
                cid=rc.cid,
            )
            if rc.ipfs_ref:
                # CID-bearing (native ipfs:// or gateway URL): one measurement
                # per reference (ours + public + providers -> verdict); the
                # shared status columns stay empty.
                values.update(self.measure_ref(rc.ipfs_ref, rc.cid))
            elif rc.hosting == "data_uri":
                pass  # inlined bytes; nothing to fetch
            else:
                ok, detail, status, ctype = self._probe_direct(asset.url)
                values.update(
                    http_status=status,
                    content_type=ctype,
                    detail="" if ok else (detail or "probe failed"),
                )
            rows.append(self._row(token, **values))
        return rows


# -- aggregation --


def _hosts_in_cell(public_fetch: str) -> set[str]:
    """Hosts named in a ``public_fetch`` cell: ``ok:<host>[;<host>:<reason>…]``
    or ``fail|unmeasured[:<host>:<reason>;…]``."""
    hosts: set[str] = set()
    for seg in public_fetch.split(";"):
        parts = seg.split(":")
        if not parts or not parts[0]:
            continue
        if parts[0] in ("ok", "fail", "unmeasured"):
            if len(parts) > 1 and parts[1]:
                hosts.add(parts[1])
        else:
            hosts.add(parts[0])
    return hosts


def _aggregate(summary: CensusSummary, rows: list[dict[str, str]], scanner: _TokenScanner) -> None:
    for row in rows:
        summary.rows_written += 1
        resource = row["resource"]
        if resource == "metadata":
            if row["detail"]:
                summary.metadata_errors += 1
            continue
        hosting = row["hosting"]
        summary.hosting_counts[hosting] = summary.hosting_counts.get(hosting, 0) + 1
        if hosting == "ipfs_gateway" and row["host_or_gateway"]:
            d = row["host_or_gateway"]
            summary.gateway_domain_counts[d] = summary.gateway_domain_counts.get(d, 0) + 1
        if row["cid"]:
            res = summary.gateway_results.setdefault(scanner.own_gateway, {"ok": 0, "fail": 0})
            cell = row[scanner.own_col]
            if cell == "ok":
                res["ok"] += 1
            elif cell and (_rate_limited(cell) or _retryable_probe_failure(cell)):
                # Throttled / transport-errored after the budget: the
                # verdict is unmeasured, so the summary must not call it
                # a failure either (plan section 7).
                res["unmeasured"] = res.get("unmeasured", 0) + 1
            elif cell:
                res["fail"] += 1
            v = row.get("verdict", "")
            if v:
                summary.verdict_counts[v] = summary.verdict_counts.get(v, 0) + 1
            pf = row.get("public_fetch", "")
            if scanner.pool.has_primaries and _hosts_in_cell(pf) & scanner.pool.backup_hosts():
                summary.public_fetch_fallback_rows += 1  # a backup was asked (served, failed or 429'd)
            if pf.startswith("ok:"):
                gw = pf[3:].split(";", 1)[0]  # earlier failed attempts follow the first ';'
                summary.public_fetch_by_gateway[gw] = summary.public_fetch_by_gateway.get(gw, 0) + 1
            elif pf.startswith("fail"):
                summary.public_fetch_failed += 1
            elif pf.startswith("unmeasured"):
                summary.public_fetch_unmeasured += 1
            elif pf.startswith("deferred"):
                summary.public_fetch_deferred += 1
        elif hosting == "cdn":
            if row["detail"]:
                summary.cdn_unhealthy += 1
            else:
                summary.cdn_healthy += 1
        elif hosting == "other":
            if row["detail"]:
                summary.other_unhealthy += 1
            else:
                summary.other_healthy += 1


# -- run --


def _utc_stamp() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def run_census(
    cfg: Config,
    *,
    stop_event: threading.Event | None = None,
    resume: bool = False,
    session: requests.Session | None = None,
) -> CensusSummary:
    """Run the full census sweep."""
    stop_event = stop_event or threading.Event()
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": "feral-file-token-health/1"})
        session.verify = True

    started = time.monotonic()
    if cfg.census.eth_metadata_source == "chain" and not config_module.eth_rpc_url(cfg):
        raise ValueError(
            "census.eth_metadata_source is 'chain' but no Ethereum RPC URL is set: "
            f"export {cfg.census.eth_rpc_url_env}, "
            "or set census.eth_metadata_source: api"
        )
    scanner = _TokenScanner(cfg, session)
    header = scanner.header

    csv_dir = Path(os.path.expanduser(cfg.census.csv_dir))
    csv_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(csv_dir, 0o700)
    checkpoint_path = Path(os.path.expanduser(cfg.census.checkpoint_path))

    # 1. Discovery refresh (delta semantics), then the FULL universe --
    # every edition.
    client = discovery.FeralFileClient(
        base_url=cfg.feralfile.base_url, http_cfg=cfg.http, session=session
    )
    token_cache = discovery.TokenCache.load(os.path.expanduser(cfg.cache.path))
    diag = discovery.refresh_universe(
        client=client, cache=token_cache, cfg=cfg
    )
    tokens = list(token_cache.walk_tokens())
    if diag.get("artworks_refetch_failed"):
        log.warning(
            "census: %d artwork re-fetch(es) errored during the pre-census refresh; their tokens may be missing from this census",
            diag["artworks_refetch_failed"],
        )
    if diag.get("exhibitions_shrunk"):
        log.warning(
            "census: %d exhibition(s) shrank during the pre-census refresh: %s",
            len(diag["exhibitions_shrunk"]), diag["exhibitions_shrunk"],
        )

    # 2. Checkpoint / CSV setup.
    if resume:
        checkpoint = CensusCheckpoint.load(checkpoint_path)
        csv_path = Path(checkpoint.csv_path)
        kept = compact_csv(csv_path, checkpoint.completed, header)
        log.info(
            "census resume: %d completed tokens, %d rows kept after compaction",
            len(checkpoint.completed),
            kept,
        )
        out = csv_path.open("a", encoding="utf-8", newline="")
    else:
        csv_path = csv_dir / f"token_census_{_utc_stamp()}.csv"
        checkpoint = CensusCheckpoint(
            csv_path=str(csv_path),
            started_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        out = csv_path.open("w", encoding="utf-8", newline="")
    os.chmod(csv_path, 0o600)
    scanner.pool_events_path = csv_path.with_name(csv_path.stem + ".pool_events.jsonl")
    scanner.pool_events_path.touch(mode=0o600, exist_ok=True)
    deferred_path = csv_path.with_name(csv_path.stem + ".deferred.jsonl")
    deferred = DeferredQueue(deferred_path, retry_interval=cfg.census.deferred_retry_interval_sec,
                             max_retries=cfg.census.deferred_retries)
    if scanner.pool.has_primaries:
        restored = deferred.load()
        if restored:
            log.info("census: %d deferred reference(s) restored from %s", restored, deferred_path)
        deferred_path.touch(mode=0o600, exist_ok=True)
        scanner.deferred = deferred

    summary = CensusSummary(
        csv_path=str(csv_path),
        tokens_total=len(tokens),
        universe_recovered_by_refetch=diag.get("tokens_recovered_by_refetch", 0),
        universe_unresolved=diag.get("artworks_unresolved", 0),
        universe_refetch_failed=diag.get("artworks_refetch_failed", 0),
    )
    writer = csv.writer(out)
    write_lock = threading.Lock()
    if not resume:
        writer.writerow(header)
        out.flush()

    pending = [
        t
        for t in tokens
        if census_key(t.chain, t.contract, t.token_id, t.exhibition_id)
        not in checkpoint.completed
    ]
    summary.tokens_skipped_resume = len(tokens) - len(pending)

    since_checkpoint = 0
    heartbeat_stop = threading.Event()
    heartbeat = _start_heartbeat(cfg, scanner, summary, heartbeat_stop)
    drain = threading.Event()
    worker: threading.Thread | None = None
    if scanner.deferred is not None:
        worker = threading.Thread(
            target=_deferred_worker, args=(scanner, scanner.deferred, stop_event, drain, cfg.census.deferred_poll_sec),
            name="census-deferred", daemon=True,
        )
        worker.start()
    try:
        with ThreadPoolExecutor(
            max_workers=cfg.census.workers, thread_name_prefix="census"
        ) as pool:
            futures = {}
            for t in pending:
                if stop_event.is_set():
                    break
                futures[pool.submit(_scan_unless_stopped, scanner, t, stop_event)] = t
            for fut in as_completed(futures):
                token = futures[fut]
                try:
                    rows = fut.result()
                except Exception:
                    log.exception(
                        "census: token scan raised unexpectedly (%s:%s:%s)",
                        token.chain,
                        token.contract,
                        token.token_id,
                    )
                    continue
                if rows is None:  # worker observed the stop event
                    continue
                with write_lock:
                    for row in rows:
                        writer.writerow([row[col] for col in header])
                    out.flush()
                checkpoint.completed.add(
                    census_key(
                        token.chain, token.contract, token.token_id, token.exhibition_id
                    )
                )
                summary.tokens_scanned += 1
                _aggregate(summary, rows, scanner)
                since_checkpoint += 1
                if since_checkpoint >= cfg.census.checkpoint_every_tokens:
                    checkpoint.save_atomic(checkpoint_path)
                    since_checkpoint = 0
                if stop_event.is_set():
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
        # 2b. Every token is scanned: let the deferred worker finish its
        # queue (primary retries, then the backups at their own pace). The
        # heartbeat keeps reporting; a stop event ends the wait, leaving the
        # remaining rows `deferred` (unmeasured) for the resume.
        if worker is not None and not stop_event.is_set():
            drain.set()
            c = scanner.deferred.counts()
            if c["total"] - c["done"]:
                log.info("census: scan finished; draining %d deferred reference(s)", c["total"] - c["done"])
            while worker.is_alive() and not stop_event.is_set():
                worker.join(timeout=1.0)
    finally:
        heartbeat_stop.set()
        drain.set()
        if heartbeat is not None:
            heartbeat.join(timeout=5)
        if worker is not None:
            worker.join(timeout=5)
        out.close()
        checkpoint.save_atomic(checkpoint_path)
        scanner.pool.flush_usage()

    # 2c. Rewrite the deferred rows that were resolved, and recount the CSV.
    if scanner.deferred is not None:
        rewritten = _apply_deferred(csv_path, header, scanner)
        if rewritten:
            log.info("census: %d deferred row(s) rewritten with their result", rewritten)
        _reaggregate_from_csv(summary, csv_path, scanner)
        counts = scanner.deferred.counts()
        counts["resolved_by_primary"] = scanner.deferred.resolved_by_primary
        counts["resolved_by_backup"] = scanner.deferred.resolved_by_backup
        summary.deferred = counts
        summary.deferred_path = str(deferred_path)

    summary.interrupted = stop_event.is_set()
    summary.probe_cache_hits = scanner.cache.hits
    summary.rate_limited_retries = scanner.rate_limited_retries
    summary.rate_limited_recovered = scanner.rate_limited_recovered
    summary.rate_limited_exhausted = scanner.rate_limited_exhausted
    summary.eth_metadata_source = "chain" if scanner.eth_rpc_url else "api"
    summary.probe_retries_recovered = scanner.retry_recovered
    summary.probe_retries_still_failed = scanner.retry_still_failed
    summary.public_rate_limited = scanner.pool.rate_limited
    summary.public_cooldowns_released = scanner.pool.cooldowns_released
    summary.public_cooldowns_extended = scanner.pool.cooldowns_extended
    summary.public_waited_sec = scanner.pool.waited_sec
    summary.public_paced_sec = scanner.pool.paced_sec
    summary.primary_report = scanner.pool.primary_report()
    summary.pool_events_path = str(scanner.pool_events_path or "")
    summary.routing_lookups = scanner.routing_lookups
    summary.routing_rate_limited = scanner.routing_rate_limited
    summary.routing_unmeasured = scanner.routing_unmeasured
    summary.routing_by_source = dict(scanner.routing_by_source)
    summary.elapsed_sec = time.monotonic() - started

    # 3. Summary artifacts. Aggregate ONLY -- never per-token detail.
    summary_path = csv_path.with_name("census_summary.md")
    summary_path.write_text(
        "# Token Census Summary\n\n" + "".join(f"- {line}\n" for line in summary.lines()),
        encoding="utf-8",
    )
    os.chmod(summary_path, 0o600)

    log.info("census %s: %s", "interrupted" if summary.interrupted else "complete", "; ".join(summary.lines()))
    return summary


def _deferred_worker(scanner: _TokenScanner, queue: DeferredQueue, stop: threading.Event,
                     drain: threading.Event, poll_sec: float) -> None:
    """Background: retry deferred references on the primary when due (while
    it is usable), and hand the exhausted ones to the backups. Runs until
    the queue is drained after the scan, or the run is stopped."""
    while not stop.is_set():
        did = False
        if scanner.pool.any_primary_usable():
            for e in queue.due_primary():
                if stop.is_set():
                    return
                try:
                    res = scanner.fetch_primary_only(e.ref)
                except Exception:  # never let one reference kill the worker
                    log.exception("census: deferred primary retry raised for %s", e.ref)
                    res = checks.FetchResult("unmeasured", attempts=["probe-raised"])
                queue.record_primary(e.ref, res)
                did = True
        for e in queue.due_backup():
            if stop.is_set():
                return
            try:
                res = scanner.fetch_backup_only(e.ref)
            except Exception:
                log.exception("census: deferred backup fetch raised for %s", e.ref)
                res = checks.FetchResult("unmeasured", attempts=["probe-raised"])
            queue.record_backup(e.ref, res)
            did = True
        if drain.is_set() and queue.all_done():
            return
        if not did:
            # Idle: sleep until the next retry is due (at most poll_sec), but
            # wake at once when the scan ends (drain) or the run stops.
            delay = min(poll_sec, max(0.2, queue.next_due_in()))
            if drain.is_set():
                stop.wait(delay)
            else:
                drain.wait(delay)


def _apply_deferred(csv_path: Path, header: list[str], scanner: _TokenScanner) -> int:
    """Rewrite the CSV in place: every row whose ``public_fetch`` is still
    ``deferred…`` and whose reference is resolved gets the result and a
    recomputed verdict. Atomic (tmp + fsync + rename). Returns rows changed."""
    queue = scanner.deferred
    if queue is None or queue.counts()["done"] == 0:
        return 0
    changed = 0
    fd, tmp = tempfile.mkstemp(prefix=csv_path.name + ".", suffix=".tmp", dir=str(csv_path.parent))
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as src, os.fdopen(fd, "w", encoding="utf-8", newline="") as dst:
            reader = csv.DictReader(src)
            writer = csv.DictWriter(dst, fieldnames=header)
            writer.writeheader()
            for row in reader:
                pf = row.get("public_fetch", "") or ""
                if pf.startswith("deferred") and row.get("cid"):
                    rc = checks.classify_resource(row.get("url", ""), cdn_hosts=scanner.cfg.census.cdn_hosts)
                    e = queue.get(rc.ipfs_ref) if rc.ipfs_ref else None
                    if e is not None and e.state == "done":
                        row["public_fetch"] = e.cell
                        row["verdict"] = verdict_from_row(row, scanner.own_col, e.status)
                        changed += 1
                writer.writerow({k: row.get(k, "") for k in header})
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, csv_path)
        tmp = None
        os.chmod(csv_path, 0o600)
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return changed


def _reaggregate_from_csv(summary: CensusSummary, csv_path: Path, scanner: _TokenScanner) -> None:
    """Recount the per-row aggregates from the CSV as it stands (after the
    deferred rewrite the in-memory counts are stale). Counts every row in
    the file, resumed ones included."""
    for name in ("rows_written", "metadata_errors", "cdn_healthy", "cdn_unhealthy", "other_healthy",
                 "other_unhealthy", "public_fetch_failed", "public_fetch_unmeasured", "public_fetch_deferred",
                 "public_fetch_fallback_rows"):
        setattr(summary, name, 0)
    for name in ("hosting_counts", "gateway_domain_counts", "gateway_results", "verdict_counts",
                 "public_fetch_by_gateway"):
        setattr(summary, name, {})
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        _aggregate(summary, list(csv.DictReader(fh)), scanner)


def _progress_line(scanner: _TokenScanner, summary: CensusSummary) -> str:
    line = (
        f"census progress: tokens={summary.tokens_scanned}/{summary.tokens_total}"
        f" rows={summary.rows_written} cache-hits={scanner.cache.hits}"
        f" routing-lookups={scanner.routing_lookups}"
        f" rate-limited-retries={scanner.rate_limited_retries}"
    )
    line += (
        f" | pool: {scanner.pool.describe()} 429={scanner.pool.rate_limited}"
        f" waited={scanner.pool.waited_sec:.0f}s paced={scanner.pool.paced_sec:.0f}s"
    )
    if scanner.deferred is not None:
        line += " | " + scanner.deferred.describe()
    return line


def _start_heartbeat(
    cfg: Config, scanner: _TokenScanner, summary: CensusSummary, stop: threading.Event
) -> threading.Thread | None:
    """Log a progress line every census.progress_log_interval_sec until
    ``stop`` is set. Reads counters without locks (ints/floats; a slightly
    stale value is fine for a heartbeat)."""
    interval = cfg.census.progress_log_interval_sec
    if not interval:
        return None

    def run() -> None:
        while not stop.wait(interval):
            log.info("%s", _progress_line(scanner, summary))

    t = threading.Thread(target=run, name="census-heartbeat", daemon=True)
    t.start()
    return t


def _scan_unless_stopped(
    scanner: _TokenScanner, token, stop_event: threading.Event
) -> list[dict[str, str]] | None:
    if stop_event.is_set():
        return None
    return scanner.scan_token(token)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Feral File full-universe token census")
    p.add_argument("--config", default=str(Path(__file__).with_name("config.yaml")))
    p.add_argument("--resume", action="store_true", help="continue the run recorded in the checkpoint")
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args(argv)

    os.umask(0o077)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s %(message)s",
    )
    # urllib3 logs request paths at DEBUG, and the RPC URL's path is a key.
    logging.getLogger("urllib3").setLevel(logging.INFO)

    stop = threading.Event()

    def _handle(signum, frame):
        log.info("received signal %s; writing the checkpoint", signum)
        stop.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    try:
        run_census(config_module.load(args.config), stop_event=stop, resume=args.resume)
    except CensusCheckpointError as e:
        log.error("census resume refused: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
