"""Offline by default. Run --pilot, inspect, --remaining, --replay with -B."""

import json
import os
import subprocess
import sys
import unittest
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from l2.engine import _body, pack
from l2.records import require
from l4 import l4b, l4c, llm
from l4.pipeline import phase6, preflight
from pipeline.archive_profile import archive_only

from tests import test_l4b_pipeline as b

IDS = llm.L4C_LISTINGS
OUT = b.PROJECT / "validation/l4c/l4c_results.json"
S3 = "s3://venfit-l4c-test/"


def mock(p):
    a = b.mock_answer(p)
    for d in a["decisions"]:
        cid, oid = d["candidate_id"], d["observation_id"]
        d["source_quote"] = (
            p["observations"][oid]["raw"].get("raw_value")
            if oid
            else p["evidence"].get(cid, {}).get("raw")
        )
    return a


@archive_only
class ReviewC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = (
            {k: b.Review.cases[k] for k in IDS}
            if hasattr(b.Review, "cases")
            else dict(zip(IDS, b.restore(IDS), strict=True))
        )
        cls.prompts = [l4c.prepare(cls.cases[k]).prompt for k in IDS]
        cls.old = json.loads(b.OUT.read_text("utf8"))["samples"]

    def verdicts(self, i, changes=None):
        p = self.prompts[i]
        a = mock(p)
        for index, attrs in (changes or {}).items():
            a["decisions"][index].update(attrs)
        return l4c.assess(self.cases[IDS[i]], p, a)["decisions"]

    def test_saved_sales(self):
        confirmed = []
        for k, c in self.cases.items():
            old = self.old[k]
            replay = l4b.assess(c, old["input"], pack(old["response"]))
            self.assertEqual(pack(replay), pack(old["result"]))
            if replay["decisions"][0]["status"] == "confirmed":
                confirmed.append(k)
        self.assertEqual(confirmed, [IDS[0], IDS[1], IDS[3]])

    def test_roles_parent(self):
        sale, brand, maker = self.verdicts(0)
        self.assertEqual(
            [d["status"] for d in (sale, brand, maker)], ["confirmed", "held", "confirmed"]
        )
        self.assertEqual(maker["parent_id"], sale["decision_id"])
        for change in [
            dict(role="brand"),
            dict(role="seller"),
            dict(source_quote="other"),
            dict(dependency_ids=[]),
            dict(evidence_ids=["e4", "product"]),
        ]:
            self.assertEqual(self.verdicts(0, {2: change})[2]["status"], "held")
        for i, j in [(0, 1), (2, 1)]:
            self.assertEqual(
                self.verdicts(i, {j: dict(status="propose", role="manufacturer")})[j]["status"],
                "held",
            )
        for i in (0, 1, 2, 3):
            for change in [
                dict(reason_codes=[]),
                dict(status="hold", applies_to=[]),
                dict(source_quote="foreign"),
            ]:
                self.assertTrue(all(d["status"] == "held" for d in self.verdicts(i, {0: change})))

    def test_specs(self):
        for i, p in enumerate(self.prompts):
            llm.request_body(p)
            if i >= 4:
                self.assertTrue(
                    all(d["status"] == "held" and d["type"] == "A" for d in self.verdicts(i))
                )
        for i, count in ((1, 3), (3, 2)):
            self.assertEqual(sum(d["status"] == "confirmed" for d in self.verdicts(i)[1:]), count)
        for change in [
            dict(source_quote="60kW"),
            dict(role="compatible"),
            dict(role="component"),
            dict(model_ref="other"),
            dict(applies_to=["other"]),
            dict(qualifier_refs=["e3"]),
            dict(evidence_ids=["e2", "desc:e5:2", "e3", "description"]),
            dict(suggested_spec_name="power"),
            dict(conflict_ids=["e3"]),
            dict(source_quote="100W"),
        ]:
            self.assertEqual(self.verdicts(1, {1: change})[1]["status"], "held")
        self.assertEqual(self.prompts[0]["unassigned_measures"][0]["reason"], "unsupported_unit")
        self.assertTrue(all(d["status"] == "held" for d in self.verdicts(2)[1:]))
        self.assertEqual(len(self.verdicts(2)), len(self.prompts[2]["tasks"]))
        self.assertEqual(self.verdicts(2)[0]["status"], "confirmed")
        for o in self.prompts[2]["observations"].values():
            self.assertNotEqual(o["normalized"].get("spec_type"), "text")
        for line in (
            "✔ 10W Charger",
            "✔ 10W Charging for compatible devices only",
            "✔ 10W Fast Charging for component",
            "✔ 10W to Type-C Interface",
            "✔ 10W Fast Charging (23°C)",
            "✔ 10W Fast Charging – below 23°C",
            "✔ 10W Fast Charging for charger",
        ):
            self.assertFalse(list(l4c.features(_body("<p>" + line + "</p>"), line, "/div/p")))
        self.assertFalse(list(l4c.features(_body("<p>✔ 10W Fast Charging</p>"), "110W", "/div/p")))

    def test_binding(self):
        for i, oid in ((1, "desc:e5:1"), (2, "desc:e6:4"), (4, "U04601.T001:3")):
            for field in (
                "revision",
                "sha256",
                "listing",
                "raw_value",
                "locator",
                "kind",
                "normalized",
            ):
                p = deepcopy(self.prompts[i])
                o = p["observations"][oid]
                if field in p["source"]:
                    p["source"][field] = "other"
                elif field == "raw_value":
                    o["raw"][field] = "≤±0.05(2.2cp, 30℃)"
                elif field == "locator":
                    o[field].update(row=8, cells=[7, 8])
                else:
                    o[field] = "text"
                with self.assertRaises(ValueError):
                    l4c.assess(self.cases[IDS[i]], p, mock(self.prompts[i]))
        c = self.cases[IDS[1]]
        a = mock(self.prompts[1])
        a["decisions"].pop()
        self.assertEqual(l4c.assess(c, self.prompts[1], a)["error"], "target_mismatch")
        self.assertEqual(l4c.assess(c, self.prompts[1], {})["error"], "schema")

    def test_budget(self):
        with (
            patch.object(llm, "credentials", return_value="mock"),
            patch.object(llm, "send", return_value=("TimeoutError", {})) as send,
        ):
            client = llm.Smoke(l4c=True)
            for p in self.prompts:
                with self.assertRaises(ValueError):
                    client(p)
            self.assertEqual(send.call_count, 10)
            self.assertTrue(all(x["estimated"] for x in client.calls))
            for cost, tokens in ((0.049, 0), (0, 149999)):
                client = llm.Smoke(
                    l4c=True,
                    calls=[dict(listing=IDS[1], usd=cost, input_tokens=tokens, output_tokens=0)],
                )
                with self.assertRaisesRegex(ValueError, "budget_limit"):
                    client(self.prompts[0])
            self.assertEqual(send.call_count, 10)


def protected(cases):
    hashes = b.protected(cases)
    hashes.pop(str(OUT), None)
    hashes.pop(str(Path(__file__)), None)
    for f in (b.OUT, Path(b.__file__), b.PROJECT / "l4/l4b.py"):
        hashes[str(f)] = b.digest(f)
    return hashes


def save(data):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf8"
    )


def collect(data, stage):
    samples, calls = data["samples"], data["calls"]
    client = llm.Smoke(l4c=True, calls=calls, checkpoint=lambda: save(data))
    if stage != "--pilot":
        require(data.get("pilot_checked"), "pilot required")
    for k in IDS[:2] if stage == "--pilot" else IDS:
        c = ReviewC.cases[k]
        scoped = l4c.prepare(c)
        p = scoped.prompt
        old = ReviewC.old[k]
        packet_hash = sha256(pack(c.packet).encode()).hexdigest()
        require(packet_hash == old["packet_sha256"], "changed Phase 5-A input")
        pilot_format = samples.get(k, {}).get("pilot_format", False)
        request_hash = sha256(llm.request_body(p, pilot_format=pilot_format)).hexdigest()
        if k not in samples:
            require(stage != "--replay", "missing response")
            try:
                raw = client(p)
            finally:
                save(data)
            samples[k] = dict(
                input=p,
                source=c.packet["source"],
                packet_sha256=packet_hash,
                request_sha256=request_hash,
                pilot_format=False,
                response=json.loads(raw),
                previous=old["result"]["decisions"],
                processing=c.packet["processing"],
                observations=scoped.packet["observations"],
                media_context=p["media_context"],
            )
            save(data)
        sample = samples[k]
        require(
            sample["input"] == p
            and sample["request_sha256"] == request_hash
            and sample["packet_sha256"] == packet_hash
            and pack(sample["observations"]) == pack(scoped.packet["observations"]),
            "changed scope",
        )
        result = l4c.assess(c, p, sample["response"])
        require(
            "error" not in result and all(result["normalization"].values()),
            "response or normalization error",
        )
        require(pack(sample.get("result", result)) == pack(result), "changed verdict")
        sample["result"] = result
        previous = {l4c.key(d): d for d in old["result"]["decisions"]}
        current = {l4c.key(d): d for d in result["decisions"]}
        require(
            all(current[t]["status"] == "held" for t, d in previous.items() if d["type"] == "A"),
            "protected decision",
        )
        require(
            all(d["status"] == "held" for d in result["decisions"] if d["type"] == "A"),
            "protection",
        )
        print(
            k,
            [
                (d["observation_id"], d["proposal"]["status"], d["status"], d["reasons"])
                for d in result["decisions"]
            ],
            flush=True,
        )
        save(data)
    if stage == "--pilot":
        require(list(samples) == list(IDS[:2]), "pilot scope")
        data["pilot_checked"] = True
    if len(samples) == len(IDS):
        data.setdefault("finished_at", b.now())
    rows = [d for sample in samples.values() for d in sample["result"]["decisions"]]
    data["summary"] = dict(
        listings=len(samples),
        calls=len(calls),
        input_tokens=sum(x["input_tokens"] for x in calls),
        output_tokens=sum(x["output_tokens"] for x in calls),
        usd=round(sum(x["usd"] for x in calls), 9),
        decisions={
            k: Counter(d["status"] for d in rows if d["target_type"] == k)
            for k in ("sale", "spec_assignment", "supplier")
        },
        protected_bypasses=sum(d["type"] == "A" and d["status"] != "held" for d in rows),
        protected=sum(d["type"] == "A" for d in rows),
        proposals=Counter(d["proposal"]["status"] for d in rows),
        normalization_checks=sum(len(s["result"]["normalization"]) for s in samples.values()),
    )
    require(len({d["decision_id"] for d in rows}) == len(rows), "duplicate decision")
    print(data["summary"])


def load_confirmed(data):
    require(
        list(data["samples"]) == list(IDS) and not data["summary"]["protected_bypasses"],
        "incomplete review",
    )
    run = dict(
        stage="L4",
        started_at=data["started_at"],
        finished_at=data["finished_at"],
        manifest_uri=S3 + "run/manifest.json",
        result_uri=S3 + "run/confirmed.jsonl",
    )
    times = b.timestamps(ReviewC.cases)
    rows = []
    for k, sample in data["samples"].items():
        scoped = l4c.prepare(ReviewC.cases[k])
        src = scoped.packet["source"]
        h = src["sha256"]
        ok = [d for d in sample["result"]["decisions"] if d["status"] == "confirmed"]
        if not ok:
            continue
        (captured,) = times[k, h]
        sources = {h: dict(s3_uri=S3 + src["revision"] + "/" + h, captured_at=captured)}
        row = phase6(scoped, sample["result"], run, b.GRAPH, sources)
        (item,) = row["items"]
        (parent,) = [d for d in ok if d["target_type"] == "sale"]
        require(
            item["item_ref"] == parent["decision_id"]
            and item["raw_model_name"] == parent["source_quote"],
            "item",
        )
        require(
            all(d["parent_id"] == item["item_ref"] for d in ok if d["observation_id"]),
            "wrong parent",
        )
        for kind, group in (("spec_assignment", "specs"), ("supplier", "suppliers")):
            expected = {
                d["observation_id"]: d["source_quote"] for d in ok if d["target_type"] == kind
            }
            require(
                expected
                == {
                    v["evidence_ref"]: (
                        v["product_spec"]["raw_value"] if group == "specs" else v["raw_vendor_name"]
                    )
                    for v in item[group]
                },
                "dependent set",
            )
        rows.append(row)
    require(rows, "no confirmed rows")
    manifest = dict(manifest_uri=run["manifest_uri"], input_sha256=preflight(rows)["input_sha256"])
    ddl_hash = b.digest(b.SQL)
    require(
        ddl_hash == json.loads(b.OUT.read_text("utf8"))["database"]["ddl_hash"],
        "changed central SQL",
    )
    version = json.loads((b.MODULES / "@electric-sql/pglite/package.json").read_text("utf8"))[
        "version"
    ]
    require(version == "0.6.4", "PGlite version")
    payload = dict(
        jsonl="".join(pack(r) + "\n" for r in rows),
        manifest=manifest,
        graph=b.GRAPH,
        ddl_hash=ddl_hash,
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", b.NODE],
        cwd=b.PROJECT,
        env=dict(os.environ, NODE_PATH=str(b.MODULES)),
        capture_output=True,
        input=pack(payload).encode(),
    )
    require(proc.returncode == 0, proc.stderr.decode(errors="replace")[-1600:])
    db = json.loads(proc.stdout)
    verified = b.readback(rows, db["rows"])
    counts = data["summary"]["decisions"]
    specs, rels = (counts[k].get("confirmed", 0) for k in ("spec_assignment", "supplier"))
    expected = dict(
        processing_run=1,
        graph_schema_version=0,
        source=len({r["source"]["mall"] for r in rows}),
        listing=len(rows),
        listing_item=counts["sale"]["confirmed"],
        product_spec=specs,
        supply_relation=rels,
        evidence=len(verified) + specs + rels,
        vendor=0,
        source_vendor=len(
            {
                (r["source"]["mall"], v["raw_vendor_name"])
                for r in rows
                for i in r["items"]
                for v in i["suppliers"]
            }
        ),
    )
    require({t: x["net"] for t, x in db["counts"].items()} == expected, "DB count mismatch")
    require(len({r["snapshot_sha256"] for r in db["runs"]}) == 1, "snapshot mismatch")
    db.update(verified=True, pglite=version, readback=verified, held_or_excluded_loaded=0)
    data.update(
        database=db,
        phase6_packets=rows,
        infrastructure=dict(
            manifest=manifest,
            graph=b.GRAPH,
            uri_prefix=S3,
            captured_at="references.csv",
            test_only=["run URIs", "s3_uri", "graph_schema_version"],
        ),
    )
    print(db["counts"], db["runs"][0]["snapshot_sha256"])


def main(stage):
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(t)
        for t in (b.prior.Checks, b.Review, ReviewC)
    )
    tests = unittest.TextTestRunner(verbosity=2).run(suite)
    if not tests.wasSuccessful():
        sys.exit(1)
    if not stage:
        return
    require(stage in ("--pilot", "--remaining", "--replay"), "invalid stage")
    current = protected(ReviewC.cases)
    if OUT.exists():
        data = json.loads(OUT.read_text("utf8"))
        require(data["protected_before"] == current, "protected input changed")
    else:
        require(stage == "--pilot", "pilot first")
        data = dict(
            isolated_test_only=True,
            model=llm.MODEL,
            tests_passed=tests.testsRun,
            started_at=b.now(),
            protected_before=current,
            samples={},
            calls=[],
        )
    collect(data, stage)
    if stage == "--replay":
        load_confirmed(data)
    after = protected(ReviewC.cases)
    data["protected_changes"] = [
        k for k in current.keys() | after.keys() if current.get(k) != after.get(k)
    ]
    save(data)
    require(not data["protected_changes"], "protected files changed")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
