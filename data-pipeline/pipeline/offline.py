"""Offline cross-check of real parsers with synthetic documents only."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from parsers.l1_parser import parse_l1
from scripts.run_l0_l2_packet import assemble

ROOT = Path(__file__).resolve().parents[1]


def run():
    paths = sorted((ROOT / "fixtures/l1").glob("*_sample.json"))
    if len(paths) != 7:
        raise ValueError("expected seven L1 samples")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE sample (listing TEXT PRIMARY KEY, packet TEXT NOT NULL)")
        for path in paths:
            sample = json.loads(path.read_bytes())
            name = path.stem.removesuffix("_sample")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            row = parse_l1(ROOT / "mappings" / f"{name}.yaml", **sample)
            if not row["evidence"] or row["listing"]["listing_id"] != sample["listing_id"]:
                raise ValueError(name)
            src = dict(
                listing=sample["listing_id"],
                url="https://example.org/" + name,
                path=path.name,
                sha256=digest,
                revision=digest,
            )
            packet = assemble(src, row, "stored", [], None, None)
            if packet["source"]["listing"] != src["listing"]:
                raise ValueError("wrong listing")
            db.execute("INSERT INTO sample VALUES (?,?)", (src["listing"], json.dumps(packet)))
        saved = list(db.execute("SELECT listing,packet FROM sample"))
        if any(json.loads(p)["source"]["listing"] != k for k, p in saved):
            raise ValueError("round-trip mismatch")
        print("Synthetic L1 to packet, SQLite round trip:", len(saved))


if __name__ == "__main__":
    run()
