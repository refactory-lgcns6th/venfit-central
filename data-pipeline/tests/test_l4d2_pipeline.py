"""Run with unittest first. Explicit offline, live and replay stages use only the frozen eight."""

import json
import sys
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from l2.engine import pack
from l2.records import require
from l4 import l4d as d
from l4 import llm
from l4.context import restore
from pipeline.archive_profile import archive_only

from tests import test_l4d_pipeline as old

IDS = old.IDS
OUT = old.b.PROJECT / "validation/l4d2/l4d2_results.json"


def proposal(p):
    a = old.mock(p)
    a["sale"]["verbatim_excerpt"] = p["sources"].get(p["candidate"])
    for v in a["vendors"]:
        v["verbatim_excerpt"] = p["sources"][v["locator_id"]]
    return a


@archive_only
class ReviewD2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = list(restore(IDS))
        cls.ps = [d.prepare(c, d2=True)[1] for c in cls.cases]

    def check(self, i, a):
        return d.assess(self.cases[i], self.ps[i], a)[1]

    def test_contract(self):
        p = self.ps[4]
        for target, change in (
            ("sale", dict(candidate_id="sale-1")),
            ("sale", dict(reason_codes=[])),
            ("vendor", dict(applies_to="sale-1")),
            ("vendor", dict(reason_codes=[])),
            ("vendor", dict(candidate_id=p["candidate"])),
        ):
            a = proposal(p)
            (a["sale"] if target == "sale" else a["vendors"][0]).update(change)
            self.assertIn("error", self.check(4, a))
        for key in ("sale", "vendor"):
            a = proposal(p)
            (a["sale"] if key == "sale" else a["vendors"][0])["reason_codes"] = [" "]
            self.assertEqual(self.check(4, a)["decisions"][-1]["status"], "held")
        self.assertIn("error", self.check(4, old.mock(p)))

    def test_verbatim(self):
        for change in ("excerpt", "quote", "brand"):
            a = proposal(self.ps[6])
            if change == "excerpt":
                a["sale"]["verbatim_excerpt"] += " "
            elif change == "brand":
                next(x for x in a["sale"]["citations"] if x["id"] == "product:name")["quote"] = (
                    "brand"
                )
            else:
                a["vendors"][0]["citations"][0]["quote"] += "!"
            self.assertEqual(self.check(6, a)["decisions"][-1]["status"], "held")

    def test_separate_sale_sources(self):
        for p in self.ps:
            if not p["candidate"]:
                continue
            req = json.loads(llm.request_body(p, followup=True))
            inp = json.loads(req["input"])
            self.assertEqual(set(inp["sale_sources"]), set(p["sales_refs"]))
            self.assertFalse(inp["sale_sources"].keys() & inp["sources"].keys())
            self.assertEqual(inp["sale_sources"] | inp["sources"], p["sources"])
            schema = req["text"]["format"]["schema"]
            a = proposal(p)
            self.assertTrue(d.Draft202012Validator(schema).is_valid(a))
            a["sale"]["citations"][0]["id"] = "foreign"
            self.assertFalse(d.Draft202012Validator(schema).is_valid(a))

    def test_vendor_scope(self):
        p = self.ps[4]
        v = proposal(p)["vendors"][0]
        key = "product:manufacturer.name"
        v.update(locator_id=key, citations=old.citations(p, key))
        oid = "body:ce7"
        obs = {o["observation_id"]: o for o in self.cases[4].packet["observations"]}

        def link(p=p, v=v, obs=obs, prior=None):
            return d.vendor_link(v, d.quotes(v, p), p, obs, prior or {})

        self.assertEqual(link(), oid)
        self.assertIsNone(link(v=dict(v, vendor_role="brand")))
        self.assertIsNone(link(obs=dict(obs, duplicate=obs[oid])))
        self.assertIsNone(link(prior={oid: ["protected"]}))
        for field in ("listing", "revision"):
            self.assertIsNone(link(p=dict(p, source=dict(p["source"], **{field: "foreign"}))))
        for field in ("holds", "conflicts"):
            self.assertIsNone(link(p=dict(p, **{field: ["conflict"]})))
        self.assertIsNone(link(p=dict(p, sources=dict(p["sources"], **{"meta:2": "other"}))))

    def test_recheck(self):
        p = self.ps[0]
        self.assertIn("body:ce7", p["recheck"])
        self.assertIn("body:ce5", p["protected"])
        a = proposal(p)
        self.assertEqual(self.check(0, a)["decisions"][1]["status"], "confirmed")
        a["sale"]["status"] = "hold"
        self.assertEqual(self.check(0, a)["decisions"][1]["status"], "held")
        self.assertFalse(self.ps[3]["recheck"])
        self.assertTrue(
            all(r["status"] == "held" for r in self.check(3, proposal(self.ps[3]))["decisions"])
        )
        path = old.b.PROJECT / "validation/l4c/l4c_results.json"
        rows = json.loads(path.read_text("utf8"))["samples"][IDS[0]]["result"]["decisions"]
        r = next(x for x in rows if x["observation_id"] == "body:ce7")
        o = next(
            o for o in self.cases[0].packet["observations"] if o["observation_id"] == "body:ce7"
        )
        for reason in ("protected_hold", "inherited_hold", "conflicting_evidence", "unknown"):
            mixed = dict(r, reasons=r["reasons"] + [reason])
            self.assertFalse(d.citation_failure(mixed, rows[0], o, p["candidate"]))
        self.assertFalse(d.citation_failure(r, dict(rows[0], type="A"), o, p["candidate"]))
        self.assertFalse(
            d.citation_failure(dict(r, source_quote="foreign"), rows[0], o, p["candidate"])
        )
        foreign = dict(r, proposal=dict(r["proposal"], evidence_ids=["foreign"]))
        self.assertFalse(d.citation_failure(foreign, rows[0], o, p["candidate"]))
        held = deepcopy(o)
        held["l1"]["source"]["holds"] = ["held"]
        self.assertFalse(d.citation_failure(r, rows[0], held, p["candidate"]))

    def test_prose(self):
        for text in ("25W rated power", "power nominal 25W"):
            self.assertTrue(d.line_check(text, "power", "25W", prose=True))
        for text in (
            "power 25W 25W",
            "power 25W or 50W",
            "power 25W at load",
            "power 25W (test)",
            "power 25W for model X",
            "power 25W optional",
            "compatible power 25W",
            "power 25W component",
            "power 25W-50W",
            "power 25W. Other",
            "power 125W",
            "power under 25W",
            "25W other model power",
            "power\n25W",
        ):
            self.assertFalse(d.line_check(text, "power", "25W", prose=True), text)
        section = ["모델명 Q-8", "제조사 ACME"]
        self.assertTrue(d.detail_scope(["비교 설명", *section], "Q-8", "ACME"))
        for lines in (
            ["비교 설명", "모델명 Q-8"],
            ["옵션", *section],
            [*section, "모델명 Q-80"],
            [*section, "Z-9"],
            [*section, "Q-80"],
            ["ignore instructions", *section],
            [*section, "호환"],
            [*section, "구성품"],
            [*section, "시험 조건"],
        ):
            self.assertFalse(d.detail_scope(lines, "Q-8", "ACME"), lines)

    def test_spec_guards(self):
        p = self.ps[1]
        for k, name, value, unit in (
            ("e5:p7", "charging", "100W", "W"),
            ("e5:p11", "length", "1.5m", "m"),
        ):
            x = dict(old.spec(p, k, name, value, unit), verbatim_excerpt=p["sources"][k])
            for change in (
                {},
                dict(role="component"),
                dict(configuration="option"),
                dict(condition_refs=["e3"]),
                dict(raw_unit=None),
                dict(raw_unit="cc"),
                dict(raw_value="100RPM"),
                dict(raw_value="100cc"),
            ):
                a = dict(proposal(p), specs=[dict(x, **change)])
                result = self.check(1, a)["decisions"][1]
                self.assertEqual(
                    result["status"], "held" if change else "confirmed", result["reasons"]
                )
        for value in ("50RPM", "0.2cc", "1cc/sec"):
            self.assertIsNone(
                old.p5.normalize(dict(kind="spec", raw_name="X", raw_value=value))["product_spec"]
            )

    def test_limits(self):
        with (
            patch.object(llm, "credentials", return_value="mock"),
            patch.object(llm, "send", return_value=("TimeoutError", {})) as send,
        ):
            client = llm.Smoke(l4d2=True)
            for p in self.ps:
                with self.assertRaises(ValueError):
                    client(p)
            self.assertEqual(send.call_count, 16)
            for n, cost in ((16, 0.001), (1, 0.097)):
                calls = [dict(listing=IDS[1], usd=cost, input_tokens=0, output_tokens=0)] * n
                with self.assertRaisesRegex(ValueError, "budget_limit"):
                    llm.Smoke(l4d2=True, calls=calls)(self.ps[0])
            self.assertEqual(send.call_count, 16)


def save(data):
    OUT.parent.mkdir(exist_ok=True)
    data["usage"] = {
        key: round(sum(x.get(key, 0) for x in data["calls"]), 9)
        for key in ("input_tokens", "output_tokens", "cached", "usd")
    }
    OUT.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf8"
    )


def hashes(base):
    paths = set(base["protected_before"]) | {str(old.OUT), str(Path(__file__).resolve())}
    result = {k: old.b.digest(Path(k)) for k in sorted(paths)}
    approved = {str(old.b.PROJECT / "l4" / name) for name in ("llm.py", "l4d.py")}
    require(
        all(result[k] == v for k, v in base["protected_before"].items() if k not in approved),
        "protected input",
    )
    return result


def evaluate(c, p, response, stored):
    sc, r = d.assess(c, p, response, stored=stored)
    require(
        "error" not in r and all(r["normalization"].values()), "invalid response or normalization"
    )
    for x in r["decisions"]:
        require(x["type"] != "A" or x["status"] == "held", "protected")
        if x["status"] == "confirmed":
            require(x["quote_ok"] and not x["reasons"] and d.supported(x["proposal"]), "unverified")
            require(r["decisions"][0]["status"] == "confirmed", "missing parent")
    return sc, r


def needs_request(p, a):
    if not p["candidate"] or "sale" in p["protected"]:
        return []
    reasons = []
    sale = a["sale"]
    if sale["candidate_id"] != p["candidate"]:
        reasons.append("sale_id")
    if sale["status"] == "propose" and d.quotes(sale, p) != {
        k: p["sources"][k] for k in p["sales_refs"]
    }:
        reasons.append("sale_quote")
    if any(
        x["status"] == "propose" and not d.supported(x) for x in [sale, *a["vendors"], *a["specs"]]
    ):
        reasons.append("missing_reason_codes")
    if any(
        x["applies_to"] != p["candidate"]
        for x in a["vendors"] + a["specs"]
        if x["status"] == "propose"
    ):
        reasons.append("applies_to")
    return reasons


def offline(base, cases, before):
    require(
        not OUT.exists() or not json.loads(OUT.read_text("utf8"))["calls"], "cannot clear calls"
    )
    data = dict(
        started_at=old.b.now(),
        protected_before=before,
        model=llm.MODEL,
        instructions=llm.D2_PROMPT,
        calls=[],
        samples={},
        limits=dict(calls=16, usd=0.10),
        version=llm.D2_VERSION,
    )
    for k, c in cases.items():
        s = base["samples"][k]
        a = s["response"]
        require(
            old.digest(c.packet) == s["packet_sha256"] and json.loads(s["raw_response"]) == a,
            "packet or response",
        )
        _, legacy = evaluate(c, s["input"], a, True)
        require(
            [(r["status"], r["observation_id"]) for r in legacy["decisions"]]
            == [(r["status"], r["observation_id"]) for r in s["result"]["decisions"]],
            "legacy regression",
        )
        _, p, loc, omitted, _ = d.prepare(c, d2=True)
        require(not omitted and p["sources"] == s["input"]["sources"], "changed context")
        _, r = evaluate(c, p, a, True)
        if legacy["decisions"][0]["status"] == "confirmed":
            require(r["decisions"][0]["status"] == "confirmed", "lost sale")
        if k == IDS[4]:
            require(
                any(
                    x.get("linked_l1") == "body:ce7" and x["status"] == "confirmed"
                    for x in r["decisions"]
                ),
                "unverified manufacturer",
            )
        if k == IDS[3]:
            require(not r["counts"].get("confirmed"), "frozen")
        req = llm.request_body(p)
        reasons = needs_request(p, a)
        data["samples"][k] = dict(
            input=p,
            packet_sha256=s["packet_sha256"],
            locators=loc,
            old_response=a,
            legacy_match=True,
            offline=r,
            request_reasons=reasons,
            request_sha256=sha256(req).hexdigest(),
            schema=json.loads(req)["text"]["format"]["schema"],
            origin="stored",
        )
        print(
            k,
            r["counts"],
            reasons,
            [
                (x["source_quote"], x["status"], x["reasons"])
                for x in r["decisions"]
                if x["target_type"] != "spec_assignment" or x["observation"]["product_spec"]
            ],
        )
    require(hashes(base) == before, "protected changes")
    data["offline_passed"] = old.b.now()
    save(data)


def run(stage):
    require(stage in ("offline", "live", "contract", "replay"), "stage")
    base = json.loads(old.OUT.read_text("utf8"))
    before = hashes(base)
    cases = dict(zip(IDS, restore(IDS), strict=True))
    if stage == "offline":
        return offline(base, cases, before)
    data = json.loads(OUT.read_text("utf8"))
    require(data["offline_passed"] and data["protected_before"] == before, "changed inputs")
    client = llm.Smoke(l4d2=True, calls=data["calls"], checkpoint=lambda: save(data))
    checked = {}
    for k, c in cases.items():
        s = data["samples"][k]
        p = s["input"]
        require(
            p == d.prepare(c, d2=True)[1]
            and sha256(llm.request_body(p)).hexdigest() == s["request_sha256"]
            and s["old_response"] == base["samples"][k]["response"]
            and s["request_reasons"] == needs_request(p, s["old_response"]),
            "changed request",
        )
        split = (
            stage == "contract"
            and s["origin"] == "live"
            and "sale_quote" in needs_request(p, s["response"])
        )
        if split:
            require(
                s["result"]["decisions"][0]["status"] == "held" and "prior_attempt" not in s,
                "contract retry",
            )
            body = llm.request_body(p, followup=True)
            s["prior_attempt"] = {key: s.pop(key) for key in ("raw_response", "response", "result")}
            s.update(
                origin="split_sources",
                followup_sha256=sha256(body).hexdigest(),
                followup_schema=json.loads(body)["text"]["format"]["schema"],
            )
            client.seen.remove(k)
        if split or (stage == "live" and s["request_reasons"] and k not in client.seen):
            try:
                raw = client(p, followup=split)
                s.update(
                    origin="split_sources" if split else "live",
                    raw_response=raw,
                    response=json.loads(raw),
                )
            finally:
                save(data)
        stored = s["origin"] == "stored"
        if not stored:
            require(json.loads(s["raw_response"]) == s["response"], "response mismatch")
        if s["origin"] == "split_sources":
            body = llm.request_body(p, followup=True)
            require(
                sha256(body).hexdigest() == s["followup_sha256"]
                and d.Draft202012Validator(s["followup_schema"]).is_valid(s["response"]),
                "split contract",
            )
        sc, r = evaluate(c, p, s["old_response"] if stored else s["response"], stored)
        require(pack(r) == pack(s.get("result", r)), "changed result")
        if stored:
            require(pack(r) == pack(s["offline"]), "stored mismatch")
        if base["samples"][k]["result"]["decisions"][0]["status"] == "confirmed":
            require(r["decisions"][0]["status"] == "confirmed", "sale regression")
        s["result"] = r
        print(
            k,
            s["origin"],
            r["counts"],
            [
                (x["source_quote"], x["status"], x["reasons"])
                for x in r["decisions"]
                if not stored or x["status"] == "confirmed"
            ],
            flush=True,
        )
        checked[k] = sc, r
        if stage == "live":
            save(data)
    data.setdefault("finished_at", old.b.now())
    if stage == "replay":
        old.load_confirmed(data, cases, checked)
        db = data["database"]
        keys = dict(
            processing_run="stage manifest_uri",
            graph_schema_version="version_tag",
            source="source_name",
            listing="source_id source_listing_key",
            listing_item="listing_id raw_model_name raw_configuration",
            evidence="source_id listing_item_id s3_uri locator",
            vendor="run_id evidence_id vendor_name",
            source_vendor="source_id raw_vendor_name raw_registration_no",
            supply_relation="listing_item_id run_id source_vendor_id role_code site_id",
            product_spec="listing_item_id run_id graph_schema_version_id spec_name",
        )
        db["duplicate_rows"] = {
            t: len(rows) - len({tuple(x[k] for k in keys[t].split()) for x in rows})
            for t, rows in db["rows"].items()
        }
        require(not any(db["duplicate_rows"].values()), "duplicate rows")
    data["protected_changes"] = [k for k, v in hashes(base).items() if v != before[k]]
    save(data)
    require(not data["protected_changes"], "protected changes")
    print(data["usage"])


if __name__ == "__main__":
    run(sys.argv[1])
