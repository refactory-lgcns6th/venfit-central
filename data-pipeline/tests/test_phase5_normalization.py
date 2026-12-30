"""Run with python -B -m tests.test_phase5_normalization to record the local sample."""

import hashlib
import json
import sqlite3
import unittest
from collections import Counter
from contextlib import closing
from copy import deepcopy

from l2.normalization.normalize import VERSION, body_field, media_field, normalize
from media_l1.import_existing import CLASSIFICATION, L0, LEDGERS, PHASE1, PROJECT, read_sample
from pipeline.archive_profile import archive_only


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# Expectations are literal L1 readings, not corrections of possible OCR errors.
BODY = [
    ("Daedanhae:1000008384", "spec", "ce2", "내경 x 외경 x 두께 (mm)", "preserved", "complex_spec"),
    ("daara:1003160", "product", "ce3", "TV500", "preserved", None),
    ("daara:1003160", "party", "ce5", "-", "missing", None),
    ("daara:1003160", "party", "ce7", "LITZ", "normalized", "manufacturer"),
    (
        "daara:1004151",
        "product",
        "ce3",
        "9IDD3-200F-AT,9SDK2-120F2-C 83",
        "preserved",
        "model_scope",
    ),
    ("daara:1004151", "party", "ce5", "DKM", "normalized", "brand"),
    ("daara:1004151", "party", "ce7", "DKM", "normalized", "manufacturer"),
]
MEDIA = [
    ("U04582", "T001", 5, "2mm", "partial", {"value": 2, "unit": "mm"}),
    ("U04582", "T001", 23, "3.5V 이하", "partial", {"op": "<=", "value": 3.5, "unit": "V"}),
    (
        "U04574",
        "T001",
        3,
        "10~50mm",
        "normalized",
        {"min": 10, "max": 50, "unit": "mm", "inclusive": [None, None]},
    ),
    ("U04601", "T001", 3, "10m", "normalized", {"value": 10000, "unit": "mm"}),
    ("U05140", "T002", 4, "RATED OUTPUT O.4 KW", "partial", None),
    ("U07954", "T001", 3, "+2.7V to 5.5V Power Supply", "partial", None),
    ("U10519", None, None, None, "missing", None),
    ("U12013", None, None, None, "unreadable", None),
]

# Test the full payload, including absence of any unapproved keys.
VALID = [
    (" 정격전력： ", "1.5 kW", "numeric", dict(value=1500, unit="W")),
    ("정격전력", "1,500 W", "numeric", dict(value=1500, unit="W")),
    ("전력", "1.5 ㎾", "numeric", dict(value=1500, unit="W")),
    ("길이", "1,234.50 cm", "numeric", dict(value=12345, unit="mm")),
    ("개수", 0, "numeric", dict(value=0)),
    ("길이", "0.0 mm", "numeric", dict(value=0, unit="mm")),
    ("간격", "10~20 mm", "range", dict(min=10, max=20, inclusive=[None, None], unit="mm")),
    (
        "전압",
        "-5 mV ~ +2 mV",
        "range",
        dict(min=-0.005, max=0.002, inclusive=[None, None], unit="V"),
    ),
    ("길이", "5 mm 이상", "bound", dict(value=5, unit="mm", op=">=")),
    ("길이", "5 mm 초과", "bound", dict(value=5, unit="mm", op=">")),
    ("길이", "5 mm 이하", "bound", dict(value=5, unit="mm", op="<=")),
    ("길이", "5 mm 미만", "bound", dict(value=5, unit="mm", op="<")),
    ("길이", "최소 5 mm", "bound", dict(value=5, unit="mm", op=">=")),
    ("길이", "최대 5 mm", "bound", dict(value=5, unit="mm", op="<=")),
    ("전압", "≤ 1.2 kV", "bound", dict(value=1200, unit="V", op="<=")),
    (
        "전압",
        "220 V ±10%",
        "tolerance",
        dict(base=220, tol_kind="relative", tol_value=10, unit="V"),
    ),
    (
        "전압",
        "250 mV ± 2%",
        "tolerance",
        dict(base=0.25, tol_kind="relative", tol_value=2, unit="V"),
    ),
    (
        "길이",
        "10 ± 0.5 cm",
        "tolerance",
        dict(base=100, tol_kind="absolute", tol_value=5, unit="mm"),
    ),
    ("치수", "100 × 200 × 300 mm", "dimension", dict(dims=[100, 200, 300], unit="mm")),
    ("치수", "3 x 1 cm", "dimension", dict(dims=[30, 10], unit="mm")),
    ("전압", "5 mV (25℃)", "numeric", dict(value=0.005, unit="V", condition="25 °C")),
    ("전압", "5 mV (85°C)", "numeric", dict(value=0.005, unit="V", condition="85 °C")),
    ("재질", " 알루미늄 ", "text", dict(value="알루미늄")),
]

# Raw value, extra input, expected status and reason, required L4 reason.
OTHER = [
    ("1500 W", dict(raw_name="전압"), "preserved", "unit_conflict", "unit_context"),
    ("2 W ~ 5 V", {}, "preserved", "unit_conflict", "unit_context"),
    ("2 W ±1 V", {}, "preserved", "unit_conflict", "unit_context"),
    ("5 V", dict(unit="W"), "preserved", "unit_conflict", "unit_context"),
    ("10 A", {}, "preserved", "unsupported_unit", "unit_context"),
    ("2 × 5 W", {}, "preserved", "unclear_dimensions", "dimension_context"),
    ("5 mv", {}, "preserved", "unsupported_unit", "unit_context"),
    ("5 mV (가열 후)", {}, "partial", "unsupported_condition", "condition_scope"),
    ("1,50 W", {}, "invalid", "number_format", None),
    ("0,005 V", {}, "preserved", "ambiguous_separator", "number_format"),
    ("1 W", dict(raw_name="전압 (V)"), "preserved", "label_unit_mismatch", "unit_context"),
    ("2 × 5 mm", dict(raw_name="수량"), "preserved", "unclear_dimensions", "dimension_context"),
    ("8x8×1mm(철)", {}, "partial", "unsupported_condition", "condition_scope"),
    ("2 ~100 mA", {}, "preserved", "unsupported_unit", "unit_context"),
    ("1.2.3 V", {}, "invalid", "number_format", None),
    ("20~10 mm", {}, "invalid", "reversed_range", None),
    ("≥ 10 mm 미만", {}, "invalid", "multiple_operators", None),
    ("5 ±-1 mm", {}, "invalid", "signed_tolerance", None),
    ("1.123456789012345678 V", {}, "preserved", "json_precision", None),
    ("ABC-100", dict(kind="model"), "preserved", "model", None),
    ("ABC-100A", dict(kind="model"), "preserved", "model", None),
    ("ABC 100", dict(kind="model"), "preserved", "model", None),
    ("  Ab-C  100-A  ", dict(kind="model"), "normalized", "model", None),
    ("가나다", dict(kind="party", raw_name="판매사"), "normalized", "party", None),
    (
        "가나다",
        dict(kind="party", raw_name="업체명"),
        "preserved",
        "no_explicit_role",
        "party_role",
    ),
    ("-", {}, "missing", "missing_symbol", None),
    (" \t", {}, "missing", "blank", None),
    (None, {}, "missing", "null", None),
    (False, {}, "invalid", "unsupported_raw_type", None),
    ("5 V", dict(uncertain=True), "partial", "uncertain_observation", "check_reading"),
    ("O.5 V", dict(uncertain=True), "partial", "unsupported_expression", "check_reading"),
    (None, dict(read_state="failed"), "unreadable", "read_failed", None),
    ("1.5 kW", dict(raw_name=""), "partial", "no_label", "spec_name"),
]


class Phase5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = dict(rule_version=VERSION, body=[], media=[], synthetic=[])

    def check(self, group, field, status, review=None):
        original = deepcopy(field)
        out = normalize(field)
        self.assertEqual(out["input"], original)
        self.assertEqual(encode(out["input"]), encode(original))
        self.assertEqual(out["status"], status, original.get("raw_value"))
        if review:
            self.assertIn(review, out["l4_reasons"])
        self.assertEqual(json.loads(encode(out)), out)
        self.assertEqual(encode(normalize(out["input"])), encode(out))
        if out["product_spec"] is not None:
            self.assertEqual(
                set(out["product_spec"]), {"spec_name", "raw_value", "spec_type", "spec_data"}
            )
            self.assertEqual(out["product_spec"]["raw_value"], original["raw_value"])
        self.results[group].append(dict(result=out, passed=True, expected_status=status))
        return out

    def test_payloads(self):
        for label, raw, typ, data in VALID:
            field = dict(raw_name=label, raw_value=raw, kind="text" if typ == "text" else "spec")
            out = self.check("synthetic", field, "normalized")
            self.assertEqual(
                out["product_spec"],
                dict(
                    spec_name=label.strip().rstrip("："),
                    raw_value=raw,
                    spec_type=typ,
                    spec_data=data,
                ),
            )
            if "unit" in data and "value" in data and typ == "numeric":
                again = normalize(
                    dict(
                        raw_name=label,
                        raw_value=data["value"],
                        unit=data["unit"],
                        condition=data.get("condition"),
                    )
                )
                self.assertEqual(again["spec_data"], data)

    def test_safeguards(self):
        for raw, options, status, reason, review in OTHER:
            field = {"raw_name": "항목", "raw_value": raw, **options}
            out = self.check("synthetic", field, status, review)
            self.assertEqual(out["reason"], reason)
            self.assertIsNone(out["product_spec"])
            if field.get("kind") == "model":
                self.assertEqual(out["value"], raw.strip())
            if field.get("kind") == "party":
                self.assertEqual(
                    out.get("role"), "seller" if field["raw_name"] == "판매사" else None
                )
        self.check("synthetic", {"presence": "absent"}, "missing")

    def test_refs_and_hold(self):
        ctx = dict(
            context_id="c",
            scope_ref="p",
            kind="spec_raw",
            assignment_status="held",
            evidence_refs=["a", "b", "c1", "d"],
            label_refs=["a"],
            value_refs=["b"],
            unit_refs=["c1"],
            condition_refs=["d"],
        )
        l1 = dict(
            listing={"listing_id": "p"},
            spec_context=[ctx],
            documents=[dict(document_id="doc")],
            evidence=[
                dict(evidence_id=k, raw_value=v, document_id="doc", presence="present")
                for k, v in zip(ctx["evidence_refs"], ["전압", "5", "mV", "25℃"], strict=False)
            ],
            holds=[
                dict(target_ref="c", evidence_refs=["a"], hold_id="h", conflict_refs=["a", "b"])
            ],
        )
        before = deepcopy(l1)
        field = body_field(l1, ctx)
        out = self.check("synthetic", field, "normalized", "existing_hold")
        self.assertIn("conflict", out["l4_reasons"])
        self.assertEqual(
            out["product_spec"]["spec_data"], dict(value=0.005, unit="V", condition="25 °C")
        )
        self.assertEqual(l1, before)
        self.assertEqual(out["input"]["source"]["holds"], before["holds"])
        bad = deepcopy(l1)
        bad["evidence"].pop()
        self.check(
            "synthetic", body_field(bad, bad["spec_context"][0]), "invalid", "check_evidence"
        )
        duplicate = deepcopy(l1)
        duplicate["evidence"].append(duplicate["evidence"][0])
        out = self.check(
            "synthetic",
            body_field(duplicate, duplicate["spec_context"][0]),
            "invalid",
            "check_evidence",
        )
        self.assertEqual(out["reason"], "duplicate_evidence_id")
        for reason in ("item_scope", "spec_name_equivalence", "body_media_conflict"):
            field = dict(
                raw_name="길이",
                raw_value="1 cm",
                source={"refs": ["body:a", "media:b"]},
                l4_reasons=[reason],
            )
            out = self.check("synthetic", field, "normalized", reason)
            self.assertEqual(out["product_spec"]["spec_data"], dict(value=10, unit="mm"))

    @archive_only
    def test_local_l1(self):
        sources = [PHASE1, CLASSIFICATION, LEDGERS / "상품별참조.jsonl.gz"]
        sources.extend(
            LEDGERS / "대장" / (name + ".jsonl.gz")
            for name in ("조사단위", "판독과영역", "상품별쪽연결", "표와셀", "적용범위후보")
        )
        before = {p: digest(p) for p in sources}
        with closing(sqlite3.connect(PHASE1.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            for key, group, cid, raw, status, expected in BODY:
                rows = db.execute(
                    "SELECT sha256,url,revision,path,l1 FROM versions WHERE listing=?", (key,)
                ).fetchall()
                self.assertEqual(len(rows), 1)
                sha, url, rev, path, doc = rows[0]
                before[L0 / path] = digest(L0 / path)
                self.assertEqual(before[L0 / path], sha)
                l1 = json.loads(doc)
                (ctx,) = [c for c in l1[group + "_context"] if c["context_id"] == cid]
                field = body_field(l1, ctx, version=dict(sha256=sha, url=url, revision=rev))
                self.assertEqual(field["raw_value"], raw)
                out = self.check("body", field, status)
                self.assertIsNone(out["product_spec"])
                if expected in ("manufacturer", "brand"):
                    self.assertEqual(out["role"], expected)
                elif expected:
                    self.assertIn(expected, out["l4_reasons"])
                self.assertEqual(l1, json.loads(doc))

        sample = read_sample({row[0] for row in MEDIA})
        for uid, _table, _index, _raw, _status, _data in MEDIA:
            meta = sample["observations"][uid]["unit"]
            path = L0 / meta["path"]
            before[path] = digest(path)
            self.assertEqual(before[path], meta["hash"])
        for uid, table, index, raw, status, data in MEDIA:
            label = index - 1 if table and uid != "U05140" else None
            field = media_field(
                sample, uid, uid + "." + table if table else None, value=index, label=label
            )
            self.assertEqual(field.get("raw_value"), raw)
            out = self.check(
                "media", field, status, "check_reading" if status == "partial" else None
            )
            self.assertEqual(out.get("spec_data"), data)
            if status == "normalized":
                self.assertIn("model_scope", out["l4_reasons"])
                self.assertEqual(
                    out["product_spec"],
                    dict(
                        spec_name="검출거리",
                        raw_value=raw,
                        spec_type="range" if uid == "U04574" else "numeric",
                        spec_data=data,
                    ),
                )
            else:
                self.assertIsNone(out["product_spec"])
            if uid == "U12013":
                self.assertEqual(field["source"]["refs"], ["F32105", "F32106"])
            if uid == "U10519":
                self.assertEqual(out["reason"], "no_text")
        self.results["protected"] = {}
        for path, sha in before.items():
            after = digest(path)
            self.assertEqual(sha, after)
            self.results["protected"][path.name] = dict(before=sha, after=after)


if __name__ == "__main__":
    run = unittest.main(exit=False)
    if not run.result.wasSuccessful():
        raise SystemExit(1)
    if (
        run.result.testsRun
        != unittest.defaultTestLoader.loadTestsFromTestCase(Phase5).countTestCases()
    ):
        raise SystemExit(0)
    results = Phase5.results
    results["counts"] = {
        group: dict(Counter(row["result"]["status"] for row in results[group]))
        for group in ("body", "media", "synthetic")
    }
    results["tests_passed"] = run.result.testsRun
    target = PROJECT / "validation/phase5/phase5_results.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(encode(results) + "\n", encoding="utf-8")
    print(results["counts"])
