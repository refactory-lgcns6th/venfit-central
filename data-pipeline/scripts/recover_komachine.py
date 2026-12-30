"""Offline recovery from frozen Phase 6 anchors and matching source observations.

Run python -m scripts.recover_komachine komachine:139014 --output outputs/komachine_completion
The result is an isolated sample, never a replacement for the full ER seed.
"""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

from pipeline import run_continuous as p


def recover(keys, output):
    refs, decisions = p.references(), p.archived_decisions()
    rows, report = [], {}
    started = p.v.now()
    with p.m.PACKETS.open(encoding="utf8") as stream:
        for row in map(json.loads, stream):
            key = p.version(row["source"])[0]
            if key not in keys:
                continue
            sample = p.batch.fetch(p.batch.INPUT, refs[key])
            p.require(
                not sample["block"]
                and sample["restored"]
                and all(sample["source"][k] == value for k, value in row["source"].items()),
                "source mismatch",
            )
            counts = p.complete_archive(row, sample, decisions[key])
            p.require(not counts["company_source_unavailable"], "cannot open reviewed L0 source")
            p.require(not counts["company_review_mismatch"], "company role review needs refresh")
            items = row["items"]
            report[key] = dict(
                counts,
                items=len(items),
                specs=sum(len(i["specs"]) for i in items),
                suppliers=sum(len(i["suppliers"]) for i in items),
            )
            rows.append(row)
    p.require(
        len(rows) == len(keys) and keys == report.keys(), "missing or duplicate archived listing"
    )
    run = dict(
        stage="L4",
        started_at=started,
        finished_at=p.v.now(),
        manifest_uri=p.v.DEV + "completion/" + p.v.digest(rows) + "/manifest.json",
        result_uri=p.v.DEV + "completion/" + output.name + "/results.json",
    )
    for row in rows:
        row["run"] = run
    output.mkdir(parents=True, exist_ok=False)
    with (output / "phase6.jsonl").open("x", encoding="utf8") as stream:
        for row in rows:
            stream.write(p.pack(row) + "\n")
    # Use the existing isolated PGlite load, SQL restore and evidence round-trip checks.
    ledger = SimpleNamespace(
        args=SimpleNamespace(pilot20=True, offline_verify=False), total=0, nano=0
    )
    db = p.database(rows, output / "sample.sql", ledger)
    result = dict(listings=report, new_calls=0, new_usd=0, database=db)
    (output / "results.json").write_text(p.pack(result), encoding="utf8")
    resolved = p.er.build(
        output / "sample.sql",
        output / "sample_er.sql",
        env=p.node_env(),
        expected_sha256=db["dump_sha256"],
    )
    (output / "er_results.json").write_text(p.pack(resolved), encoding="utf8")
    print(p.pack(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("listings", nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    p.require(all(k.startswith("komachine:") for k in args.listings), "Komachine only")
    recover(set(args.listings), args.output.resolve())
