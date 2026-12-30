"""Phase 2: pinned original documents and separate role counterexamples."""

import json
import os
import unittest
from copy import deepcopy
from pathlib import Path

from l2.dry_run import bind
from l2.engine import Engine, _body, _visible
from pipeline.archive_profile import archive_only
from scripts.phase0_snapshot import BASE, digest, documents, parse_l1, snapshot_mapping
from test_l2_engine import hold
from test_l2_sales_context import cable, pump, single

CASES = (
    "komachine:101884",
    "komachine:101883",
    "komachine:136070",
    "komachine:136073",
    "komachine:111446",
    "komachine:119822",
    "komachine:140812",
    "komachine:100356",
    "GobizKOREA:GS2025022045953",
    "GobizKOREA:GS2025022045955",
    "GobizKOREA:GS2025021345882",
    "daara:1534918",
    "tradeKorea:840893",
    "tradeKorea:844010",
)


def read_indexes():
    baseline = json.loads((BASE / "validation/baseline.json").read_bytes())
    indexes = {}
    for name in ("short", "files"):
        data = (BASE / "tmp/profile_01a29c6c" / (name + ".json")).read_bytes()
        if digest(data) != baseline["index_sha256"][name]:
            raise ValueError("Phase 0 index changed: " + name)
        indexes[name] = json.loads(data)
    return indexes


def original_case(key, indexes):
    root = Path(os.environ.get("VENFIT_L0_ROOT", "D:/venfit_data/integrated_data"))
    source = key.split(":")[0].lower()
    docs = list(documents(root, indexes["short"], indexes["files"], key, source))
    mapping = snapshot_mapping(source)
    row = parse_l1(mapping, docs, listing_id=key, strict=True)
    revision = digest(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode())
    engine = Engine(row, revision)
    return engine, engine.run([b.sale for b in bind(engine).bindings])


class OriginalSales(unittest.TestCase):
    @archive_only
    def test_scoped_originals(self):
        indexes = read_indexes()
        prior = json.loads((BASE / "validation/phase2/phase2_results.json").read_bytes())
        for key in CASES:
            with self.subTest(listing=key):
                engine, result = original_case(key, indexes)
                expected = prior["validation"]["before"][key]
                self.assertEqual(engine.scope.revision, expected["revision"])
                self.assertCountEqual(engine.holds, expected["holds"])
                self.assertCountEqual(
                    [d.decision_id for d in result.decisions],
                    [d["decision_id"] for d in expected["decisions"]],
                )
                self.assertEqual(len(result.new_items), int(key in prior["baseline"]["new_items"]))
                for d, old in zip(result.decisions, expected["decisions"], strict=True):
                    data = json.loads(d.decision_result)
                    self.assertFalse(d.pre_quote_recommendation_allowed)
                    self.assertIn(engine.refs[old["ref"]], d.target_refs)
                    self.assertEqual(
                        (data["code"], d.status, d.listing_item_id),
                        (old["code"], old["status"], old["item"]),
                    )
                    reasons = old["reasons"]
                    if key == "komachine:136073":
                        reasons = ["conflicting_evidence", "missing_evidence"]
                        self.assertTrue({"e6", "e7"} <= {r.key for r in d.conflict_refs})
                        self.assertEqual(
                            {c["evidence_id"] for c in data["scope_evidence"]}, {"e6", "e7"}
                        )
                    self.assertEqual((d.reason_code, list(d.reason_codes)), (reasons[0], reasons))
                    if d.status == "confirmed":
                        item = prior["baseline"]["new_items"][key]
                        self.assertEqual(d.listing_item_id, item["id"])
                        self.assertFalse(d.inherited_hold_refs or d.conflict_refs)
                        self.assertEqual(
                            [[c["evidence_id"], c["xpath"]] for c in data["description_evidence"]],
                            item["citations"],
                        )
                    for c in data.get("description_evidence", []) + data.get("scope_evidence", []):
                        ref = engine.refs[c["evidence_id"]]
                        self.assertIn(ref, d.evidence_refs)
                        (node,) = _body(engine.raw(ref)).getroottree().xpath(c["xpath"])
                        self.assertEqual(_visible(node)[:180], c["excerpt"])


def with_paragraph(row, text):
    row["evidence"][-1]["raw_value"] += f"<p>{text}</p>"
    return row


class RoleCounterexamples(unittest.TestCase):
    def test_candidate_only_is_not_a_sale(self):
        for make, text in (
            (cable, "Compatibility target only: HPC-02"),
            (pump, "TP-34A is a component only."),
            (pump, "구성품 전용: TP-34A"),
        ):
            with self.subTest(text=text):
                d = single(with_paragraph(make(), text))
                self.assertEqual(
                    (d.status, d.reason_code, d.listing_item_id),
                    ("held", "conflicting_evidence", None),
                )
                proof = json.loads(d.decision_result)
                self.assertTrue(proof["description_evidence"])
                (citation,) = proof["scope_evidence"]
                self.assertIn(citation["evidence_id"], {r.key for r in d.conflict_refs})
                self.assertEqual(citation["excerpt"], text)

    def test_unresolved_role(self):
        for text in ("Compatible with HPC-02", "Components: HPC-02", "호환 대상: HPC-02"):
            with self.subTest(text=text):
                d = single(with_paragraph(cable(), text))
                self.assertEqual(
                    (d.status, d.reason_code, d.listing_item_id), ("held", "ambiguous_scope", None)
                )

    def test_other_device_and_longer_code_do_not_block_sale(self):
        for text in ("Compatible with HPC-020", "Components: HPC-02-B", "Compatible with Galaxy"):
            with self.subTest(text=text):
                d = single(with_paragraph(cable(), text))
                self.assertEqual((d.status, d.reason_code), ("confirmed", "sales_model_confirmed"))

    def test_independent_set_with_other_components(self):
        row = pump("KIT-24", "KIT-24")
        for ev in row["evidence"]:
            if ev["rule_id"] in ("localized_name", "description_html"):
                ev["raw_value"] = ev["raw_value"].replace(
                    "DC Servo Motor Pump for Constant Dispenses", "Pump and Controller Set"
                )
        d = single(with_paragraph(row, "We supply KIT-24 as a set. Components: P-1 and C-2."))
        self.assertEqual((d.status, json.loads(d.decision_result)["code"]), ("confirmed", "KIT-24"))

    def test_inherited_hold_stays_primary(self):
        row = with_paragraph(cable(), "Compatibility target only: HPC-02")
        hold(row, "1.description_html", "1.model_name")
        d = single(row)
        self.assertEqual((d.status, d.reason_code), ("held", "inherited_hold"))
        self.assertIn("conflicting_evidence", d.reason_codes)
        self.assertTrue(d.inherited_hold_refs and d.dependency_refs)

    def test_only_product_subjects_conflict_across_locales(self):
        for sentence, status in (
            ("TP-35A is a pump for constant dispenses.", "held"),
            ("TP-35A compatibility is optional.", "confirmed"),
            ("TP-35A is compatible with this pump.", "confirmed"),
            ("TP-35A는 호환 기기입니다.", "confirmed"),
        ):
            with self.subTest(sentence=sentence):
                row = pump()
                for field in deepcopy(row["evidence"][-2:]):
                    field["evidence_id"] += "-second"
                    for key in ("path", "parent_ref"):
                        field["locator"][key] = field["locator"][key].replace("/i18n/0", "/i18n/1")
                    if field["rule_id"] == "description_html":
                        field["raw_value"] = f"<p>{sentence}</p>"
                    row["evidence"].append(field)
                d = single(row)
                self.assertEqual(d.status, status)
                if status == "held":
                    self.assertEqual(d.reason_code, "conflicting_evidence")
