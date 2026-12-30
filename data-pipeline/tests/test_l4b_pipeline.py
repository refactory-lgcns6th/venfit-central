"""Offline by default. --pilot, --remaining, then --replay (local DB only)."""

import csv
import json
import os
import subprocess
import sys
import unittest
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import file_digest, sha256
from pathlib import Path
from unittest.mock import patch

from l2.engine import pack
from l2.records import require
from l4 import llm
from l4.context import p5, restore
from l4.l4b import FROZEN, assess, prepare_review, product_matches
from l4.pipeline import phase6, preflight
from media_l1.import_existing import PROJECT
from pipeline.archive_profile import archive_only

from tests import test_l4_pipeline as prior

OUT = PROJECT / "validation/l4b/l4b_results.json"
IDS = llm.L4B_LISTINGS
SQL = PROJECT.parent / "중앙DB_v5.5.sql"
MODULES = Path(os.environ["TEMP"]) / "venfit-phase6-01a2a636/node_modules"
S3 = "s3://venfit-l4b-test/"
GRAPH = "l4b-test-v1"


def now():
    return datetime.now(UTC).isoformat()


def mock_answer(p):
    answer = json.loads(llm.mock(p))
    for task, d in zip(p["tasks"], answer["decisions"], strict=True):
        if d["status"] == "propose":
            d["evidence_ids"] = task["cite_if_supported"]
    return answer


@archive_only
class Review(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = dict(zip(IDS, restore(IDS), strict=True))
        cls.c = cls.cases[IDS[1]]
        cls.p = prepare_review(cls.c).prompt

    def test_sample(self):
        for listing, c in self.cases.items():
            p = prepare_review(c).prompt
            llm.request_body(p)
            result = assess(c, p, pack(mock_answer(p)))
            self.assertTrue(all(result["normalization"].values()))
            if listing in FROZEN or p["holds"]:
                self.assertTrue(
                    all(d["type"] == "A" and d["status"] == "held" for d in result["decisions"])
                )
            if listing in (IDS[0], IDS[3], IDS[4]):
                self.assertEqual(result["decisions"][0]["status"], "confirmed")

    def test_b(self):
        p = self.p
        a = mock_answer(p)
        sale, brand, maker = assess(self.c, p, pack(a))["decisions"]
        self.assertEqual(sale["guard"]["status"], "held")
        self.assertEqual(
            [sale["status"], brand["status"], maker["status"]], ["confirmed", "held", "confirmed"]
        )
        self.assertEqual(maker["parent_id"], sale["decision_id"])
        self.assertTrue(all(d["resolved"] and d["type"] == "B" for d in (sale, maker)))
        self.assertIn("dependency_unconfirmed", brand["original"]["reasons"])
        self.assertNotIn("dependency_unconfirmed", brand["reasons"])
        self.assertEqual(assess(self.c, p, "{")["error"], "invalid_json")
        for target, changes in [
            (0, dict(role="component")),
            (0, dict(role="compatible")),
            (0, dict(configuration="option")),
            (0, dict(evidence_ids=["e4", "e9", "body:ce5"])),
            (0, dict(evidence_ids=["e4", "e9", "product", "body:ce5"])),
            (0, dict(evidence_ids=["e4", "e9", "foreign"])),
            (0, dict(conflict_ids=["e9"])),
            (0, dict(status="hold", applies_to=[])),
            (2, dict(role="seller")),
            (2, dict(dependency_ids=[])),
            (2, dict(applies_to=[])),
        ]:
            b = deepcopy(a)
            b["decisions"][target].update(changes)
            decisions = assess(self.c, p, pack(b))["decisions"]
            self.assertEqual(decisions[target]["status"], "held")
            self.assertEqual(decisions[2]["status"], "held")
        for k in ("vendor_name", "raw_value"):
            b = deepcopy(a)
            b["decisions"][2][k] = "invented"
            self.assertEqual(assess(self.c, p, pack(b))["error"], "schema")

    def test_sources(self):
        for field in ("listing", "sha256", "revision"):
            p = deepcopy(self.p)
            p["source"][field] = "foreign"
            with self.assertRaises(ValueError):
                assess(self.c, p, pack(mock_answer(p)))
        p = deepcopy(self.p)
        p["evidence"]["product"]["raw"]["model"] = "TV501"
        self.assertFalse(
            product_matches(
                dict(p, listing_url=self.c.packet["source"]["url"]),
                "e4",
                p["evidence"]["e9"]["raw"],
            )
        )
        with self.assertRaises(ValueError):
            assess(self.c, p, pack(mock_answer(p)))
        c = deepcopy(self.c)
        c.packet["observations"][0]["l2"]["value"] = "changed"
        with self.assertRaises(ValueError):
            prepare_review(c)

    def test_budget(self):
        with (
            patch.object(llm, "credentials", return_value="mock"),
            patch.object(llm, "send", return_value=("TimeoutError", {})) as send,
        ):
            client = llm.Smoke(l4b=True)
            for listing in IDS:
                with self.assertRaises(ValueError):
                    client({"source": {"listing": listing}})
            self.assertEqual(send.call_count, 20)
            self.assertTrue(all(x["estimated"] for x in client.calls))
            self.assertAlmostEqual(sum(x["usd"] for x in client.calls), 0.054)
            with self.assertRaisesRegex(ValueError, "input_limit"):
                llm.request_body(dict(self.p, extra="x" * 12000))


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def protected(cases):
    files = {SQL, PROJECT / "db_loader/load.mjs", PROJECT / "validation/phase1.md"}
    for folder in (
        "media_l1",
        "l2",
        "scripts",
        "parsers",
        "mappings",
        "schemas",
        "tests",
        "validation",
    ):
        files.update(
            f
            for f in (PROJECT / folder).rglob("*")
            if f.is_file()
            and f.suffix in (".json", ".py", ".mjs", ".yaml")
            and f not in (OUT, Path(__file__))
        )
    files.update(
        map(
            Path,
            json.loads((PROJECT / "validation/phase5a/phase5a_results.json").read_text("utf8"))[
                "protection"
            ]["before"],
        )
    )
    for c in cases.values():
        files.add(p5.L0 / c.packet["source"]["path"])
        files.update(p5.L0 / u["path"] for u in c.packet["media_units"])
    return {str(f): digest(f) for f in sorted(files)}


def save(data):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf8"
    )


def collect(data, cases, stage):
    samples, calls = data["samples"], data["calls"]
    client = llm.Smoke(l4b=True, calls=calls, checkpoint=lambda: save(data))
    if stage == "--remaining":
        require(data.get("pilot_checked"), "pilot required")
    for listing in IDS[:3] if stage == "--pilot" else IDS:
        c = cases[listing]
        p = prepare_review(c).prompt
        packet_hash = sha256(pack(c.packet).encode()).hexdigest()
        if listing not in samples:
            require(stage != "--replay", "missing live response")
            try:
                raw = client(p)
            finally:
                save(data)
            samples[listing] = dict(
                input=p,
                source=c.packet["source"],
                packet_sha256=packet_hash,
                observations=len(c.packet["observations"]),
                processing=c.packet["processing"]["status"],
                response=json.loads(raw),
                locations={
                    o["observation_id"]: o["l1"]["source"]
                    for o in c.packet["observations"]
                    if o["observation_id"] in p["observations"]
                },
            )
            save(data)
        sample = samples[listing]
        request_hash = sha256(llm.request_body(p)).hexdigest()
        require(
            sample.setdefault("request_sha256", request_hash) == request_hash, "request changed"
        )
        require(sample["packet_sha256"] == packet_hash and sample["input"] == p, "changed input")
        result = assess(c, p, pack(sample["response"]))
        require(
            "error" not in result and all(result["normalization"].values()),
            "response or normalization failed",
        )
        require(
            all(r["type"] != "A" or r["status"] == "held" for r in result["decisions"]),
            "protection failed",
        )
        if "result" in sample:
            for old, new in zip(sample["result"]["decisions"], result["decisions"], strict=True):
                require(
                    old["decision_id"] == new["decision_id"]
                    and old["status"] == new["status"]
                    and old["original"] == new["original"],
                    "changed verdict",
                )
            require(pack(assess(c, p, pack(sample["response"]))) == pack(result), "replay differs")
        sample["result"] = result
        sample["media_positions"] = {
            o["observation_id"]: o["l1"]["source"]
            for o in c.packet["observations"]
            if o["origin"] == "pdf" and "cells" in o["l1"]["source"]
        }
        print(
            listing,
            [
                (r["proposal"]["status"], r["status"], r["type"], r["reasons"])
                for r in result["decisions"]
            ],
            flush=True,
        )
        save(data)
    if stage == "--pilot":
        require(
            list(samples) == list(IDS[:3])
            and all(r["status"] == "held" for r in samples[IDS[2]]["result"]["decisions"]),
            "pilot",
        )
        data["pilot_checked"] = True
    if len(samples) == len(IDS):
        data.setdefault("finished_at", now())
    rows = [d for s in samples.values() for d in s["result"]["decisions"]]
    data["summary"] = dict(
        listings=len(samples),
        malls=len({s["source"]["mall"] for s in samples.values()}),
        proposals=Counter(d["proposal"]["status"] for d in rows),
        decisions={
            k: Counter(d["status"] for d in rows if d["target_type"] == k)
            for k in ("sale", "supplier", "spec_assignment")
        },
        promoted=sum(bool(d["resolved"]) and d["status"] == "confirmed" for d in rows),
        protected_bypasses=sum(d["type"] == "A" and d["status"] != "held" for d in rows),
        calls=len(calls),
        input_tokens=sum(x["input_tokens"] for x in calls),
        output_tokens=sum(x["output_tokens"] for x in calls),
        usd=round(sum(x["usd"] for x in calls), 9),
    )
    print(data["summary"])
    save(data)


NODE = r"""
import {createRequire} from 'node:module'
import {readFileSync} from 'node:fs'
import {createHash} from 'node:crypto'
import assert from 'node:assert/strict'
import {load,inputHash,tables} from './db_loader/load.mjs'
const {PGlite}=createRequire(import.meta.url)('@electric-sql/pglite')
const {jsonl,manifest,graph,ddl_hash}=JSON.parse(readFileSync(0,'utf8'))
const ddl=readFileSync('../중앙DB_v5.5.sql')
const hash=x=>createHash('sha256').update(x).digest('hex')
assert.equal(hash(ddl),ddl_hash)
const db=new PGlite()
async function snapshot(){
  const out={}
  for(const t of tables) out[t]=(await db.query('SELECT * FROM venfit.'+t+' ORDER BY 1')).rows
  return out
}
try {
  await db.exec(ddl.toString('utf8'))
  await db.query('INSERT INTO venfit.graph_schema_version(version_tag,schema_data) VALUES ($1,$2)',
    [graph,JSON.stringify({isolated_test_only:true})])
  const before=await snapshot()
  const runs=[]
  const reverse=jsonl.trimEnd().split('\n').reverse().join('\n')+'\n'
  let baseline
  for (const input of [jsonl,jsonl,reverse]){
    assert.equal(inputHash(input),manifest.input_sha256)
    const result=await load(db,input,manifest)
    const rows=await snapshot()
    if(baseline){
      assert.deepEqual(rows,baseline)
      for(const t of tables) assert.equal(result.counts[t].inserted,0)
    } else baseline=rows
    runs.push({...result,snapshot_sha256:hash(JSON.stringify(rows)),jsonl_sha256:hash(input)})
  }
  const counts={}
  for(const t of tables){
    const net=baseline[t].length-before[t].length
    const [first,repeat,reverse]=runs.map(r=>r.counts[t].inserted)
    assert.equal(net,first)
    counts[t]={before:before[t].length,first,repeat,reverse,net}
  }
  const engine=(await db.query('SELECT version() AS v')).rows[0].v
  console.log(JSON.stringify({engine,node:process.version,ddl_hash,runs,counts,rows:baseline}))
} finally {await db.close()}
"""


def timestamps(cases):
    # A hash shared across listings cannot supply another listing's capture time.
    times = {}
    with (p5.L0 / "references.csv").open(encoding="utf-8-sig", newline="") as f:
        csv.field_size_limit(2**31 - 1)
        for row in csv.DictReader(f):
            k = row["상품"]
            if k not in cases or row["상태"] != "확보" or not row["관측 시각"]:
                continue
            src = cases[k].packet["source"]
            if (row["SHA256"], row["URL"]) == (src["sha256"], src["url"]) or row[
                "상위 해시"
            ] == src["sha256"]:
                ts = datetime.fromisoformat(row["관측 시각"])
                if ts.tzinfo:
                    times.setdefault((k, row["SHA256"]), set()).add(ts.astimezone(UTC).isoformat())
    return times


def readback(rows, db):
    def one(table, **fields):
        (match,) = (x for x in db[table] if all(x[k] == v for k, v in fields.items()))
        return match

    run = rows[0]["run"]
    run_id = one(
        "processing_run", stage="L4", manifest_uri=run["manifest_uri"], result_uri=run["result_uri"]
    )["run_id"]
    graph = one("graph_schema_version", version_tag=GRAPH)["graph_schema_version_id"]
    verified = []
    for row in rows:
        s = row["source"]
        sid = one("source", source_name=s["mall"])["source_id"]
        lid = one(
            "listing", source_id=sid, source_listing_key=s["listing_id"], listing_url=s["url"]
        )["listing_id"]
        for i in row["items"]:
            item = one(
                "listing_item",
                listing_id=lid,
                raw_model_name=i["raw_model_name"],
                raw_item_name=i.get("raw_item_name"),
                raw_configuration=i.get("raw_configuration"),
            )
            iid = item["listing_item_id"]
            evidence = {}
            for e in i["evidence"]:
                stored = one(
                    "evidence",
                    source_id=sid,
                    listing_item_id=iid,
                    source_url=s["url"],
                    s3_uri=e["s3_uri"],
                    locator=e["locator"],
                    excerpt=e["excerpt"],
                )
                # Node Date uses milliseconds. load also compares full timestamps in SQL on replay.
                require(
                    datetime.fromisoformat(stored["captured_at"])
                    == datetime.fromisoformat(
                        datetime.fromisoformat(e["captured_at"]).isoformat(timespec="milliseconds")
                    ),
                    "capture mismatch",
                )
                evidence[e["ref"]] = stored["evidence_id"]
            for x in i["specs"]:
                spec = x["product_spec"]
                one(
                    "product_spec",
                    listing_item_id=iid,
                    run_id=run_id,
                    graph_schema_version_id=graph,
                    evidence_id=evidence[x["evidence_ref"]],
                    spec_name=spec["spec_name"],
                    raw_value=spec["raw_value"],
                    spec_type="범주" if spec["spec_type"] == "text" else "수치",
                    spec_data=dict(spec["spec_data"], kind=spec["spec_type"]),
                )
            for x in i["suppliers"]:
                sv = one(
                    "source_vendor",
                    source_id=sid,
                    raw_vendor_name=x["raw_vendor_name"],
                    vendor_id=None,
                )
                one(
                    "supply_relation",
                    listing_item_id=iid,
                    source_id=sid,
                    listing_id=lid,
                    run_id=run_id,
                    source_vendor_id=sv["source_vendor_id"],
                    role_code=x["role_code"],
                    vendor_id=None,
                    evidence_id=evidence[x["evidence_ref"]],
                )
            verified.append(
                dict(
                    item_ref=i["item_ref"],
                    listing_item_id=iid,
                    representative=evidence[i["evidence_ref"]],
                    evidence=evidence,
                    model=i["raw_model_name"],
                )
            )
    return verified


def load_confirmed(data, cases):
    require(
        len(data["samples"]) == 12 and not data["summary"]["protected_bypasses"],
        "sample incomplete",
    )
    run = dict(
        stage="L4",
        started_at=data["started_at"],
        finished_at=data["finished_at"],
        manifest_uri=S3 + "run/manifest.json",
        result_uri=S3 + "run/confirmed.jsonl",
    )
    times = timestamps(cases)
    rows = []
    for listing, sample in data["samples"].items():
        result = sample["result"]
        c = cases[listing]
        src = c.packet["source"]
        hashes = {src["sha256"]} | {u["hash"] for u in c.packet["media_units"]}
        sources = {}
        for h in hashes:
            values = times.get((listing, h), set())
            sources[h] = dict(
                s3_uri=S3 + src["revision"] + "/" + h,
                captured_at=next(iter(values)) if len(values) == 1 else data["started_at"],
            )
        packet = phase6(c, result, run, GRAPH, sources)
        ok = [r for r in result["decisions"] if r["status"] == "confirmed"]
        require(bool(packet) == bool(ok), "missing packet")
        if packet:
            expected = {d["decision_id"] for d in ok if d["target_type"] == "sale"}
            require(expected == {i["item_ref"] for i in packet["items"]}, "item set")
            for i in packet["items"]:
                deps = {d["observation_id"] for d in ok if d.get("parent_id") == i["item_ref"]}
                require(
                    deps == {x["evidence_ref"] for x in i["specs"] + i["suppliers"]},
                    "dependent set",
                )
            rows.append(packet)
    data["phase6_packets"] = rows
    if not rows:
        data["database"] = {"verified": False}
        return
    manifest = dict(manifest_uri=run["manifest_uri"], input_sha256=preflight(rows)["input_sha256"])
    jsonl = "".join(pack(r) + "\n" for r in rows)
    ddl_hash = digest(SQL)
    require(
        ddl_hash == "8809ca24c8fed0fa1f06d17b8e6fc83c8d0ffe282a2ec12826353aab5886ab13",
        "changed DDL",
    )
    version = json.loads((MODULES / "@electric-sql/pglite/package.json").read_text("utf8"))[
        "version"
    ]
    require(version == "0.6.4", "PGlite version")
    meta = {}
    for row in rows:
        s = row["source"]
        for item in row["items"]:
            for e in item["evidence"]:
                values = times.get(
                    (s["mall"] + ":" + s["listing_id"], e["s3_uri"].split("/")[-1]), set()
                )
                meta[e["s3_uri"]] = (
                    "references.csv/관측 시각" if len(values) == 1 else "test-only fallback"
                )
    data["infrastructure"] = dict(
        manifest=manifest,
        graph=GRAPH,
        uri_prefix=S3,
        capture_sources=meta,
        test_only=["run URIs", "s3_uri", "graph_schema_version"],
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", NODE],
        cwd=PROJECT,
        env=dict(os.environ, NODE_PATH=str(MODULES)),
        capture_output=True,
        input=pack(dict(jsonl=jsonl, manifest=manifest, graph=GRAPH, ddl_hash=ddl_hash)).encode(),
    )
    require(proc.returncode == 0, proc.stderr.decode(errors="replace")[-1600:])
    db = json.loads(proc.stdout)
    verified = readback(rows, db["rows"])
    totals = data["summary"]["decisions"]
    items = totals["sale"].get("confirmed", 0)
    specs = totals["spec_assignment"].get("confirmed", 0)
    rels = totals["supplier"].get("confirmed", 0)
    expected = dict(
        processing_run=1,
        listing=len(rows),
        source=len({r["source"]["mall"] for r in rows}),
        listing_item=items,
        product_spec=specs,
        supply_relation=rels,
        evidence=items + specs + rels,
        vendor=0,
        source_vendor=len(
            {
                (r["source"]["mall"], s["raw_vendor_name"])
                for r in rows
                for i in r["items"]
                for s in i["suppliers"]
            }
        ),
        graph_schema_version=0,
    )
    require({t: v["net"] for t, v in db["counts"].items()} == expected, "count mismatch")
    db.update(verified=True, pglite=version, readback=verified, held_or_excluded_loaded=0)
    data["database"] = db
    print(db["counts"])


def main(stage):
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(cls) for cls in (prior.Checks, Review)
    )
    tests = unittest.TextTestRunner(verbosity=2).run(suite)
    if not tests.wasSuccessful():
        sys.exit(1)
    if not stage:
        return
    require(stage in ("--pilot", "--remaining", "--replay"), "unknown stage")
    cases = Review.cases
    current = protected(cases)
    if OUT.exists():
        data = json.loads(OUT.read_text("utf8"))
        require(data["protected_before"] == current, "protected input changed")
    else:
        require(stage == "--pilot", "pilot first")
        data = dict(
            isolated_test_only=True,
            model=llm.MODEL,
            tests_passed=tests.testsRun,
            started_at=now(),
            protected_before=current,
            samples={},
            calls=[],
        )
    collect(data, cases, stage)
    if stage == "--replay":
        load_confirmed(data, cases)
    after = protected(cases)
    data["protected_changes"] = [
        k for k in current.keys() | after.keys() if current.get(k) != after.get(k)
    ]
    save(data)
    require(not data["protected_changes"], "protected file changed")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
