"""Schema 2: delegated-routing provider lookup (IPIP-337 /routing/v1).

A 429 or transport error is ``unmeasured`` -- never ``0 providers``; an
IPNI-only endpoint's 404 falls through to the next endpoint; ipfs.io's 301
to delegated-ipfs.dev is followed once; Feral File peers are split from
third parties by peer ID.
"""

from __future__ import annotations

import requests
import responses

import checks
from config import FF_PEER_IDS

FF = FF_PEER_IDS[0]
FILEBASE = "12D3KooWGtYkBAaqJMJEmywMxaCiNP7LCEFUAFiLEBASe232c2VH"
PINATA = "Qma8ddFEQWEU8ijWvdxXm3nxU7oHsRtCykAaVz8WUYhiKn"
CID = "QmPDW7qUoCvK3JCrxwLmz6kxDvvC6h5uixnFzM8dZwALrQ"
ENDPOINTS = ("https://delegated-ipfs.dev", "https://cid.contact")


def _rec(pid, protocols=("transport-bitswap",), schema="peer"):
    return {"Schema": schema, "ID": pid, "Addrs": ["/dnsaddr/x"], "Protocols": list(protocols)}


def _routing(host, cid, body=None, status=200, headers=None):
    responses.add(
        method=responses.GET,
        url=f"https://{host}/routing/v1/providers/{cid}",
        json=body,
        status=status,
        headers=headers or {},
    )


def _lookup(cid=CID, endpoints=ENDPOINTS, **kw):
    kw.setdefault("own_peer_ids", FF_PEER_IDS)
    kw.setdefault("timeout", (1.0, 1.0))
    return checks.lookup_providers(cid, endpoints=endpoints, session=requests.Session(), **kw)


@responses.activate
def test_parses_ipip337_and_splits_ff_from_third_party():
    _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FF), _rec(FILEBASE), _rec(PINATA, ("transport-ipfs-gateway-http",))]})
    r = _lookup()
    assert r.status == "ok"
    assert (r.total, r.ff, r.non_ff) == (3, 1, 2)
    assert r.ids == [FF, FILEBASE, PINATA]
    assert r.source == "delegated-ipfs.dev"
    assert len(responses.calls) == 1  # first endpoint answered; second never asked
    assert responses.calls[0].request.headers["Accept"] == "application/json"


@responses.activate
def test_duplicate_peer_across_transports_counts_once_and_ids_capped():
    _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FILEBASE), _rec(FILEBASE, ("transport-ipfs-gateway-http",)), _rec(PINATA)]})
    r = _lookup(max_ids=1)
    assert (r.total, r.non_ff) == (2, 2)
    assert r.ids == [FILEBASE]


@responses.activate
def test_require_transport_drops_records_without_fetchable_protocol():
    _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FILEBASE, ()), _rec(PINATA, ("transport-graphsync-filecoinv1",)), _rec(FF)]})
    _routing("cid.contact", CID, status=404)
    r = _lookup(require_transport=True)
    assert (r.total, r.ff, r.non_ff) == (1, 1, 0)


@responses.activate
def test_ff_only_answer_still_asks_the_next_endpoint():
    """The DHT endpoint says "only Feral File"; the IPNI endpoint may know a
    Filebase/Pinata advertiser (plan section 3). A non-FF find wins."""
    _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FF)]})
    _routing("cid.contact", CID, {"Providers": [_rec(FILEBASE)]})
    r = _lookup()
    assert r.status == "ok" and (r.total, r.ff, r.non_ff) == (1, 0, 1)
    assert r.source == "cid.contact"
    assert len(responses.calls) == 2


@responses.activate
def test_ff_only_answer_with_no_further_endpoint_is_ok():
    _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FF)]})
    _routing("cid.contact", CID, {"Providers": []})
    r = _lookup()
    assert r.status == "ok" and (r.total, r.ff, r.non_ff) == (1, 1, 0)
    assert r.source == "delegated-ipfs.dev"


@responses.activate
def test_429_on_dht_endpoint_plus_ipni_zero_is_unmeasured_not_zero():
    """Reviewer finding: IPNI-only lookups under-count by design, so a
    rate-limited DHT endpoint plus an empty IPNI answer is not a verdict."""
    _routing("delegated-ipfs.dev", CID, status=429)
    _routing("cid.contact", CID, {"Providers": []})
    r = _lookup()
    assert r.status == "unmeasured" and r.total == 0
    assert r.rate_limited_hosts == ["delegated-ipfs.dev"]


@responses.activate
def test_429_on_dht_endpoint_plus_ipni_ff_only_is_unmeasured():
    _routing("delegated-ipfs.dev", CID, status=429)
    _routing("cid.contact", CID, {"Providers": [_rec(FF)]})
    r = _lookup()
    assert r.status == "unmeasured"
    assert r.rate_limited_hosts == ["delegated-ipfs.dev"]


@responses.activate
def test_redirect_from_ipfs_io_is_followed_once():
    responses.add(
        method=responses.GET,
        url=f"https://ipfs.io/routing/v1/providers/{CID}",
        status=301,
        headers={"Location": f"https://delegated-ipfs.dev/routing/v1/providers/{CID}?&format=json"},
    )
    responses.add(
        method=responses.GET,
        url=f"https://delegated-ipfs.dev/routing/v1/providers/{CID}?&format=json",
        json={"Providers": [_rec(FILEBASE)]},
        status=200,
    )
    r = _lookup(endpoints=("https://ipfs.io",))
    assert r.status == "ok" and r.non_ff == 1
    assert r.source == "delegated-ipfs.dev"


@responses.activate
def test_404_from_ipni_only_endpoint_falls_through_to_next():
    """cid.contact (IPNI only) 404s for content our kubo node announces to
    the DHT; the next endpoint (DHT-capable) is asked before concluding."""
    _routing("cid.contact", CID, status=404)
    _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FF)]})
    r = _lookup(endpoints=("https://cid.contact", "https://delegated-ipfs.dev"))
    assert r.status == "ok"
    assert (r.total, r.ff, r.non_ff) == (1, 1, 0)
    assert r.source == "delegated-ipfs.dev"


@responses.activate
def test_empty_provider_list_falls_through_then_is_a_definitive_zero():
    _routing("delegated-ipfs.dev", CID, {"Providers": None})
    _routing("cid.contact", CID, status=404)
    r = _lookup()
    assert r.status == "ok"
    assert r.total == 0 and r.ff == 0 and r.non_ff == 0
    assert len(responses.calls) == 2


@responses.activate
def test_429_is_unmeasured_not_zero_providers():
    _routing("delegated-ipfs.dev", CID, status=429)
    _routing("cid.contact", CID, status=429)
    r = _lookup()
    assert r.status == "unmeasured"
    assert r.total == 0 and r.ids == []
    assert r.rate_limited_hosts == ["delegated-ipfs.dev", "cid.contact"]
    assert "HTTP 429" in r.detail


@responses.activate
def test_429_on_first_endpoint_but_answer_from_second_is_ok():
    _routing("delegated-ipfs.dev", CID, status=429)
    _routing("cid.contact", CID, {"Providers": [_rec(FILEBASE)]})
    r = _lookup()
    assert r.status == "ok" and r.non_ff == 1 and r.source == "cid.contact"
    assert r.rate_limited_hosts == ["delegated-ipfs.dev"]


@responses.activate
def test_transport_error_and_5xx_are_unmeasured():
    responses.add(
        method=responses.GET,
        url=f"https://delegated-ipfs.dev/routing/v1/providers/{CID}",
        body=requests.ConnectionError("boom"),
    )
    _routing("cid.contact", CID, status=503)
    r = _lookup()
    assert r.status == "unmeasured"
    assert "ConnectionError" in r.detail and "HTTP 503" in r.detail


@responses.activate
def test_bad_json_is_inconclusive():
    responses.add(
        method=responses.GET,
        url=f"https://delegated-ipfs.dev/routing/v1/providers/{CID}",
        body="<html>",
        status=200,
    )
    _routing("cid.contact", CID, status=404)
    r = _lookup()
    # cid.contact's 404 is definitive for cid.contact only; the bad JSON
    # from the DHT endpoint leaves the lookup inconclusive.
    assert r.status == "unmeasured" and r.total == 0
    assert "bad_json" in r.detail


@responses.activate
def test_before_request_hook_sees_each_host():
    seen = []
    _routing("delegated-ipfs.dev", CID, status=404)
    _routing("cid.contact", CID, {"Providers": [_rec(FILEBASE)]})
    _lookup(before_request=seen.append)
    assert seen == ["delegated-ipfs.dev", "cid.contact"]


def test_unsafe_endpoint_is_refused_without_a_request():
    r = _lookup(endpoints=("https://127.0.0.1",))
    assert r.status == "unmeasured"
    assert "unsafe_target" in r.detail


@responses.activate
def test_response_over_the_size_cap_is_inconclusive(monkeypatch):
    monkeypatch.setattr(checks, "_ROUTING_MAX_BODY_BYTES", 64)
    responses.add(
        method=responses.GET,
        url=f"https://delegated-ipfs.dev/routing/v1/providers/{CID}",
        body='{"Providers": [' + ",".join('{"Schema":"peer","ID":"%s"}' % FILEBASE for _ in range(20)) + "]}",
        status=200,
        content_type="application/json",
    )
    _routing("cid.contact", CID, status=404)
    r = _lookup()
    assert r.status == "unmeasured"
    assert "response_too_large" in r.detail


@responses.activate
def test_redirect_to_plain_http_is_refused():
    responses.add(
        method=responses.GET,
        url=f"https://ipfs.io/routing/v1/providers/{CID}",
        status=301,
        headers={"Location": f"http://delegated-ipfs.dev/routing/v1/providers/{CID}"},
    )
    r = _lookup(endpoints=("https://ipfs.io",))
    assert r.status == "unmeasured"
    assert "redirect_downgraded_to_http" in r.detail
    assert len(responses.calls) == 1


@responses.activate
def test_second_redirect_is_recorded_not_silently_dropped():
    responses.add(method=responses.GET, url=f"https://ipfs.io/routing/v1/providers/{CID}", status=301,
                  headers={"Location": f"https://cid.contact/routing/v1/providers/{CID}"})
    responses.add(method=responses.GET, url=f"https://cid.contact/routing/v1/providers/{CID}", status=301,
                  headers={"Location": f"https://ipfs.io/routing/v1/providers/{CID}"})
    r = _lookup(endpoints=("https://ipfs.io",))
    assert r.status == "unmeasured" and "too_many_redirects" in r.detail


def test_non_cid_never_reaches_the_wire():
    r = _lookup(cid="ipns")  # base58 charset but a scheme word
    assert r.status == "unmeasured" or r.total == 0
    r = _lookup(cid="../etc")
    assert r.status == "unmeasured" and r.detail == "not-a-cid"


@responses.activate
def test_fallback_outage_cannot_poison_a_clean_primary_answer():
    """Round-2 finding: cid.contact having a bad hour must not collapse every
    FF-only file (the 2026-08 pin population) into `unmeasured`."""
    for status in (503, 429):
        responses.reset()
        _routing("delegated-ipfs.dev", CID, {"Providers": [_rec(FF)]})
        _routing("cid.contact", CID, status=status)
        r = _lookup()
        assert r.status == "ok" and (r.total, r.ff, r.non_ff) == (1, 1, 0), status
        assert r.source == "delegated-ipfs.dev"
        assert f"cid.contact:HTTP {status}" in r.detail
    responses.reset()
    _routing("delegated-ipfs.dev", CID, {"Providers": []})
    _routing("cid.contact", CID, status=503)
    r = _lookup()
    assert r.status == "ok" and r.total == 0  # a clean "nobody" from the primary stands


@responses.activate
def test_primary_404_then_fallback_ff_only_is_a_clean_answer():
    _routing("delegated-ipfs.dev", CID, status=404)
    _routing("cid.contact", CID, {"Providers": [_rec(FF)]})
    r = _lookup()
    assert r.status == "ok" and (r.total, r.ff, r.non_ff) == (1, 1, 0) and r.source == "cid.contact"


@responses.activate
def test_inconclusive_primary_then_definitive_fallback_stays_unmeasured():
    _routing("delegated-ipfs.dev", CID, status=503)
    _routing("cid.contact", CID, status=404)
    assert _lookup().status == "unmeasured"


def test_cid_guard_accepts_every_multibase_form_gateways_accept():
    for cid in ("QmPDW7qUoCvK3JCrxwLmz6kxDvvC6h5uixnFzM8dZwALrQ",
                "bafybeigry2ixwq7bpigqf5gjsoaggsku4yydg7izrup3vok2oavjlkpimu",
                "BAFYBEIGRY2IXWQ7BPIGQF5GJSOAGGSKU4YYDG7IZRUP3VOK2OAVJLKPIMU",
                "f01551220abcdef", "mAVUSIA", "uAVUSIA"):
        assert checks._looks_like_cid(cid), cid
    for bad in ("", "../etc", "Qm/x", "bafy?x=1", "Qm x"):
        assert not checks._looks_like_cid(bad), bad
