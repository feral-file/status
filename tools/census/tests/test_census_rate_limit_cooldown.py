"""HTTP 429 handling in the census: host pause + bounded retry.

The 2026-09-08 census recorded 24,606 ipfs.io and 24,696 dweb.link probes as
``fail: HTTP 429`` because 429 was excluded from the retry path by design
("leave those to the next run") -- 14,405 tokens landed in the status page's
gateway-gap bucket for a load-shedding answer, not a missing file. A 429 now
pauses the host and retries within a bounded budget (one helper,
``_TokenScanner._retry_on_429``, for the ours probe, the CDN/other probe and
the routing lookup).
"""

from __future__ import annotations

import responses

from census import HostRateLimiter, _TokenScanner, _rate_limited
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from discovery import TokenRef

OURS = "ipfs.feralfile.com"


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def test_pause_pushes_the_next_slot_out_and_leaves_the_spacing_alone():
    ft = FakeTime()
    lim = HostRateLimiter(1000, clock=ft.clock, sleeper=ft.sleep)
    lim.wait("ipfs.io")            # t=0, next slot t=1
    lim.pause("ipfs.io", 15.0)     # next slot t=16
    lim.wait("ipfs.io")
    assert ft.sleeps[-1] == 16.0   # waited the whole cooldown
    # The spacing is the configured minimum, before and after: no adaptive
    # doubling (retired with plan-tiered-gateway-pool.md section 12.3).
    assert lim.interval_for("ipfs.io") == 1.0
    lim.wait("ipfs.io")
    assert ft.sleeps[-1] == 1.0
    assert lim.interval_for("dweb.link") == 1.0  # other hosts untouched


def test_host_overrides_give_rpc_its_own_spacing():
    ft = FakeTime()
    lim = HostRateLimiter(1000, clock=ft.clock, sleeper=ft.sleep, host_overrides={"mainnet.infura.io": 100})
    lim.wait("mainnet.infura.io"); lim.wait("mainnet.infura.io")
    assert ft.sleeps == [0.1]
    lim.wait("ipfs.io"); lim.wait("ipfs.io")
    assert ft.sleeps[-1] == 1.0


def test_rate_limited_classifier():
    assert _rate_limited("fail: HTTP 429 from media host")
    assert _rate_limited("fail: HTTP 429 from media host (after retry)")
    assert not _rate_limited("fail: HTTP 504 from media host")
    assert not _rate_limited("ok")


def _token():
    return TokenRef(chain="eth", contract="0xAbC", token_id="1", exhibition_id="ex1")


def _cfg(make_cfg, **over):
    over.setdefault("public_gateways", (PublicGateway("ipfs.io", "shipyard"),))
    over.setdefault("routing_min_interval_ms", 0)
    over.setdefault("spread_public_budget", False)
    over.setdefault("eth_metadata_source", "api")
    over.setdefault("probe_retry_delay_ms", 0)
    over.setdefault("rate_limit_cooldown_ms", 0)      # instant in tests
    over.setdefault("rate_limit_cooldown_max_ms", 0)
    over.setdefault("per_host_min_interval_ms", 0)
    return make_cfg(census=CensusConfig(**over))


def _head(url, status, ctype="image/png"):
    headers = {"Content-Type": ctype, "Content-Length": "10"} if status in (200, 206) else {}
    responses.add(method=responses.HEAD, url=url, status=status, headers=headers)


def _other_signals_ok(ref, cid):
    _head(f"https://ipfs.io/ipfs/{ref}", 200)
    responses.add(method=responses.GET, url=f"https://delegated-ipfs.dev/routing/v1/providers/{cid}",
                  json={"Providers": [{"Schema": "peer", "ID": FF_PEER_IDS[0], "Protocols": ["transport-bitswap"]}]}, status=200)


@responses.activate
def test_429_is_retried_after_cooldown_and_recorded_ok(make_cfg, mock_session):
    cfg = _cfg(make_cfg, rate_limit_retries=3)
    responses.add(method=responses.GET, url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/1",
                  json={"image": "ipfs://QmA/img.png"}, status=200)
    url = f"https://{OURS}/ipfs/QmA/img.png"
    _other_signals_ok("QmA/img.png", "QmA")
    _head(url, 429)   # attempt 1 = 429 (one HEAD per probe)
    _head(url, 200)   # attempt 2 (after cooldown) = ok
    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    media = [r for r in rows if r["resource"] == "image"][0]
    assert media["ipfs_feralfile_com_ok"] == "ok"
    assert scanner.rate_limited_retries == 1
    assert scanner.rate_limited_recovered == 1
    assert scanner.rate_limited_exhausted == 0


@responses.activate
def test_429_budget_exhausted_records_fail_and_counts(make_cfg, mock_session):
    cfg = _cfg(make_cfg, rate_limit_retries=2)
    responses.add(method=responses.GET, url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/1",
                  json={"image": "ipfs://QmB/img.png"}, status=200)
    url = f"https://{OURS}/ipfs/QmB/img.png"
    _other_signals_ok("QmB/img.png", "QmB")
    for _ in range(8):
        _head(url, 429)
    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    media = [r for r in rows if r["resource"] == "image"][0]
    assert media["ipfs_feralfile_com_ok"].startswith("fail: HTTP 429")
    assert media["verdict"] == "unmeasured"  # a rate limit is never a gap
    assert scanner.rate_limited_retries == 2
    assert scanner.rate_limited_exhausted == 1


@responses.activate
def test_429_on_cdn_probe_also_retries(make_cfg, mock_session):
    cfg = _cfg(make_cfg, rate_limit_retries=1)
    responses.add(method=responses.GET, url=f"{cfg.feralfile.base_url}/api/contracts/0xAbC/tokens/1",
                  json={"image": "https://cdn.feralfileassets.com/x.png"}, status=200)
    url = "https://cdn.feralfileassets.com/x.png"
    _head(url, 429)   # attempt 1
    _head(url, 200)   # attempt 2
    scanner = _TokenScanner(cfg, mock_session)
    rows = scanner.scan_token(_token())
    media = [r for r in rows if r["resource"] == "image"][0]
    assert media["http_status"] == "200" and media["detail"] == ""
    assert scanner.rate_limited_recovered == 1
