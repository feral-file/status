# status.feralfile.com

What every published Feral File work's artwork media depends on, and
whether those referenced files resolve from public infrastructure right
now. A static page generated from raw check data — the public receipt for
feral-file/feral-file#3435 and #3463.

Claim boundary: the checks measure the artwork-media layer only. The
metadata link (whether each token's on-chain reference is itself
content-addressed) and rendering (whether the work plays as the artist
intended) are not yet measured. `generated_at` in status.json is the
page-build time, not the measurement time — probe dates live in the
`scope` object and each bucket's `as_of`. `tools/check_claims.py` (run by
`make build`) fails the build if any summary surface drifts past this
boundary.

## How it works

```
data/  →  build.py  →  public/
```

- `data/bitmark_exhibitions_<date>.json` — per-exhibition migration totals
  for the Bitmark-era exhibitions (bucket 3).
- `data/bitmark_chain_enumeration_<date>.csv` — every work still on the
  Bitmark chain, one row per work.
- `data/bitmark_series_media_<date>.csv` — one CDN probe per series
  (editions of a series share media files).
- `data/census/token_census_*.csv` — output of the token census
  (`tools/census/`).
  Optional: until the first census lands, buckets 1 and 2 render as
  "census in progress". Two shapes: schema 2 (2026-09 on; a `verdict`
  column per file — `redundant` / `independent` / `ff_only` /
  `unreachable` / `unmeasured`, from our own gateway + one gateway we do not
  operate — a dedicated Filebase gateway, public gateways as backups; the
  `public_fetch` cell names the host — + delegated-routing providers) and schema 1 (older; one
  `<gateway>_ok` column per gateway, bucketed on `ipfs_io_ok`). `build.py`
  detects the shape by the `verdict` column; `unmeasured` renders as its
  own state and is never folded into a gap or a pass. Re-probe a schema 2
  census's `unmeasured` files with `tools/census-rescan/rescan-cids.py`
  (CID-level, resumable, minutes not hours).
- `data/witness/holdings_*.json` — witness entries: for one address at one
  block, what each public reader says it holds, the set differences, and the
  chain's own answer on a sample and on every disagreement; signed by whoever
  ran the check. Produced and signed by `tools/witness/` (schema there). The
  `.lists.json` siblings carry the readers' full lists. These publish on
  their own site, witness.feralfile.com, built by `build_witness.py` from the
  same repository (see Deployment); the status page only points there.
- `data/updates.json` — dated changelog entries; rendered on the page and
  as `feed.xml` (RSS).

`build.py` (stdlib only, Python ≥ 3.11) cross-checks the per-work CSV
against the totals file and refuses to build on a mismatch. No number on
the page is typed by hand.

```
make build    # regenerate public/
make serve    # preview at http://localhost:8321
```

## Updating the page

1. Drop new dated data files into `data/` (the build picks the newest of
   each kind by filename).
2. Add an entry to `data/updates.json` saying what changed.
3. `make build`, review, commit, push. Deployment publishes `public/`.

## Publish-day checklist

1. Re-run the Bitmark enumeration (works in `payment`/`processing` swap
   states can flip to `complete` at any time — confirmed by Hieu,
   feral-file#3463, 2026-08-04) and drop the fresh CSVs into `data/`.
2. `make build`, review, push.

## Deployment

Cloudflare Pages (same pattern as docs.feralfile.com): build command
`python3 build.py`, output directory `public`, custom domain
`status.feralfile.com`.

witness.feralfile.com is a second Pages project on the same repository:
build command `python3 build_witness.py`, output directory `public-witness`.
Both projects rebuild on every push to `main`.

## Fonts

Type roles and colors follow `feralfile-client/design/web.tokens.json`.
PP Mori is licensed and not committed here; the CSS falls back to
Helvetica until the deploy wires the hosted fonts.

## The Feral File Archive Registry

`contracts/FeralFileArchiveRegistry.sol` — the on-chain pointer to
`archive-manifest.json` (built by `tools/build_archive_manifest.py`). Root on
Ethereum, data on IPFS — the same pattern as the Bitmark blockchain archive.
Red-teamed 2026-08-04 (fresh-context adversarial audit + external passes);
history is held in contract storage, CIDs are validated on write, and the
manifest names the registry's own address so clones can't impersonate it.

Deploy runbook (rehearse the WHOLE thing on Sepolia against a test Safe
first — it retires every Transaction Builder unknown for ~nothing):

1. Compile with **exactly 0.8.24** (pragma is pinned). Note the long
   compiler version, optimizer setting + runs, and EVM version — Etherscan
   verification needs them character-exact. Remix defaults optimizer OFF.
2. Deploy from a **hardware wallet**, mainnet. Do steps 2-5 in one sitting:
   until the Safe owns the contract, the deployer key is a single point of
   failure.
3. Verify the source on Etherscan (single file, MIT, the settings from
   step 1).
4. `transferOwnership(<Feral File Safe — must already exist on mainnet>)`,
   then from the Safe (Transaction Builder) call `acceptOwnership()`
   (selector `0x79ba5097` if the ABI doesn't auto-load).
5. Confirm `owner()` = the Safe and `pendingOwner()` = zero address.
6. Write `data/registry.json`: `{"chain": "eip155:1", "address": "0x…",
   "runtime_code_hash": "0x…"}`. **The CID signed in step 7 MUST come from
   this post-deploy rebuild** — a manifest with `"address": null` must never
   go on-chain (a clone could point at the same CID). The draft CID from
   before deployment is for rehearsal only.
   Rebuild the manifest (now names its own registry), then on the archival
   node: `ipfs add -Q --cid-version 1 archive-manifest.json` — exactly those
   flags; different flags give a different CID for identical bytes.
7. From the Safe: `setManifest(<cid>)`. The Safe's first act is the
   authoritative publish.
8. Publish the address: on this page, in `status.json`, in `llms.txt` — only
   after step 5. The loop must close in both directions (page → address,
   manifest → address) or a $5 byte-identical clone is indistinguishable.

Post-audit additions (2026-08-04, two external adversarial passes folded):

- Before `setManifest`, fetch the manifest CID back through an INDEPENDENT
  public gateway and byte-compare against the local file — a valid CID does
  not prove the right bytes were pinned.
- After deploy, archive the full build package in `contracts/build/`:
  Standard JSON compiler input/output, exact compiler build, creation +
  runtime bytecode, runtime code hash, deploy tx + receipt. Etherscan is
  publication, not the twenty-year archive.
- Record the runtime code hash in `data/registry.json` — the registry's
  identity is the tuple (chain, address, code hash), not the address alone.
- Owner is the Feral File custody Safe (decided 2026-08-04: one Safe, one
  institutional identity — easier internally and for the outside world).
  Consequence: any module/guard ever added to that Safe also touches the
  Archive's authority. Review and snapshot the config before transfer
  (owners, threshold, modules, guards), and re-review on any config change.
- Copy the Safe address from the Safe UI, never retype it; confirm
  `pendingOwner()` reads exactly the Safe in the same sitting — a mistyped
  but live address could accept the transfer.
- Review the Solidity known-bugs list for the exact compiler at deploy time;
  pinned ≠ automatically safe.

Updating later (a revision):

1. `data/previous-manifest.txt` holds the CID that is ON CHAIN now — read it
   back with `historyAtVersion(version())`, never assume the last build was
   published. A build that never got its two signatures is a draft: leave it
   in git history and chain the next build to the on-chain CID (the
   2026-08-16 build was superseded this way on 2026-09-29).
2. Drop the new inputs into `data/` (`archive_pins_<date>.json` for anything
   beyond the Bitmark-era series; the builder takes the newest by name),
   rebuild, `ipfs add -Q --cid-version 1` on the archival node (prod-02,
   through the tunnel; `tools/ipfs-pin/README.md`); the CID it returns must
   equal the one computed locally with `--only-hash`. prod-02 is the one IPFS
   node: the second-node co-pin was dropped on 2026-12-30
   (feral-file/feral-file#3614), so the copies off that node are its
   scheduled S3 Glacier Deep Archive export and, for the manifest and the
   JSON records, git.
3. Independent byte check before signing: public gateways (ipfs.io,
   dweb.link) have refused all fetches since 2026-09 ("service worker
   gateway only"), and with ff-pin-1 retired there is no third node, so the
   check is a fetch of `https://ipfs.feralfile.com/ipfs/<cid>` (prod-02's
   public gateway, not the tunnel that did the add) from a second machine,
   compared byte-for-byte against `data/archive-manifest.json`. A 200 proves
   the blocks are on the node, not that they are pinned: the gateway serves
   anything in the blockstore, and prod-02 runs without automatic GC, so an
   unpinned block keeps answering 200. **Never run `ipfs repo gc` on prod-02**
   (a 200 gateway response does not prove blocks would survive GC). The pin
   check is `ipfs pin ls --type=recursive <cid>` through the tunnel.
4. Safe Transaction Builder → `setManifest(<cid>)`, two signatures. A
   ready-to-load batch file per revision lives beside the contract
   (`contracts/setManifest-<date>.safe-tx.json`, raw calldata next to it).
5. After execution: `data/published.json` (version, CID, date), rebuild and
   deploy the page, close the card. Then feralfile.com/archive: in
   feral-file/ff3, `node scripts/archive.mjs`, commit `data/archive.json`,
   release and deploy (ff-deploy `scripts/ff3/ship.sh`). Until then every ff3
   release fails its archive check, by design: the page names the version it
   lists and never ships one the registry has moved past.

Every prior CID stays readable on-chain via `historyAt(i)` — not only in
event logs.

If the Safe is ever lost the contract freezes read-only at the last CID:
the intended failure mode. Assets force-sent to the contract are stuck by
design; it holds nothing.
