#!/usr/bin/env python3
"""Add the sale-records collection to the newest data/archive_pins_<date>.json.

    add_to_pins.py <dir of sale-record files> <YYYY-MM-DD>

Reads <dir>/index.json and each <slug>.json it lists (written by Canon's
scripts/sales_rebuild/records.py), computes each file's CID with
`ipfs add --only-hash -Q --cid-version 1` (nothing is uploaded), and writes
data/archive_pins_<date>.json: the previous file's collections, with the
sale-records collection replaced or appended.

This does not pin anything. Before the manifest built from this file is signed,
each file must be added on the archival node with the same flags, and the CID it
returns must equal the one written here (README, "Updating later").
"""
import json
import subprocess
import sys
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "data"
DESCRIPTION = (
    "Reconstructed records of what works sold for through Feral File in sales "
    "that no blockchain recorded: for each sale its price, time, buyer and "
    "seller, and the transaction that moved each edition. Each CID holds one "
    "exhibition's file, which states how it was reconstructed and what is missing."
)


def cid_of(path: Path) -> str:
    out = subprocess.run(["ipfs", "add", "--only-hash", "-Q", "--cid-version", "1", str(path)],
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    source, date = Path(sys.argv[1]), sys.argv[2]
    previous = sorted(p for p in DATA.glob("archive_pins_*.json") if p.name <= f"archive_pins_{date}.json")[-1]
    pins = json.loads(previous.read_text())
    items = []
    for entry in sorted(json.loads((source / "index.json").read_text()), key=lambda e: e["slug"]):
        path = source / entry["file"]
        if path.stat().st_size != entry["bytes"]:
            sys.exit(f"{path.name}: size differs from index.json; regenerate the files")
        items.append({"exhibition": entry["slug"], "label": f"{entry['exhibition']}: sale record",
                      "cid": cid_of(path), "bytes": entry["bytes"], "files": 1})
    collections = [c for c in pins["collections"] if c["id"] != "sale-records"]
    collections.append({"id": "sale-records", "description": DESCRIPTION, "items": items})
    out = DATA / f"archive_pins_{date}.json"
    out.write_text(json.dumps({
        "as_of": date,
        "note": (f"DRAFT for version 5. Collections of {previous.name} unchanged, plus sale-records "
                 f"({len(items)} files, feral-file/feral-file#3568). The sale-record files were pinned on the "
                 "archival node (prod-02) on 2026-12-29: each returned the CID listed here, read back byte for "
                 "byte, and was fetched again through ipfs.feralfile.com. They are not yet on a second node. "
                 "Version 5 still waits for the partner and event editions "
                 "(feral-file/feral-file#3565, #3614). Do not sign a manifest built from this file."),
        "collections": collections,
    }, indent=1, ensure_ascii=False) + "\n")
    print(out, len(items), "sale records,", sum(i["bytes"] for i in items), "bytes")


if __name__ == "__main__":
    main()
