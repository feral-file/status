"""Census resource classification (descriptive, not policy)."""

from __future__ import annotations

import checks


CDN_HOSTS = ("cdn.feralfileassets.com",)


def _classify(url):
    return checks.classify_resource(url, cdn_hosts=CDN_HOSTS)


def test_native_ipfs_all_prefix_forms():
    for form in ("ipfs://QmAbc/img.png", "ipfs:/QmAbc/img.png", "ipfs:QmAbc/img.png"):
        rc = _classify(form)
        assert rc.hosting == "ipfs"
        assert rc.cid == "QmAbc"
        assert rc.ipfs_ref == "QmAbc/img.png"
        assert rc.host_or_gateway == ""


def test_native_ipfs_subpath_and_query_stripped():
    rc = _classify("ipfs://QmAbc/sub/dir/file.png?filename=x#frag")
    assert rc.hosting == "ipfs"
    assert rc.cid == "QmAbc"
    assert rc.ipfs_ref == "QmAbc/sub/dir/file.png"


def test_native_ipfs_explicit_ipfs_segment_not_doubled():
    rc = _classify("ipfs://ipfs/QmAbc/img.png")
    assert rc.cid == "QmAbc"
    assert rc.ipfs_ref == "QmAbc/img.png"


def test_gateway_url_with_subpath_and_query():
    rc = _classify("https://nftstorage.link/ipfs/bafybeigd/sub/art.html?x=1")
    assert rc.hosting == "ipfs_gateway"
    assert rc.host_or_gateway == "nftstorage.link"
    assert rc.cid == "bafybeigd"
    assert rc.ipfs_ref == "bafybeigd/sub/art.html"


def test_ipfs_path_on_cdn_host_wins_over_cdn():
    # A CDN host serving an /ipfs/<cid> path counts as ipfs_gateway: the
    # CID is the durable fact.
    rc = _classify("https://cdn.feralfileassets.com/ipfs/QmZ/img.png")
    assert rc.hosting == "ipfs_gateway"
    assert rc.host_or_gateway == "cdn.feralfileassets.com"
    assert rc.cid == "QmZ"


def test_cdn_host():
    rc = _classify("https://cdn.feralfileassets.com/previews/foo.mp4")
    assert rc.hosting == "cdn"
    assert rc.host_or_gateway == "cdn.feralfileassets.com"
    assert rc.cid == "" and rc.ipfs_ref == ""


def test_data_uri():
    rc = _classify("data:text/html;base64,PGh0bWw+")
    assert rc.hosting == "data_uri"
    assert rc.host_or_gateway == "" and rc.cid == ""


def test_other_host():
    rc = _classify("https://example.com/media/art.png")
    assert rc.hosting == "other"
    assert rc.host_or_gateway == "example.com"


def test_garbage_url_is_other():
    rc = _classify("not a url at all")
    assert rc.hosting == "other"
    assert rc.cid == "" and rc.ipfs_ref == ""


def test_empty_ipfs_uri_has_no_ref():
    rc = _classify("ipfs://")
    assert rc.hosting == "ipfs"
    assert rc.cid == "" and rc.ipfs_ref == ""
