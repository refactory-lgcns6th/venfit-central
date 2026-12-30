"""Residual v2.1 batch. Only 'run' can use the transport, including after restart."""

import argparse
import json
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from l4 import v2_batch as b
from l4.v2 import ROOT, digest, filehash, now, pack, read, require

NAME = "l4v2_full"
DIR = ROOT / "validation" / NAME
MAN = DIR / "manifest.json"
RESULT = DIR / (NAME + "_results.json")
SQL = ROOT / "outputs" / NAME / b.SQL.name
OLD = b.DIR
LIMIT, CAP = 6000, 4_500_000_000


def remaining():
    # The frozen input file contains all eligible records, even those without an index.
    old, result = read(b.MAN), read(b.RESULT)
    require(
        filehash(b.MAN)
        == result["manifest_sha256"]
        == "51b7871b065b6d64666fa901d573e4b14f271b331a8a7243dc8a85e9fad75afd",
        "baseline",
    )
    require(old["contract"] == b.contract(), "batch contract drift")
    for mod in (b, b.units):
        path = Path(mod.__file__)
        require(filehash(path) == result["versions"][path.name], path.name)
    for name, h in result["hashes"].items():
        require(filehash(b.SQL if name == b.SQL.name else OLD / name) == h, name)
    require(filehash(b.prior.DDL) == result["main"]["database"]["ddl_sha256"], "DDL")
    with b.POP.open("rb") as f:
        eligible = {r["listing"]: r for r in map(json.loads, f) if not r["exclude"]}
    existing = set(old["main"])
    keys = sorted(eligible.keys() - existing, key=lambda k: eligible[k]["rank"])
    require(
        len(eligible) == len({r["sha256"] for r in eligible.values()}) == 4273
        and len(keys) == 2273
        and len(existing) == 2000
        and existing == {k for k, r in eligible.items() if "position" in r}
        and not eligible.keys() & set(old["pilot"]),
        "partition",
    )
    refs = {}
    with b.INPUT.open("rb") as f:
        while True:
            pos = f.tell()
            raw = f.readline()
            if not raw:
                break
            s = json.loads(raw)
            src = s["source"]
            k = src["listing"]
            if k in old["refs"]:
                continue
            r = eligible[k]
            require(
                k not in refs
                and not r["block"]
                and not s["block"]
                and s["restored"]
                and s["group"] == "main"
                and s["packet_sha256"] == r["packet"]
                and all(
                    src[a] == r[a] for a in ("listing", "sha256", "revision", "url", "path", "mall")
                )
                and len(s["groups"]) == r["parts"]
                and not b.CONTACT.search(src["url"])
                and all(
                    g and not any(b.CONTACT.search(s["sources"][i]["text"]) for i in g)
                    for g in s["groups"]
                ),
                "unsafe input " + k,
            )
            refs[k] = [pos, sha256(raw[:-1]).hexdigest()]
    require(set(keys) == refs.keys(), "incomplete input")
    print("remaining", len(keys), Counter(eligible[k]["mall"] for k in keys), flush=True)
    return old, dict(
        main=keys,
        refs=refs,
        workers=16,
        repair_list=keys,
        limits=[LIMIT, CAP],
        selection_sha256=digest([eligible[k] for k in keys]),
        baseline=filehash(b.RESULT),
    )


def run(m):
    ledger, done, journal = b.state(m, True)
    require(
        all(t["listing"] in m["refs"] and t["group"] == "main" for t in ledger.attempts),
        "foreign request",
    )
    m.setdefault("main_start", now())
    b.save(MAN, m)

    def worker(k):
        if not ledger.halt:
            return b.process(m, k, "main", ledger)

    # Persist in completion order. Export always uses the fixed manifest order.
    with ThreadPoolExecutor(m["workers"]) as pool:
        pending = [pool.submit(worker, k) for k in m["main"] if k not in done]
        for task in as_completed(pending):
            row = task.result()
            if row and not (row["failures"] and ledger.halt):
                done[row["listing"]] = journal.add(row)
                if len(done) % 50 == 0 or len(done) == 16:
                    print(now(), len(done), ledger.summary(), flush=True)
    m["pending"] = sorted(m["refs"].keys() - done.keys())
    m["failed"] = {
        k: r["failures"] for k, ref in done.items() if (r := b.fetch(journal.path, ref))["failures"]
    }
    m["usage"] = ledger.summary()
    if not m["pending"]:
        m.setdefault("main_end", now())
    b.save(MAN, m)
    print(m["usage"], "pending", len(m["pending"]), "failed", m["failed"], flush=True)
    require(not m["pending"] and not ledger.halt, ledger.halt or "pending")


def replay_batch(m, directory, total, rows):
    with patch.object(b, "DIR", directory):
        ledger, done, journal = b.state(m, False)
        holds = b.review_holds()
    previous = directory == OLD
    require(set(done) == set(m["main"] + m.get("pilot", [])), "missing decisions")
    stats, units = defaultdict(Counter), Counter()
    matched, failures = set(), {}
    start, quotes = len(rows), 0
    for k in m["main"]:
        s = b.fetch(b.INPUT, m["refs"][k])
        row = b.process(m, k, "main", ledger)
        saved = b.fetch(journal.path, done[k])
        require(digest(row) == saved["checksum"] and not row["block"], "decision drift " + k)
        if row["failures"]:
            failures[k] = row["failures"]
        matched.update(b.apply_holds(row, holds))
        quotes += b.audit_row(s, row)
        mall = s["source"]["mall"]
        for target in (stats, total):
            for key in ("total", mall):
                b.count_row(target[key], row)
        p = b.packet(m, s, row)
        if p:
            require(p["schema_version"] == "phase6-l4-1.0", "packet schema")
            rows.append(p)
            for item in p["items"]:
                for spec in item["specs"]:
                    product = spec["product_spec"]
                    unit = product["spec_data"].get("unit")
                    units[
                        unit or ("범주" if product["spec_type"] == "text" else "무단위 수치")
                    ] += 1
    calls = [t for t in ledger.attempts if t["group"] == "main"]
    require(
        ledger.seen == {t["hash"] for t in calls}
        and {t["listing"] for t in calls} == set(m["main"])
        and matched == set(holds)
        and sum(units.values()) == stats["total"]["spec"],
        "coverage",
    )
    if previous:
        with (OLD / "phase6.jsonl").open("rb") as f:
            original = list(map(json.loads, f))
        require(original == rows[start:] and not failures, "old packet drift")
        rows[start:] = original
    else:
        require(
            len(calls) == len(ledger.attempts)
            and failures == m["failed"]
            and not m["pending"]
            and ledger.cost <= CAP
            and len(calls) <= LIMIT,
            "residual drift",
        )
        require(
            all(m["usage"][k] == value for k, value in ledger.summary().items() if k != "limit"),
            "request accounting drift",
        )
    usage = dict(
        calls=len(calls),
        statuses=Counter(t["status"] for t in calls),
        tokens=[sum(t.get("usage", [0] * 3)[i] for t in calls) for i in range(3)],
        settled_nano=sum(t.get("price", 0) for t in calls),
        reserved_nano=sum(t["reserve"] for t in calls if "price" not in t),
        stages=Counter(str(t["stage"]) for t in calls),
        peak=max(t["concurrency"] for t in calls),
        retries=sum(t["try"] > 1 for t in calls),
        extended=sum(t["o"] > b.OUTPUTS[t["stage"] - 1] for t in calls),
    )
    print(
        directory.name, "replayed", len(m["main"]), "packets", len(rows) - start, usage, flush=True
    )
    return dict(
        stats=stats, units=units, quotes=quotes, failures=failures, holds=holds, usage=usage
    )


def export(old, m, verify):
    require(m.get("main_end") and not m["pending"], "batch incomplete")
    require(verify or not RESULT.exists(), "already exported, use replay")
    total, rows = defaultdict(Counter), []
    before = replay_batch(old, OLD, total, rows)
    with patch.multiple(b, LIMIT=LIMIT, CAP=CAP, NAME=NAME, RESULT=RESULT):
        after = replay_batch(m, DIR, total, rows)
    # Phase 6 accepts one run per manifest. Leave evidence and item identities untouched.
    run = dict(
        rows[-1]["run"],
        started_at=old["main_start"],
        manifest_uri="s3://venfit-l4v21-development-only/full/" + filehash(MAN) + "/manifest.json",
    )
    path = DIR / "phase6.jsonl"
    with path.open("rb" if verify else "wb") as f:
        for p in rows:
            p["run"] = run
            if verify:
                require(f.readline() == pack(p).encode() + b"\n", "packet drift")
            else:
                b.line(f, p)
        if verify:
            require(not f.read(1), "extra packet")
    calls = before["usage"]["calls"] + after["usage"]["calls"]
    print("PGlite", len(rows), filehash(path), flush=True)
    db = b.db_run(rows, calls, SQL, verify)
    runs = db["primary"]["runs"]
    require(
        len(runs) == 3
        and len({x["snapshot_sha256"] for x in runs}) == 1
        and all(a == z for a, z in db["tableHashes"].values()),
        "snapshot drift",
    )
    counts = db["restore"]["counts"]
    for key, table in [
        ("loaded", "listing"),
        ("sale", "listing_item"),
        ("spec", "product_spec"),
        ("vendor", "supply_relation"),
    ]:
        require(total["total"][key] == counts[table], table)
    require(
        total["total"]["fixed"] == 4273
        and len(db["restore"]["next"]) == len(counts)
        and counts["evidence"]
        == sum(counts[t] for t in ("listing_item", "product_spec", "supply_relation")),
        "coverage",
    )
    result = dict(
        stats=total,
        previous=before,
        remaining=after,
        database=db,
        hashes={
            p.name: filehash(p)
            for p in (
                MAN,
                DIR / "requests.jsonl",
                DIR / "decisions.jsonl",
                path,
                SQL,
                Path(__file__),
            )
        },
    )
    if verify:
        require(digest(result) == digest(read(RESULT)), "replay drift")
    else:
        b.save(RESULT, result)
    print(
        "verified" if verify else "exported",
        counts,
        db["dump_sha256"],
        db["restore"]["snapshot_sha256"],
    )


def cli():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["check", "run", "export", "replay"])
    cmd = parser.parse_args().command
    DIR.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(DIR)
    with patch.object(b, "DIR", DIR), b.exclusive():
        old, fixed = remaining()
        m = read(MAN) if MAN.exists() else fixed.copy()
        require(all(m[k] == x for k, x in fixed.items()), "manifest drift")
        if cmd in ("check", "run"):
            b.gate_a()
            print("shared document changes", b.check(old, True), flush=True)
            if cmd == "check":
                return
            require(not RESULT.exists() and not m.get("main_end"), "already finished")
            with patch.multiple(b, LIMIT=LIMIT, CAP=CAP):
                return run(m)
        with b.offline():
            export(old, m, cmd == "replay")


if __name__ == "__main__":
    cli()
