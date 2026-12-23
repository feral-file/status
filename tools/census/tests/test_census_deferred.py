"""Deferred retries: a CID the primary could not fetch in time is recorded,
retried on the primary every interval up to N times, then handed to the
backups by a background worker; the rows are rewritten at the end."""

from __future__ import annotations

import csv
import json
import time

import pytest
import requests
import responses

import checks
import census as census_module
from census import DeferredQueue, PublicGatewayPool, run_census, verdict_from_row
from config import CensusConfig, FF_PEER_IDS, PublicGateway
from gateways import Allowance, Gateway
from tests.test_census_tiered import ENV, FF, PRIMARY, P_URL, _fetch, _head, _pool, _primary, _scan_cfg, _universe


# -- fetch loop --


@responses.activate
def test_primary_504_is_deferred_and_no_backup_is_asked():
    pool, _ = _pool()
    _head(P_URL, 504)
    r = checks.fetch_from_public_gateway(
        "QmA/img.png", pool=pool, session=requests.Session(), cfg=__import__("config").Config(),
        budgets=checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
        timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=5,
        defer_inconclusive=True,
    )
    assert r.status == "deferred" and r.cell == f"deferred:{PRIMARY}:504"
    assert [c.request.url for c in responses.calls] == [P_URL]


@responses.activate
def test_primary_cooling_is_deferred_too_and_a_404_still_gets_a_second_opinion():
    pool, ft = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"))
    pool.primary_answered(pool.gateway_for(PRIMARY), checks.ProbeAnswer("gateway_refusal", "403", 403))
    kw = dict(pool=pool, session=requests.Session(), cfg=__import__("config").Config(),
              budgets=checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
              timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=5,
              defer_inconclusive=True)
    r = checks.fetch_from_public_gateway("QmA/img.png", **kw)
    assert r.cell == f"deferred:{PRIMARY}:circuit-open" and ft.sleeps == []
    ft.now = 301.0
    _head(f"https://{PRIMARY}/ipfs/QmB/x.png", 404)
    _head("https://ipfs.io/ipfs/QmB/x.png", 200)
    assert checks.fetch_from_public_gateway("QmB/x.png", **kw).cell == f"ok:ipfs.io;{PRIMARY}:404"


@responses.activate
def test_tier_restricted_fetches():
    pool, _ = _pool(_primary(), PublicGateway("ipfs.io", "shipyard"))
    kw = dict(pool=pool, session=requests.Session(), cfg=__import__("config").Config(),
              budgets=checks.HostBudgets(feralfile_workers=1, tzkt_workers=1, media_workers=4),
              timeout=(1.0, 1.0), accepted_prefixes=("image/",), follow_redirects=5)
    _head(P_URL, 504)
    assert checks.fetch_from_public_gateway("QmA/img.png", tiers=("primary",), **kw).status == "unmeasured"
    assert not any("ipfs.io" in c.request.url for c in responses.calls)
    _head("https://ipfs.io/ipfs/QmB/x.png", 200)
    assert checks.fetch_from_public_gateway("QmB/x.png", tiers=("backup",), **kw).cell == "ok:ipfs.io"
    assert not any("QmB" in c.request.url and PRIMARY in c.request.url for c in responses.calls)


# -- queue --


def test_queue_state_machine_and_persistence(tmp_path):
    clock = {"t": 1000.0}
    path = tmp_path / "d.jsonl"
    q = DeferredQueue(path, retry_interval=600.0, max_retries=3, clock=lambda: clock["t"])
    q.add("QmA/img.png", "QmA", f"deferred:{PRIMARY}:504")
    q.add("QmA/img.png", "QmA", "ignored")  # idempotent
    assert q.due_primary() == [] and q.next_due_in() == 600.0
    clock["t"] = 1600.0
    e = q.due_primary()[0]
    q.record_primary(e.ref, checks.FetchResult("unmeasured", attempts=[f"{PRIMARY}:504"]))
    assert e.attempts == 1 and e.state == "primary" and q.due_primary() == []
    clock["t"] = 2200.0
    q.record_primary(e.ref, checks.FetchResult("unmeasured"))
    clock["t"] = 2800.0
    q.record_primary(e.ref, checks.FetchResult("unmeasured"))
    assert e.state == "backup" and q.due_backup() == [e] and q.next_due_in() == 0.0
    q.record_backup(e.ref, checks.FetchResult("ok", gateway="ipfs.io"))
    assert e.state == "done" and e.cell == f"ok:ipfs.io;{PRIMARY}:504" and q.all_done()
    assert q.resolved_by_backup == 1 and q.counts()["ok"] == 1
    q.add("QmB/x.png", "QmB", f"deferred:{PRIMARY}:504")
    clock["t"] = 3400.0
    q.record_primary("QmB/x.png", checks.FetchResult("ok", gateway=PRIMARY))
    assert q.get("QmB/x.png").cell == f"ok:{PRIMARY}" and q.resolved_by_primary == 1
    # Reload: latest line per reference wins.
    q2 = DeferredQueue(path, retry_interval=600.0, max_retries=3)
    assert q2.load() == 2 and q2.all_done()
    assert q2.get("QmA/img.png").cell == f"ok:ipfs.io;{PRIMARY}:504"
    lines = [json.loads(l) for l in path.read_text().splitlines()]
    assert len(lines) == 7 and "Authorization" not in path.read_text()


def test_backup_failure_keeps_the_primary_evidence():
    q = DeferredQueue(None, retry_interval=0.0, max_retries=0)
    q.add("QmA/img.png", "QmA", f"deferred:{PRIMARY}:504")
    assert q.get("QmA/img.png").state == "backup"  # zero retries: straight to the backups
    q.record_backup("QmA/img.png", checks.FetchResult("fail", attempts=["ipfs.io:404", "gateway.pinata.cloud:404"]))
    e = q.get("QmA/img.png")
    assert e.status == "fail" and e.cell == f"fail:{PRIMARY}:504;ipfs.io:404;gateway.pinata.cloud:404"


def test_verdict_from_row():
    base = {"providers_total": "2", "providers_nonff": "1"}
    assert verdict_from_row({**base, "ipfs_feralfile_com_ok": "ok"}, "ipfs_feralfile_com_ok", "ok") == "redundant"
    assert verdict_from_row({**base, "providers_nonff": "0", "ipfs_feralfile_com_ok": "ok"}, "ipfs_feralfile_com_ok", "ok") == "independent"
    assert verdict_from_row({**base, "ipfs_feralfile_com_ok": "ok"}, "ipfs_feralfile_com_ok", "fail") == "ff_only"
    assert verdict_from_row({**base, "ipfs_feralfile_com_ok": "fail: HTTP 404 from media host"}, "ipfs_feralfile_com_ok", "fail") == "unreachable"
    assert verdict_from_row({**base, "ipfs_feralfile_com_ok": "fail: HTTP 429 from media host"}, "ipfs_feralfile_com_ok", "ok") == "unmeasured"
    assert verdict_from_row({"providers_total": "", "ipfs_feralfile_com_ok": "ok"}, "ipfs_feralfile_com_ok", "ok") == "unmeasured"
    assert verdict_from_row({**base, "ipfs_feralfile_com_ok": "ok"}, "ipfs_feralfile_com_ok", "deferred") == "unmeasured"


# -- end to end --


@responses.activate
def test_run_defers_a_504_retries_it_on_the_primary_and_rewrites_the_rows(make_cfg, mock_session, tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "Basic abc==")
    cfg = _scan_cfg(make_cfg, tmp_path)
    _universe(cfg.feralfile.base_url)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    _head(f"https://{PRIMARY}/ipfs/QmPic/img.png", 504)   # the scan's ask
    _head(f"https://{PRIMARY}/ipfs/QmPic/img.png", 200)   # the deferred retry
    summary = run_census(cfg, session=mock_session)
    csv_path = list((tmp_path / "census").glob("token_census_*.csv"))[0]
    rows = [r for r in csv.DictReader(csv_path.open()) if r["cid"]]
    assert len(rows) == 2 and all(r["public_fetch"] == f"ok:{PRIMARY}" and r["verdict"] == "independent" for r in rows)
    assert summary.public_fetch_by_gateway == {PRIMARY: 2} and summary.public_fetch_deferred == 0
    assert summary.verdict_counts == {"independent": 2}
    assert summary.deferred["total"] == 1 and summary.deferred["resolved_by_primary"] == 1
    md = csv_path.with_name("census_summary.md").read_text()
    assert "Deferred (primary could not fetch in time): refs=1 resolved-by-primary=1 resolved-by-backup=0 fail=0 unmeasured=0 still-pending=0 rows-still-deferred=0" in md
    assert not any("ipfs.io" in c.request.url for c in responses.calls)  # the backups were never asked
    deferred = [json.loads(l) for l in csv_path.with_name(csv_path.stem + ".deferred.jsonl").read_text().splitlines()]
    assert deferred[-1]["state"] == "done" and deferred[-1]["cell"] == f"ok:{PRIMARY}"


@responses.activate
def test_run_hands_a_stubborn_cid_to_the_backups_after_the_retries(make_cfg, mock_session, tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "Basic abc==")
    cfg = _scan_cfg(make_cfg, tmp_path, deferred_retries=2)
    _universe(cfg.feralfile.base_url)
    _head("https://ipfs.feralfile.com/ipfs/QmPic/img.png", 200)
    for _ in range(3):  # the scan + two retries
        _head(f"https://{PRIMARY}/ipfs/QmPic/img.png", 504)
    _head("https://ipfs.io/ipfs/QmPic/img.png", 200)
    summary = run_census(cfg, session=mock_session)
    csv_path = list((tmp_path / "census").glob("token_census_*.csv"))[0]
    rows = [r for r in csv.DictReader(csv_path.open()) if r["cid"]]
    assert all(r["public_fetch"] == f"ok:ipfs.io;{PRIMARY}:504" and r["verdict"] == "independent" for r in rows)
    assert summary.deferred["resolved_by_backup"] == 1 and summary.public_fetch_fallback_rows == 2
    assert len([c for c in responses.calls if PRIMARY in c.request.url]) == 3
