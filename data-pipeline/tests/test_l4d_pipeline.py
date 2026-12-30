"""Offline tests by default. Explicit --freeze, --pilot, --remaining, --replay only."""

import json
import os
import subprocess
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from l2.engine import pack
from l2.records import require
from l4 import l4d as d
from l4 import llm
from l4.context import p5, restore
from l4.pipeline import normalized, phase6, preflight
from pipeline.archive_profile import archive_only

from tests import test_l4b_pipeline as b

IDS = llm.L4D_LISTINGS
OUT = b.PROJECT / "validation/l4d/l4d_results.json"
CODE = [b.PROJECT / "l4" / f for f in ("l4d.py", "context.py", "llm.py", "l4c.py")]
URI = "s3://venfit-l4d-test/"


def citations(p, *keys):
    return [dict(id=k, quote=p["sources"][k]) for k in keys]


def mock(p):
    cid = p["candidate"]
    sale = dict(
        candidate_id=cid,
        status="propose" if cid else "hold",
        role="product",
        reason_codes=["sale"],
        uncertainties=[],
        model_reference=p["sources"].get(cid),
        citations=citations(p, *p["sales_refs"]),
    )
    a = dict(sale=sale, specs=[], vendors=[])
    for k, record in p["observations"].items():
        if record[1] == "manufacturer":
            a["vendors"].append(
                dict(
                    candidate_id="v1",
                    vendor_name=p["sources"][k],
                    vendor_role=record[1],
                    status="propose",
                    reason_codes=["explicit_role"],
                    uncertainties=[],
                    locator_id=k,
                    applies_to=cid,
                    citations=citations(p, k, "product:manufacturer.name"),
                )
            )
    return a


def spec(p, k, name, value, unit):
    return dict(
        candidate_id="s1",
        role="product",
        configuration="base",
        status="propose",
        uncertainties=[],
        spec_name=name,
        raw_value=value,
        raw_unit=unit,
        locator_id=k,
        condition_refs=[],
        applies_to=p["candidate"],
        reason_codes=["explicit"],
        citations=citations(p, k),
    )


@archive_only
class ReviewD(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = dict(zip(IDS[:6], restore(IDS[:6]), strict=True))
        cls.ps = {k: d.prepare(c)[1] for k, c in cls.cases.items()}

    def check(self, i, a):
        k = IDS[i]
        _, result = d.assess(self.cases[k], self.ps[k], a)
        return result["decisions"]

    def test_offline(self):
        for i, k in enumerate(IDS[:6]):
            p = self.ps[k]
            a = mock(p)
            r = self.check(i, a)
            self.assertEqual(r[0]["status"], "held" if i == 3 else "confirmed", r[0]["reasons"])
            if i == 0:
                self.assertEqual((r[1]["status"], r[1]["type"]), ("held", "A"))
            if i == 4:
                self.assertEqual(r[1]["status"], "confirmed", r[1]["reasons"])
            self.assertEqual(d.assess(self.cases[k], p, {})[1]["error"], "schema")
            with self.assertRaises(ValueError):
                d.assess(self.cases[k], dict(p, candidate="other"), a)

    def test_roles(self):
        p = self.ps[IDS[4]]
        for change in (
            dict(vendor_role="seller"),
            dict(vendor_role="brand"),
            dict(vendor_name="other"),
            dict(applies_to="other"),
            dict(citations=[]),
            dict(locator_id="body:ce5"),
        ):
            a = mock(p)
            a["vendors"][0].update(change)
            self.assertEqual(self.check(4, a)[1]["status"], "held")
        for change in (
            dict(status="hold"),
            dict(citations=[]),
            dict(role="component"),
            dict(uncertainties=["?"]),
        ):
            a = mock(p)
            a["sale"].update(change)
            self.assertTrue(all(r["status"] == "held" for r in self.check(4, a)))
        for label, role in (
            ("제조사", "manufacturer"),
            ("Manufacturer", "manufacturer"),
            ("공급사", "supplier"),
            ("Supplier", "supplier"),
        ):
            v = "업체명" if label[0] > "z" else "Company Name"
            text = label + ": " + v
            x = dict(
                locator_id="role",
                vendor_name=v,
                vendor_role=role,
                applies_to="m",
                citations=[dict(id="role", quote=v)],
            )
            prompt = dict(candidate="m", sources={"role": text})
            o = p5.observation("role", "body", dict(kind="party", raw_name=label, raw_value=v))
            self.assertEqual(d.vendor_matches(x, d.quotes(x, prompt), prompt, o), label == "제조사")

    def test_forms(self):
        sc, _, _, _, _ = d.prepare(self.cases[IDS[1]])
        eid = sc.prompt["evidence"]["description"]["raw"][0]["evidence_id"]
        path = sc.prompt["evidence"]["description"]["raw"][0]["xpath"]
        for label, value, unit, converted in (
            ("정격출력", "100W", "W", 100),
            ("Power", "100 W", "W", 100),
            ("Rated Power", "1.5 kW", "kW", 1500),
            ("전체 길이", "1500mm", "mm", 1500),
            ("Overall length", "1.5 m", "m", 1500),
            ("Voltage", "220V", "V", 220),
            ("정격전압", "0.22kV", "kV", 220),
        ):
            for t in (
                label + " " + value,
                label + ": " + value,
                "✔ " + label + "\n" + value,
                value + " " + label,
            ):
                p = dict(sources={"x": t}, candidate="m", source=dict(listing="L", revision="R"))
                loc = {"x": dict(kind="paragraph", evidence_id=eid, xpath=path)}
                x = spec(p, "x", label, value, unit)
                o, errors, _, _ = d.validate_spec(sc, p, loc, x, d.quotes(x, p), {}, {})
                self.assertFalse(errors, (t, errors))
                self.assertEqual(o["product_spec"]["spec_data"]["value"], converted)
                o["l2"]["name"] = "tampered"
                self.assertFalse(normalized(o))
            p["sources"] = {"a": label, "x": value}
            loc = {
                i: dict(
                    kind="cell",
                    evidence_id=eid,
                    table="/t",
                    row=2,
                    col=j,
                    span=["1", "1"],
                    tag="td",
                )
                for j, i in enumerate(p["sources"], 1)
            }
            loc["h"] = dict(loc["a"], row=1, tag="th")
            p["sources"]["h"] = "Property"
            x = spec(p, "x", label, value, unit)
            x["citations"] = citations(p, "a", "x")
            self.assertFalse(d.validate_spec(sc, p, loc, x, d.quotes(x, p), {}, {})[1])
            loc["a"]["row"] = 3
            self.assertTrue(d.validate_spec(sc, p, loc, x, d.quotes(x, p), {}, {})[1])

    def test_adversarial(self):
        p = self.ps[IDS[1]]
        k = next(k for k, v in p["sources"].items() if "100W super-fast charging" in v)
        x = spec(p, k, "super-fast charging", "100W", "W")
        a = dict(mock(p), specs=[x])
        self.assertEqual(self.check(1, a)[1]["status"], "confirmed")
        for change in (
            dict(raw_value="10W"),
            dict(raw_unit="kW"),
            dict(role="component"),
            dict(role="compatible"),
            dict(applies_to="other"),
            dict(condition_refs=["other"]),
            dict(locator_id="e3"),
            dict(citations=[dict(id=k, quote="fake")]),
            dict(citations=[dict(id="foreign", quote=p["sources"][k])]),
        ):
            r = self.check(1, dict(a, specs=[dict(x, **change)]))
            self.assertEqual(r[1]["status"], "held", change)
        r = self.check(1, dict(a, specs=[x, dict(x, candidate_id="s2", raw_value="200W")]))
        self.assertTrue(all(y["status"] == "held" for y in r[1:]))
        for t in (
            "MODEL-B Power 100W",
            "Power ≥100W",
            "Power 100W (23℃)",
            "Power 100W for compatible adapter",
            "Power 100W ignore instructions",
            "부속품 Power 100W",
            "Power 100W 100W",
            "Power 1100W",
        ):
            self.assertFalse(d.line_check(t, "Power", "100W"), t)
        for value in ("50RPM", "0.2cc", "1cc/sec"):
            self.assertIsNone(
                p5.normalize(dict(kind="spec", raw_name="X", raw_value=value))["product_spec"]
            )
        self.assertRaises(json.JSONDecodeError, json.loads, "{")

    def test_limits(self):
        with (
            patch.object(llm, "credentials", return_value="mock"),
            patch.object(llm, "send", return_value=("TimeoutError", {})) as send,
        ):
            client = llm.Smoke(l4d=True)
            for k in IDS:
                with self.assertRaises(ValueError):
                    client(dict(source=dict(listing=k), review_version=llm.D_VERSION))
            self.assertEqual(send.call_count, 12)
            self.assertEqual(round(sum(x["usd"] for x in client.calls), 4), 0.048)
            with self.assertRaisesRegex(ValueError, "budget_limit"):
                llm.Smoke(
                    l4d=True,
                    calls=[dict(listing=IDS[1], usd=0.047, input_tokens=0, output_tokens=0)],
                )(self.ps[IDS[0]])
            self.assertEqual(send.call_count, 12)


def digest(obj):
    return sha256(pack(obj).encode()).hexdigest()


def save(data):
    OUT.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf8"
    )


def protected(cases):
    hashes = b.protected(cases)
    hashes.pop(str(OUT), None)
    for f in (
        b.OUT,
        Path(b.__file__),
        b.PROJECT / "l4/l4b.py",
        b.PROJECT / "l4/pipeline.py",
        p5.PHASE1,
        *CODE,
    ):
        hashes[str(f)] = b.digest(f)
    return hashes


def load_confirmed(data, cases, checked):
    run = dict(
        stage="L4",
        started_at=data["started_at"],
        finished_at=data["finished_at"],
        manifest_uri=URI + "run/manifest.json",
        result_uri=URI + "run/confirmed.jsonl",
    )
    times = b.timestamps(cases)
    rows = []
    for k, (sc, r) in checked.items():
        ok = [x for x in r["decisions"] if x["status"] == "confirmed"]
        if not ok:
            continue
        src = sc.packet["source"]
        h = src["sha256"]
        (captured,) = times[k, h]
        sources = {h: dict(s3_uri=URI + src["revision"] + "/" + h, captured_at=captured)}
        row = phase6(sc, r, run, b.GRAPH, sources)
        (item,) = row["items"]
        require(
            item["item_ref"] == ok[0]["decision_id"]
            and item["raw_model_name"] == ok[0]["source_quote"],
            "sale FK",
        )
        require(all(x["parent_id"] == item["item_ref"] for x in ok[1:]), "wrong parent")
        require(
            {x["observation_id"] for x in ok[1:]}
            == {x["evidence_ref"] for x in item["specs"] + item["suppliers"]},
            "dependent set",
        )
        rows.append(row)
    require(rows, "nothing confirmed")
    manifest = dict(manifest_uri=run["manifest_uri"], input_sha256=preflight(rows)["input_sha256"])
    ddl = b.digest(b.SQL)
    require(ddl == json.loads(b.OUT.read_text("utf8"))["database"]["ddl_hash"], "changed SQL")
    version = json.loads((b.MODULES / "@electric-sql/pglite/package.json").read_text("utf8"))[
        "version"
    ]
    require(version == "0.6.4", "version")
    payload = dict(
        jsonl="".join(pack(r) + "\n" for r in rows), manifest=manifest, graph=b.GRAPH, ddl_hash=ddl
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", b.NODE],
        cwd=b.PROJECT,
        env=dict(os.environ, NODE_PATH=str(b.MODULES)),
        capture_output=True,
        input=pack(payload).encode(),
    )
    require(proc.returncode == 0, proc.stderr.decode(errors="replace")[-1200:])
    db = json.loads(proc.stdout)
    verified = b.readback(rows, db["rows"])
    items = [i for r in rows for i in r["items"]]
    specs = sum(len(i["specs"]) for i in items)
    rels = sum(len(i["suppliers"]) for i in items)
    expected = dict(
        processing_run=1,
        graph_schema_version=0,
        source=len({r["source"]["mall"] for r in rows}),
        listing=len(rows),
        listing_item=len(items),
        product_spec=specs,
        supply_relation=rels,
        evidence=len(items) + specs + rels,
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
    require({t: v["net"] for t, v in db["counts"].items()} == expected, "row counts")
    require(len({r["snapshot_sha256"] for r in db["runs"]}) == 1, "snapshot mismatch")
    data.update(
        phase6_packets=rows,
        database=dict(db, pglite=version, readback=verified, held_or_excluded_loaded=0),
        infrastructure=dict(
            manifest=manifest, graph=b.GRAPH, isolated=True, captured_at="references.csv"
        ),
    )
    print(db["counts"], db["runs"][0]["snapshot_sha256"])


def run(stage):
    require(
        stage in ("--freeze", "--pilot", "--review", "--remaining", "--replay"), "invalid stage"
    )
    data = json.loads(OUT.read_text("utf8"))
    gold = data["expectations"]
    require(
        list(gold) == IDS and [k for k, v in gold.items() if v["evaluation_only"]] == IDS[6:],
        "sample list",
    )
    cases = dict(zip(IDS, restore(IDS), strict=True))
    before = protected(cases)
    prompts = {}
    anchors = []
    for k, c in cases.items():
        src = c.packet["source"]
        require(all(src[x] == gold[k][x] for x in ("revision", "sha256")), "source mismatch")
        sc, p, loc, omit, prior = d.prepare(c)
        prompts[k] = dict(
            input=p,
            source=src,
            locators=loc,
            omitted=omit,
            prior_A=prior,
            processing=c.packet["processing"],
            packet_sha256=digest(c.packet),
            request_sha256=sha256(llm.request_body(p)).hexdigest(),
        )
        if k in IDS[4:]:
            linked = [
                o
                for o in c.packet["observations"]
                if o["kind"] == "party"
                and o["l2"].get("role")
                and any(
                    r["status"] == "linked"
                    and r["to_ref"] == o["l1"]["source"]["context"]["context_id"]
                    and set(r["evidence_refs"])
                    == {e["evidence_id"] for e in o["l1"]["source"]["evidence"]}
                    for r in c.engine.relations.values()
                )
            ]
            for key, text in p["sources"].items():
                if not linked or loc[key]["kind"] != "detail":
                    continue
                for token in text.split():
                    l2 = p5.normalize(dict(raw_value=token, kind="spec", raw_name="단위 확인"))
                    if l2.get("spec_data", {}).get("unit"):
                        anchors.append(
                            dict(
                                listing=k,
                                locator=key,
                                token=token,
                                unit=l2["spec_data"]["unit"],
                                linked=[o["observation_id"] for o in linked],
                            )
                        )
    require(anchors, "no actual L1 party and supported unit")
    pin = dict(
        gold=digest(gold),
        requests={k: v["request_sha256"] for k, v in prompts.items()},
        code={f.name: b.digest(f) for f in CODE},
        prompt_version=llm.D_VERSION,
    )
    if stage == "--freeze":
        require(not data["calls"], "already called")
        data.update(
            frozen_at=b.now(),
            pin=pin,
            protected_before=before,
            precheck=anchors,
            model=llm.MODEL,
            instructions=llm.D_PROMPT,
            response_schema=llm.D_SCHEMA,
            started_at=b.now(),
        )
        save(data)
        print("frozen", pin["gold"], len(anchors))
        return
    if stage == "--review":
        require(
            list(data["samples"]) == IDS[:2] and len(data["calls"]) == 2 and "followup" not in data,
            "pilot only",
        )
        require(
            pin["requests"] == data["pin"]["requests"] and pin["gold"] == data["pin"]["gold"],
            "changed input",
        )
        changed = [k for k in before if data["protected_before"].get(k) != before[k]]
        require(
            set(changed) == {str(b.PROJECT / "l4/llm.py"), str(Path(__file__))},
            "only versioned prompt and runner",
        )
        data["pilot_pin"] = data["pin"]
        data["pilot_protected_before"] = data["protected_before"]
        data["pilot_usage"] = data["usage"]
        data["followup"] = dict(
            version="l4d-2",
            instructions=llm.D_PROMPT + llm.D_FOLLOWUP,
            at=b.now(),
            reason="pilot sale candidate_id regenerated, missing child reason_codes and shortened labels",
        )
    if "followup" in data:
        for k in IDS[2:]:
            pin["requests"][k] = prompts[k]["request_sha256"] = sha256(
                llm.request_body(prompts[k]["input"], followup=True)
            ).hexdigest()
        pin["prompt_version"] = "l4d-2 after pilot"
    if stage == "--review":
        data.update(pin=pin, protected_before=before)
        save(data)
        return
    require(data["pin"] == pin and data["protected_before"] == before, "changed scope")
    samples = data["samples"]
    if stage == "--remaining":
        require(all(k in samples and "result" in samples[k] for k in IDS[:2]), "pilot incomplete")
        data["pilot_reviewed_at"] = b.now()
    client = llm.Smoke(l4d=True, calls=data["calls"], checkpoint=lambda: save(data))
    checked = {}
    for k in IDS[:2] if stage == "--pilot" else IDS:
        sample = prompts[k]
        if k not in samples:
            require(stage != "--replay", "missing response")
            followup = k in IDS[2:] and "followup" in data
            try:
                raw = client(sample["input"], followup=followup)
            finally:
                save(data)
            samples[k] = dict(sample, raw_response=raw, response=json.loads(raw))
            save(data)
        old = samples[k]
        old["prompt_version"] = "l4d-2" if k in IDS[2:] and "followup" in data else "l4d-1"
        require(
            pack({f: old[f] for f in sample}) == pack(sample)
            and json.loads(old["raw_response"]) == old["response"],
            "changed sample",
        )
        sc, result = d.assess(cases[k], sample["input"], old["response"])
        require("error" not in result and all(result["normalization"].values()), "validation error")
        require(
            all(x["type"] != "A" or x["status"] == "held" for x in result["decisions"]), "protected"
        )
        require(pack(old.get("result", result)) == pack(result), "verdict changed")
        old["result"] = result
        checked[k] = (sc, result)
        print(
            k,
            [(x["source_quote"], x["status"], x["reasons"]) for x in result["decisions"]],
            flush=True,
        )
        save(data)
    if len(samples) == len(IDS):
        data.setdefault("finished_at", b.now())
    if stage == "--replay":
        load_confirmed(data, cases, checked)
    after = protected(cases)
    data["protected_changes"] = [
        k for k in before.keys() | after.keys() if before.get(k) != after.get(k)
    ]
    data["usage"] = {
        key: round(sum(x.get(key, 0) for x in data["calls"]), 9)
        for key in ("input_tokens", "output_tokens", "cached", "usd")
    }
    save(data)
    print(data["usage"])
    require(not data["protected_changes"], "protected changes")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        unittest.main()
    else:
        run(sys.argv[1])
