#!/usr/bin/env python3
"""Add the exhibition-annexes collection to data/archive_pins_<date>.json.

    add_to_pins.py <dir of signed playlists> <YYYY-MM-DD>

<dir> holds <playlist_id>.json for each parent named in parents.json and for
every section its `satellites[]` names: the signed DP-1 playlist exactly as the
feed serves it,

    curl -s https://feed.feralfile.com/api/v1/playlists/<playlist_id> -o <playlist_id>.json

The relation is read from the documents, not stated here: a section is listed
under a parent because the parent's signed playlist names it. Each file's CID is
computed with `ipfs add --only-hash -Q --cid-version 1` (nothing is uploaded).
Writes data/archive_pins_<date>.json: the collections of the newest pins file
not after <date>, with this collection replaced or appended.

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
ID = "exhibition-annexes"
FEED = "https://feed.feralfile.com/api/v1/playlists/"
DESCRIPTION = (
    "Editions Feral File minted around one of its own exhibitions, such as "
    "mementos, catalogs and the works given for burned editions, shown as "
    "sections of that exhibition's page. Each CID holds one DP-1 playlist signed "
    "by Feral File: an exhibition's own playlist, which names its sections, or "
    "one section's playlist, which names its series. A section's entry names "
    "its exhibition's playlist as `parent`."
)


def cid_of(path: Path) -> str:
    out = subprocess.run(["ipfs", "add", "--only-hash", "-Q", "--cid-version", "1", str(path)],
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def read(source: Path, playlist_id: str):
    path = source / f"{playlist_id}.json"
    raw = path.read_bytes()
    doc = json.loads(raw)
    if doc["id"] != playlist_id:
        sys.exit(f"{path.name}: the document's id is {doc['id']}")
    signed = [s for s in doc.get("signatures", []) if s.get("role") == "curator"]
    if not signed or not any(s.get("role") == "feed" for s in doc["signatures"]):
        sys.exit(f"{path.name}: expected a curator signature and the feed's")
    return path, raw, doc, max(s["ts"] for s in signed)


def entry(source: Path, playlist_id: str, exhibition: str, kind: str, parent=None) -> tuple[dict, dict]:
    path, raw, doc, signed_at = read(source, playlist_id)
    row = {"exhibition": exhibition, "kind": kind, "label": doc["title"], "playlist_id": playlist_id}
    if parent:
        row["parent"] = parent
    row |= {"series": len(doc["items"]), "playlist": FEED + playlist_id, "signed_at": signed_at,
            "cid": cid_of(path), "bytes": len(raw), "files": 1}
    return row, doc


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    source, date = Path(sys.argv[1]), sys.argv[2]
    previous = sorted(p for p in DATA.glob("archive_pins_*.json") if p.name <= f"archive_pins_{date}.json")[-1]
    pins = json.loads(previous.read_text())
    items = []
    for parent in json.loads((HERE / "parents.json").read_text())["parents"]:
        row, doc = entry(source, parent["playlist_id"], parent["exhibition"], "exhibition")
        satellites = doc.get("satellites") or []
        if not satellites:
            sys.exit(f"{parent['exhibition']}: its playlist names no section")
        items.append(row)
        for s in satellites:
            if not s["playlist"].startswith(FEED):
                sys.exit(f"{parent['exhibition']}: section {s['kind']} is not on the feed: {s['playlist']}")
            items.append(entry(source, s["playlist"][len(FEED):], parent["exhibition"], s["kind"], parent["playlist_id"])[0])
    collections = [c for c in pins["collections"] if c["id"] != ID]
    collections.append({"id": ID, "description": DESCRIPTION, "items": items})
    out = DATA / f"archive_pins_{date}.json"
    out.write_text(json.dumps({"as_of": date, "note": pins["note"], "collections": collections},
                              indent=1, ensure_ascii=False) + "\n")
    print(out, sum(1 for i in items if i["kind"] == "exhibition"), "exhibitions,",
          sum(1 for i in items if i["kind"] != "exhibition"), "sections,", sum(i["bytes"] for i in items), "bytes")


if __name__ == "__main__":
    main()
