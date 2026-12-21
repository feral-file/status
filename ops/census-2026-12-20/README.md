# Census 2026-12-20: the run, the re-scans, and the two hand corrections in its CSV

*Recorded 2026-12-20. Run: agentic-workflows image `token-health-f6367b711223`
on prod-02, `docker compose run … census`, 2026-12-20 16:24 → 18:24 UTC (2.0 h),
then three `census-resume` passes. Published CSV:
`data/census/token_census_20261220T162440Z.csv`. The raw CSV is the first
commit of this change; the corrections below are the second.*

## The run

| | raw run (after re-scans) | published CSV |
|---|---|---|
| tokens | 35,499 | 35,433 |
| rows | 107,710 | 107,646 |
| metadata errors | 67 | 0 |
| verdict redundant / independent | 49,432 / 22,580 | 49,434 / 22,580 |
| ff_only / unreachable / unmeasured | 0 / 0 / 0 | 0 / 0 / 0 |
| public fetch | Filebase 72,012, fail 0 | + 2 rows Pinata (hand-measured, below) |

Primary usage 19,645 requests / 16.0 MB of headers across the run and the
three passes. No 429 from any gateway, no deferred reference, no circuit
opened. `census_summary_final_pass.md` is the summary the last pass wrote.

Change in population since 2026-09-09 (34,923 works): + 512 Most Valuable
Painting (exhibition `c4dd7f23…`, contract `0xd1b52bee…`), − 2 CRAWL tokens
burned in a merge since then.

## 4,823 tokenURI reads rate-limited by the RPC endpoint, re-scanned

The first pass ended with 4,857 tokens carrying a single `metadata` row and
no media rows: 4,823 `tokenURI read failed: RPC HTTP 429`, 33 reverts, 1
unparseable token id. The checker makes one `eth_call` per token and does not
retry a 429 from the RPC endpoint; it marks the token complete. The summary
reports these only as "Metadata errors" and still prints `unmeasured=0`, so
the acceptance line in ff-deploy `OPERATION.md` passes.

`census-resume` re-scans any token missing from the checkpoint. For each pass
the checkpoint and CSV were backed up on prod-02
(`/srv/ff-prod/token-health/census/backup-<stamp>/`), the tokens whose row
said `RPC HTTP 429` were removed from `census_checkpoint.json`, and
`census-resume` ran:

| pass | started (UTC) | tokens re-scanned | still 429 after |
|---|---|---|---|
| 1 | 2026-12-20 19:25 | 4,823 | 920 |
| 2 | 2026-12-20 21:58 | 920 | 5 |
| 3 | 2026-12-21 03:22 | 5 | 0 |

33 of the re-scanned tokens turned out to revert (burned CRAWL tokens whose
first read had been rate-limited), which is why reverts went from 33 to 66.

Checker follow-up (agentic-workflows): retry an RPC 429 with a cooldown, as
gateway 429s already are, and count a token whose `tokenURI` read ended in a
transport or rate-limit error as `unmeasured` in the summary.

## The 67 tokens the run could not read, and what was done

### 66 × CRAWL tokens burned in on-chain merges: dropped from the CSV

Same case as 2026-09-09 (`../cdn-retirement-phase2/census-2026-09-09/README.md`):
the API still lists burned merge inputs as artworks with the zero address as
owner. The 64 ids of 9/9 are all among the 66. The two new ones (`…383815`,
`…383840`) had media rows on 9/9; the API now shows the zero address as their
owner, `tokenURI()` reverts, and `totalSupply` is 478 (479 on 9/9: two burned,
one minted). Their 66 rows were removed; ids in
`crawl_burned_66_token_ids.txt`. The follow-up asked for on 9/9 (exclude
zero-owner artworks from the census universe) is still open.

### 1 × For Your Eyes Only #96 (`0x6DBa1302…`): measured by hand

Same case as 9/9: the token id is stored in hex without a `0x` prefix and the
checker cannot parse it. Measured 2026-12-21 from a machine outside prod-02:

- `tokenURI(58715691114557290052923369262590057385049903455696195926578851682062958379139)`
  → `https://ipfs.bitmark.com/ipfs/QmRB42NjEJdqoHXGDSWmY4xk5ZhVq8sssKPChYc3WNFWYo/metadata.json`
  (200 through ipfs.feralfile.com).
- image `QmSRWeedw93yZXJXrSeXCABnWLAcmhCVgGU4L8bLip6Em2` and animation
  `QmP9L9Jr4wZUjsesKa9kvEVBToX3BQiycVHEsxi4TVH6E6`: ipfs.feralfile.com 200,
  gateway.pinata.cloud 200 (ipfs.io and dweb.link answered 429),
  delegated-ipfs.dev lists 5 providers, none of them our node → `redundant`.

The three rows are marked by `public_fetch = ok:gateway.pinata.cloud`.

## Not needed this time

CRAWL MULTI LEVEL[043,105] (`…383764`), hand-fixed on 9/9, now reads on
chain: `tokenURI` returns `ipfs://QmfK7Mj…/…383764` and the census measured
its two files itself.
