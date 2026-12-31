#!/usr/bin/env python3
"""Add the aorist-completions collection to data/archive_pins_<date>.json.

    add_to_pins.py <YYYY-MM-DD>

Reads items.json beside this file and writes data/archive_pins_<date>.json: the
collections of the newest pins file not after <date>, with this collection
replaced or appended. It computes nothing and uploads nothing: the CIDs were
pinned on the archival node before they were listed, and items.json says where
each number came from. Check each with `ipfs pin ls --type=recursive <cid>`
through the tunnel before the manifest built from this file is signed.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parents[1] / "data"
ID = "aorist-completions"
DESCRIPTION = (
    "The media and metadata of three works by Andrés Reisinger that Feral File "
    "minted on Ethereum in October 2024 at the artist's request, completing two "
    "releases Aorist began: Garden of Impatience, Take Over Miami and Take Over "
    "Madrid. Each CID holds one part of one work, named in its label."
)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    date = sys.argv[1]
    previous = sorted(p for p in DATA.glob("archive_pins_*.json") if p.name <= f"archive_pins_{date}.json")[-1]
    pins = json.loads(previous.read_text())
    items = json.loads((HERE / "items.json").read_text())["items"]
    collections = [c for c in pins["collections"] if c["id"] != ID]
    collections.append({"id": ID, "description": DESCRIPTION, "items": items})
    out = DATA / f"archive_pins_{date}.json"
    out.write_text(json.dumps({"as_of": date, "note": pins["note"], "collections": collections},
                              indent=1, ensure_ascii=False) + "\n")
    print(out, len(items), "CIDs,", sum(i["bytes"] for i in items), "bytes")


if __name__ == "__main__":
    main()
