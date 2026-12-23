# Token census

Walks every Feral File token (Ethereum and Tezos, every edition), looks at
every file its metadata names, and writes one CSV row per (token, resource).
The status page is built from that CSV. It only measures: it changes nothing
on chain, on our nodes or in our API.

For each content-addressed file it asks "if Feral File disappeared, would this
file still be retrievable?" with three signals:

| signal | how | config |
|---|---|---|
| ours | HEAD through `ipfs.feralfile.com` (it does not fetch, so 200 = our node holds the bytes) | `own_gateways[0]` |
| public fetch | HEAD through one gateway we do not operate: the Filebase primary, then a public backup for a second opinion | `public_gateways` |
| providers | delegated routing `GET /routing/v1/providers/<cid>`, our own peers subtracted | `routing_endpoints`, `own_peer_ids` |

Verdicts: `redundant` (public fetch ok and a provider that is not us),
`independent` (public fetch ok, the only known copy is ours), `ff_only` (only
our node serves it), `unreachable` (nobody serves it), `unmeasured` (a probe
was rate-limited or errored after its retries: never a gap, never a pass).

## Setup

```
cd tools/census
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export CENSUS_ETH_RPC_URL=...            # Ethereum JSON-RPC URL (contains the provider key)
export CENSUS_GATEWAY_AUTH_FILEBASE=...  # Filebase console -> Gateways -> access tokens
```

Never put either value in `config.yaml`: this repository is public.

The backup quotas are per IP address and were measured from prod-02, so run it
from there, or expect different limits elsewhere. With the primary healthy the
backups are hardly used.

## Before a run

The primary must answer 200 for a CID we do not pin:

```
curl -sI -H "x-filebase-gateway-token: $CENSUS_GATEWAY_AUTH_FILEBASE" \
  https://ff-test-vnfjcdhs9234rhiuwehb.myfilebase.com/ipfs/bafkreifjjcie6lypi6ny7amxnfftagclbuxndqonfipmb64f2km2devei4
```

401/403 means the token is wrong or revoked. 404 for a CID that exists means
the gateway is in Private mode; switch it to Public in the console. Also check
that both `routing_endpoints` answer: with only `cid.contact` left, `ff_only`
is over-counted. `own_peer_ids` must list every Feral File node, or files only
we hold look `redundant`.

## Running it

```
.venv/bin/python census.py             # about 2 hours with the primary healthy, 30+ without
.venv/bin/python census.py --resume    # continue after an interruption
```

Ctrl-C (or SIGTERM) writes a checkpoint and stops; `--resume` appends to the
same CSV without duplicates.

Everything is written under `~/.local/state/ff-census/`: the
`token_census_<UTC>.csv`, `census_summary.md`, the checkpoint, the gateway
usage counters, `<csv>.pool_events.jsonl`, and the token cache. The first run
on a machine has no cache, so it walks every exhibition (several thousand extra
API calls) and cannot warn that an exhibition lost tokens since the last run;
compare the token count with the previous census.

A `census progress:` line is logged every minute. A quiet stretch between
those lines is not a hang: when every gateway is cooling down, the census waits
rather than record files as `unmeasured`.

## Publishing a run

1. Read `census_summary.md`. Expect the primary to have served at least 95% of
   public fetches, and `unmeasured` below 1%.
2. Check `Metadata errors`. **A `tokenURI` read that the RPC endpoint
   rate-limits (`RPC HTTP 429`) is not retried and not counted as
   `unmeasured`**; the token gets one `metadata` row and no media rows, and is
   marked complete. On 2026-12-20 this hit 4,823 tokens. To scan them again,
   back up the checkpoint and the CSV, remove those tokens from `completed` in
   `census_checkpoint.json`, and run `--resume`. See
   `ops/census-2026-12-20/README.md`.
3. Re-probe `unmeasured` files with `../census-rescan/rescan-cids.py` (per CID,
   minutes), not with another census.
4. Copy the CSV to `data/census/`, then follow "Updating the page" in the
   top-level README.

## Tests

```
.venv/bin/pip install pytest responses
.venv/bin/python -m pytest tests
```

## Where it came from

Moved in 2026-12 from `token-health-monitor` in feral-file/agentic-workflows
(private) when the daily token-health service was removed. "Plan section N" in
the comments refers to `docs/plan-tiered-gateway-pool.md` and "probe plan" to
`docs/plan-artwork-independence-probe.md` there, last present at commit
`b920ec0d`.
