"""Process integrated_data CSV manifests and objects incrementally."""

import argparse
import csv
import gzip
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.dry_run import bind
from l2.engine import Engine
from parsers.l1_parser import load_mapping, parse_l1
from scripts.run_l0_to_l2 import DETAIL_KINDS, detail_refs, digest, documents, require
from scripts.run_l0_to_l2 import originals as originals

BASE = Path(__file__).resolve().parents[1]


def rows(root, name, required):
    csv.field_size_limit(2**31 - 1)  # Windows Python 3.12 uses a C long.
    with (root / name).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        require(set(required) <= set(reader.fieldnames or ()), "invalid header: " + name)
        for row in reader:
            require(None not in row and None not in row.values(), f"{name}:{reader.line_num}")
            yield row


def index(root, *, include_details=False):
    products = {r["상품"]: r for r in rows(root, "products.csv", ["상품"])}
    files = {}
    for r in rows(root, "objects.csv", ["SHA256", "경로"]):
        h = r["SHA256"]
        require(files.setdefault(h, r)["경로"] == r["경로"], "conflicting paths: " + h)
    links = defaultdict(list)
    for r in rows(root, "references.csv", ["상품", "분류", "SHA256", "URL"]):
        key = r["상품"]
        category = "gobiz_detail" if key.lower().startswith("gobizkorea:") else "page"
        if r["분류"] == category or include_details and r["분류"] in DETAIL_KINDS:
            links[key].append(r)
    return products, links, files


def sales_result(row, revision):
    engine = Engine(row, revision)
    batch = bind(engine)
    decisions, new_items = (), ()
    if batch.bindings:
        out = engine.run([b.sale for b in batch.bindings])
        require(out.decisions, "no decisions")
        decisions = out.decisions
        new_items = [item.decision.decision_id for item in out.new_items]
        for d in decisions:
            require(not d.inherited_hold_refs or d.status == "held", "lost hold")
            require(not d.pre_quote_recommendation_allowed, "unexpected recommendation")

    # Store the shared input scope once, including for unsupported listings.
    def encode(obj):
        fields = vars(obj).copy()
        if "input_ref" in fields:
            require(fields.pop("input_ref") == engine.scope, "wrong scope")
        return fields

    result = dict(
        input_ref=engine.scope,
        holds=batch.holds,
        decisions=decisions,
        unsupported_reason=batch.unsupported_reason,
        new_item_decision_ids=new_items,
    )
    if engine.scope.source_id == "komachine":
        # Keep company translations as listing evidence, independent of sales and vendor roles.
        translations = defaultdict(dict)
        for eid, ev in engine.ev.items():
            if ev["rule_id"] not in ("company_name", "company_locale"):
                continue
            if not isinstance(ev.get("raw_value"), str) or ev["notation"] != "ordinary":
                continue
            entry = translations[ev["document_id"], ev["locator"]["parent_ref"]]
            field = ev["rule_id"].removeprefix("company_")
            entry[field] = ev["raw_value"]
            entry[field + "_evidence_id"] = eid
        result["company_names"] = [entry for entry in translations.values() if "name" in entry]
    return json.dumps(result, default=encode, ensure_ascii=False)


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY, started TEXT DEFAULT CURRENT_TIMESTAMP, root TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS versions(
    listing TEXT, sha256 TEXT, url TEXT, path TEXT, revision TEXT, l1 TEXT, l2 TEXT,
    PRIMARY KEY(listing, sha256, url));
CREATE TABLE IF NOT EXISTS events(
    run INTEGER, listing TEXT, reference TEXT, status TEXT, stage TEXT, error TEXT);
CREATE VIEW IF NOT EXISTS decisions AS
    SELECT listing, sha256, url, json_extract(l2, '$.input_ref.revision') AS revision,
           d.value AS decision FROM versions, json_each(l2, '$.decisions') AS d;
CREATE TABLE IF NOT EXISTS media_refs(
    ref TEXT PRIMARY KEY, listing TEXT, parent_sha256 TEXT, media_sha256 TEXT, record TEXT);
CREATE VIEW IF NOT EXISTS media_candidates AS
    SELECT m.*, v.url, v.revision AS document_revision,
           json_extract(v.l2, '$.input_ref.revision') AS input_revision
    FROM media_refs m LEFT JOIN versions v
    ON m.listing=v.listing AND m.parent_sha256=v.sha256 AND m.media_sha256 IS NOT NULL;
"""


def import_media_refs(db, path):
    # Only the recorded parent can identify a version. Keep inferred links in the ledger.
    with gzip.open(path, "rt", encoding="utf-8-sig") as stream, db:
        db.execute("DELETE FROM media_refs")
        for line_no, line in enumerate(stream, 1):
            item = json.loads(line)
            raw = item["raw"]
            parent = raw.get("상위 해시") if item.get("parent_status") == "기록" else None
            require(item["ref"] and item["product"], f"invalid media reference at {line_no}")
            media = raw.get("SHA256") or None
            require(
                not media or re.fullmatch("[0-9a-f]{64}", media), f"invalid media hash at {line_no}"
            )
            db.execute(
                "INSERT INTO media_refs VALUES (?,?,?,?,?)",
                (item["ref"], item["product"], parent, media, line.strip()),
            )
        require(db.execute("SELECT 1 FROM media_refs LIMIT 1").fetchone(), "empty media ledger")


def run(root, output, media_refs=None):
    with closing(sqlite3.connect(output)) as db:
        db.executescript(SCHEMA)
        run_id = db.execute("INSERT INTO runs(root) VALUES (?)", (str(root.resolve()),)).lastrowid
        db.commit()
        counts = Counter(
            listings=0,
            new=0,
            changed=0,
            duplicate=0,
            retry=0,
            l1=0,
            l2=0,
            unsupported=0,
            decisions=0,
            failed=0,
        )
        mappings = {}
        supported = {p.stem for p in (BASE / "mappings").glob("*.yaml")}

        def event(key, ref, status, stage, error=None):
            counts[status] += 1
            with db:
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?,?,?)",
                    (run_id, key, json.dumps(ref, ensure_ascii=False), status, stage, error),
                )

        if media_refs is not None:
            try:
                import_media_refs(db, media_refs)
            except Exception as exc:
                event("", {"path": str(media_refs)}, "failed", "media_refs", repr(exc))
        counts["media_refs"] = db.execute("SELECT count(*) FROM media_refs").fetchone()[0]
        try:
            products, links, files = index(root, include_details=True)
        except Exception as exc:
            event("", {}, "failed", "index", repr(exc))
            products, links, files = {}, {}, {}

        for key in sorted(products.keys() | links.keys()):
            counts["listings"] += 1
            source, _, number = key.partition(":")
            mall = source.lower()
            if not number or key not in products:
                event(key, {}, "failed", "L0", "invalid or missing product")
                continue
            if mall not in supported:
                event(key, {}, "unmapped", "L0")
                continue
            primary_refs = [r for r in links[key] if r["분류"] not in DETAIL_KINDS]
            if not primary_refs:
                event(key, products[key], "failed", "L0", "missing reference")
                continue
            seen = set()
            for ref in sorted(primary_refs, key=lambda r: r.get("관측 시각", "")):
                h, url = ref["SHA256"], ref["URL"]
                if ref.get("상태") not in (None, "", "확보"):
                    event(key, ref, "unavailable", "L0")
                    continue
                identity = (key, h, url)
                if identity in seen:
                    event(key, ref, "duplicate", "L0")
                    continue
                seen.add(identity)
                stage = "L0"
                try:
                    require(h and url.strip(), "missing hash or URL")
                    if mall not in mappings:
                        mappings[mall] = load_mapping(
                            BASE / "mappings" / (mall + ".yaml"), strict=True
                        )
                    cached = db.execute(
                        "SELECT revision,CASE WHEN l2 IS NULL THEN l1 END,path,"
                        "json_extract(l1,'$.source.mapping_version') FROM versions "
                        "WHERE listing=? AND sha256=? AND url=?",
                        identity,
                    ).fetchone()
                    # The baseline reader recognizes Gobiz by its original case.
                    reader_key = "GobizKOREA:" + number if mall == "gobizkorea" else key
                    args = root, {reader_key: [ref]}, files, reader_key
                    require(h in files, "missing object index: " + h)
                    path = files[h]["경로"]
                    require(not ref.get("통합경로") or ref["통합경로"] == path, "path mismatch")
                    details = detail_refs(ref, links[key], files)
                    docs = list(documents(*args, mall, details=details))
                    require(docs, "no documents")
                    revision = digest(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode())
                    refresh = cached and (
                        cached[0] != revision or cached[3] != mappings[mall]["version"]
                    )
                    if cached:
                        require(cached[2] == path, "object path changed")
                    if cached and not refresh:
                        saved = cached[1]
                        if saved is None:
                            event(key, ref, "duplicate", stage)
                            continue
                        counts["retry"] += 1
                        stage = "L1"
                        row = json.loads(saved)
                    else:
                        stage = "L1"
                        row = parse_l1(mappings[mall], docs, listing_id=key, strict=True)
                        require(
                            str(row["listing"]["source_listing_key"]) == number,
                            "listing ID mismatch",
                        )
                        prior = (
                            cached
                            or db.execute(
                                "SELECT 1 FROM versions WHERE listing=?", (key,)
                            ).fetchone()
                        )
                        if not cached:
                            with db:
                                db.execute(
                                    "INSERT INTO versions VALUES (?,?,?,?,?,?,NULL)",
                                    (
                                        *identity,
                                        path,
                                        revision,
                                        json.dumps(row, ensure_ascii=False),
                                    ),
                                )
                        event(key, ref, "changed" if prior else "new", stage)
                        counts["l1"] += 1
                    stage = "L2"
                    result = sales_result(row, revision)
                    with db:
                        # Replace both layers together only after L2 succeeds on the new mapping.
                        db.execute(
                            "UPDATE versions SET revision=?,l1=?,l2=? WHERE listing=? AND sha256=? AND url=?",
                            (revision, json.dumps(row, ensure_ascii=False), result, *identity),
                        )
                    data = json.loads(result)
                    counts["decisions"] += len(data["decisions"])
                    counts.update(d["status"] for d in data["decisions"])
                    counts["unsupported"] += int(bool(data["unsupported_reason"]))
                    event(key, ref, "l2", stage)
                except Exception as exc:
                    event(key, ref, "failed", stage, repr(exc))
            if not seen:
                event(key, products[key], "failed", "L0", "no acquired reference")
        with db:
            db.execute("UPDATE runs SET summary=? WHERE id=?", (json.dumps(counts), run_id))
        return dict(run=run_id, **counts)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True, help="SQLite file reused across runs")
    cli.add_argument("--media-refs", type=Path, help="existing 상품별참조.jsonl.gz snapshot")
    args = cli.parse_args()
    summary = run(args.root, args.output, args.media_refs)
    print(json.dumps(summary))
    sys.exit(int(bool(summary["failed"])))
