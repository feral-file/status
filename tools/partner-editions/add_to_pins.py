#!/usr/bin/env python3
"""Add the partner-and-event-editions collection to data/archive_pins_<date>.json.

    add_to_pins.py <dir of signed playlists> <YYYY-MM-DD>

<dir> holds one file per series named in issuers.json, <series_id>.json: the
signed DP-1 playlist exactly as the feed serves it,

    curl -s https://feed.feralfile.com/api/v1/playlists/<series_id> -o <series_id>.json

The title, artist, edition count and signing time are read from each document;
who the edition was made for is read from issuers.json. Each file's CID is
computed with `ipfs add --only-hash -Q --cid-version 1` (nothing is uploaded).
Writes data/archive_pins_<date>.json: the previous file's collections, with
this collection replaced or appended.

This does not pin anything. Before the manifest built from this file is signed,
each file must be added on the archival node with the same flags, and the CID it
returns must equal the one written here (README, "Updating later").
"""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parents[1] / "data"
ID = "partner-and-event-editions"
FEED = "https://feed.feralfile.com/api/v1/playlists/"
DESCRIPTION = (
    "Editions Feral File minted for a partner or an event, in exhibitions that "
    "never had a page on feralfile.com. Each CID holds one series as a DP-1 "
    "playlist signed by Feral File: every edition with its token and its media. "
    "Issuer is who the edition was made for."
)


def cid_of(path: Path) -> str:
    out = subprocess.run(["ipfs", "add", "--only-hash", "-Q", "--cid-version", "1", str(path)],
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def item(entry: dict, source: Path) -> dict:
    path = source / f"{entry['series_id']}.json"
    raw = path.read_bytes()
    doc = json.loads(raw)
    if doc["id"] != entry["series_id"]:
        sys.exit(f"{path.name}: the document's id is {doc['id']}")
    signed = [s for s in doc.get("signatures", []) if s.get("role") == "curator"]
    if len(signed) != 1 or not any(s.get("role") == "feed" for s in doc["signatures"]):
        sys.exit(f"{path.name}: expected one curator signature and the feed's")
    if any(i.get("provenance", {}).get("type") != "onChain" for i in doc["items"]):
        sys.exit(f"{path.name}: an edition names no token")
    artists = (doc["items"][0].get("inlineManifest", {}).get("metadata", {}).get("artists") or [])
    return {
        "series_id": entry["series_id"],
        "title": doc["title"],
        "artist": ", ".join(a["name"] for a in artists) or None,
        "exhibition": entry["exhibition"],
        "issuer": entry["issuer"],
        "editions": len(doc["items"]),
        "playlist": FEED + entry["series_id"],
        "signed_at": signed[0]["ts"],
        "cid": cid_of(path),
        "bytes": len(raw),
        "files": 1,
    }


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    source, date = Path(sys.argv[1]), sys.argv[2]
    previous = sorted(p for p in DATA.glob("archive_pins_*.json") if p.name <= f"archive_pins_{date}.json")[-1]
    pins = json.loads(previous.read_text())
    items = [item(e, source) for e in json.loads((HERE / "issuers.json").read_text())["series"]]
    collections = [c for c in pins["collections"] if c["id"] != ID]
    collections.append({"id": ID, "description": DESCRIPTION, "items": items})
    out = DATA / f"archive_pins_{date}.json"
    out.write_text(json.dumps({
        "as_of": date,
        "note": ("Inputs for version 5. Version 4's collections unchanged, plus sale-records "
                 "(feral-file/feral-file#3568), partner-and-event-editions and exhibition-annexes "
                 "(feral-file/feral-file#3565) and aorist-completions (feral-file/feral-file#3614). The "
                 "sale-record files were pinned on the archival node (prod-02) on 2026-12-29 and the signed "
                 "playlists on 2026-12-30: each returned the CID listed here, read back byte for byte, and was "
                 "fetched again through ipfs.feralfile.com. The aorist-completions CIDs were already pinned "
                 "there (checked with pin ls on 2026-12-30). The archival node is the one IPFS node that holds "
                 "them; the second-node co-pin was dropped from the runbook on 2026-12-30 "
                 "(feral-file/feral-file#3614)."),
        "collections": collections,
    }, indent=1, ensure_ascii=False) + "\n")
    print(out, len(items), "playlists,", sum(i["editions"] for i in items), "editions,", sum(i["bytes"] for i in items), "bytes")


if __name__ == "__main__":
    main()
