"""HostRateLimiter: per-host slot reservation, no cross-host serialization."""

from __future__ import annotations

import threading

from census import HostRateLimiter


class FakeTime:
    """Deterministic clock; sleeping advances it."""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def clock(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds


def _limiter(ms=250):
    ft = FakeTime()
    return HostRateLimiter(ms, clock=ft.clock, sleeper=ft.sleep), ft


def test_same_host_spaced_by_interval():
    limiter, ft = _limiter(250)
    limiter.wait("ipfs.io")  # first call: no wait
    limiter.wait("ipfs.io")  # second call at t=0: must wait a full slot
    limiter.wait("ipfs.io")  # third call: another slot
    assert ft.sleeps == [0.25, 0.25]


def test_different_hosts_not_serialized():
    limiter, ft = _limiter(250)
    limiter.wait("ipfs.io")
    limiter.wait("dweb.link")
    limiter.wait("ipfs.feralfile.com")
    assert ft.sleeps == []  # distinct hosts never wait on each other


def test_concurrent_same_host_callers_reserve_distinct_slots():
    """Slot reservation happens under the lock: with a frozen clock, N
    concurrent callers get the distinct delays 0, i, 2i, ... -- never two
    callers firing in the same slot (no TOCTOU double-fire)."""
    sleeps: list[float] = []
    sleeps_lock = threading.Lock()

    def record_sleep(seconds: float) -> None:
        with sleeps_lock:
            sleeps.append(round(seconds, 9))

    limiter = HostRateLimiter(100, clock=lambda: 0.0, sleeper=record_sleep)
    threads = [threading.Thread(target=limiter.wait, args=("ipfs.io",)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # First caller takes slot 0 (no sleep); the rest reserve distinct slots.
    assert sorted(sleeps) == [0.1, 0.2, 0.3, 0.4]


def test_zero_interval_never_sleeps():
    limiter, ft = _limiter(0)
    for _ in range(3):
        limiter.wait("ipfs.io")
    assert ft.sleeps == []


def test_host_case_insensitive():
    limiter, ft = _limiter(250)
    limiter.wait("IPFS.io")
    limiter.wait("ipfs.IO")
    assert ft.sleeps == [0.25]
