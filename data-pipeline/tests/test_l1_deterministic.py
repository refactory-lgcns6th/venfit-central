"""L1 schema and parser integration tests."""

import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.normalization.normalize import body_field, normalize
from parsers.l1_parser import load_mapping, main, parse_l1

SCHEMAS = Path(__file__).resolve().parents[1] / "schemas"
L1 = "l1_schema.json"
MAP = "source_mapping.schema.json"

MAPPINGS = SCHEMAS.parent / "mappings"
DAEDANHAE = MAPPINGS / "daedanhae.yaml"
FIXTURE = SCHEMAS.parent / "fixtures" / "l1" / "daedanhae_sample.json"
SAMPLE = json.loads(FIXTURE.read_text(encoding="utf8"))["documents"][0]["data"]


def document(kind, data):
    return dict(document_id=kind, document_type=kind, l0_ref="fixture:" + kind, data=data)


def parse_sample(markup):
    return parse_l1(DAEDANHAE, [document("dom", markup)], listing_id="listing")


def json_rule(name, path, target, op="copy_raw"):
    return dict(
        id=name,
        source_field_ids=[name],
        match=dict(kind="json", path=path),
        scope=dict(within="document", value="self"),
        operation=op,
        target=dict(context=target, kind=name),
        on_ambiguous="held",
    )


def parse_json(data, *rules):
    config = dict(
        source_id="fixture", version="1.0", rules=[json_rule("key", "/id", "listing"), *rules]
    )
    return parse_l1(config, [document("json", data)], listing_id="listing")


def observation(data):
    row = parse_json(
        json.dumps(dict(id="001", **data)),
        json_rule("value", "/value", "evidence", "preserve_only"),
    )
    return row, row["evidence"][-1]


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            # PowerShell 7 provides a JSON Schema validator on the bundled runtime.
            script = """
            $ErrorActionPreference = 'Stop'
            while ($line = [Console]::ReadLine()) {
                $file, $data = $line.Split('|', 2)
                $ok = Test-Json -Json $data -SchemaFile $file -ErrorAction SilentlyContinue
                [Console]::WriteLine([int]$ok)
            }
            """
            cls.proc = subprocess.Popen(
                ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
                cwd=SCHEMAS,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            cls.addClassCleanup(cls.proc.wait)
            cls.addClassCleanup(cls.proc.stdout.close)
            cls.addClassCleanup(cls.proc.stdin.close)
            cls.validators = None
        else:
            cls.validators = {}
            for name in (L1, MAP):
                schema = json.loads((SCHEMAS / name).read_text(encoding="utf8"))
                Draft202012Validator.check_schema(schema)
                cls.validators[name] = Draft202012Validator(schema)

    def check(self, data, valid=True, name=L1):
        if self.validators:
            errors = list(self.validators[name].iter_errors(data))
            self.assertEqual(not errors, valid, errors)
        else:
            self.proc.stdin.write(name + "|" + json.dumps(data, allow_nan=False) + "\n")
            self.proc.stdin.flush()
            self.assertEqual(self.proc.stdout.readline().strip(), str(int(valid)))

    def setUp(self):
        self.row = parse_sample(SAMPLE)

    def test_daedanhae(self):
        self.check(load_mapping(DAEDANHAE), name=MAP)
        self.check(self.row)
        self.assertEqual(self.row, parse_sample(SAMPLE))
        self.assertEqual(self.row["listing"]["source_listing_key"], "001")
        fee, price = self.row["commercial_context"]
        self.assertEqual(price["kind"], "list_price_raw")
        self.assertEqual(fee["kind"], "processing_fee_raw")
        evidence = {x["evidence_id"]: x["raw_value"] for x in self.row["evidence"]}
        self.assertEqual(
            [evidence[x] for x in fee["evidence_refs"]], ["가공비", " 1BOX 10FEET 3.3M "]
        )
        self.assertEqual(self.row["spec_context"][0]["assignment_status"], "unclassified")
        self.assertFalse(self.row["listing_items"])
        fee["pre_quote_recommendation_allowed"] = True
        self.check(self.row, False)

    def test_fixture_file_replay(self):
        def replay():
            sample = json.loads(FIXTURE.read_text(encoding="utf8"))
            return parse_l1(DAEDANHAE, **sample)

        first = replay()
        self.check(first)
        self.assertEqual(first["source"], {"source_id": "daedanhae", "mapping_version": "1.0"})
        self.assertEqual(first["listing"]["listing_id"], "daedanhae:001")
        self.assertEqual(first["listing"]["source_listing_key"], "001")
        self.assertEqual(
            [ev["raw_value"] for ev in first["evidence"]],
            [
                "상품코드",
                "001",
                "가공비",
                " 1BOX 10FEET 3.3M ",
                "정가",
                "1,000원",
                "모델명",
                "AX / BX",
                "규격",
                "1BOX 10FEET 3.3M",
                "001",
                "001",
                "11",
                "12",
                "001",
            ],
        )
        self.assertEqual(first["holds"], [])
        self.assertEqual(
            json.dumps(first, ensure_ascii=False, allow_nan=False),
            json.dumps(replay(), ensure_ascii=False, allow_nan=False),
        )

    def test_strict_rejects_empty_mapping(self):
        with self.assertRaisesRegex(ValueError, "strict: empty rules"):
            load_mapping(dict(source_id="empty", version="1", rules=[]), strict=True)

    def replay_source(self, source, expected):
        path = FIXTURE.with_name(source + "_sample.json")
        mapping = MAPPINGS / (source + ".yaml")
        config = load_mapping(mapping, strict=True)
        self.check(config, name=MAP)

        def replay():
            return parse_l1(mapping, strict=True, **json.loads(path.read_text(encoding="utf8")))

        row = replay()
        self.check(row)
        self.assertEqual(json.dumps(row), json.dumps(replay()))
        self.assertEqual(row["source"]["source_id"], source)
        if source != "ssangyongtms":
            self.assertFalse(row["listing_items"])
        evidence = row["evidence"]
        self.assertEqual(
            json.dumps([ev.get("raw_value", "<absent>") for ev in evidence[: len(expected)]]),
            json.dumps(expected),
        )
        self.assertEqual(len({ev["evidence_id"] for ev in evidence}), len(evidence))
        self.assertEqual(
            {ev["rule_id"] for ev in evidence},
            {r["id"] for r in config["rules"] if r["id"] != "detail_frame_html"},
        )
        return row

    def test_devicemart_replay(self):
        row = self.replay_source(
            "devicemart",
            ["DM001", "상품번호", "DM001"] + ["DM001"] * 4 + [1, 2, 3, 4, "", "0", 0, "<absent>"],
        )
        missing = row["evidence"][14]
        self.assertEqual(
            [e.get("raw_value") for e in row["evidence"][15:]],
            ["A", "A", None, "", "0", "0", 0, None],
        )
        self.assertEqual(missing["presence"], "absent")
        self.assertNotIn("raw_type", missing)
        self.assertNotIn("raw_value", missing)
        self.assertEqual(row["holds"][0]["reason"], "missing")

    def test_komachine_replay(self):
        row = self.replay_source(
            "komachine", [12001, "12001 synthetic", ["AX / BX", "AX / BX"], "AX / BX", "AX / BX"]
        )
        self.assertEqual(row["listing"]["evidence_refs"], ["e0"])
        self.assertEqual(len(row["product_context"]), 6)
        self.assertNotEqual(
            row["evidence"][3]["locator"]["path"], row["evidence"][4]["locator"]["path"]
        )
        self.assertFalse(row["holds"])
        self.assertEqual([c["kind"] for c in row["party_context"]], ["company_key"])

    def test_komachine_company_translations_without_inferred_role(self):
        sample = json.loads(FIXTURE.with_name("komachine_sample.json").read_text(encoding="utf8"))
        page = sample["documents"][0]["data"]["props"]["pageProps"]
        page["company"] = {"i18n": [{"locale": "ko", "name": "페이지 업체"}]}
        page["product"]["company"]["i18n"] = [
            {"locale": "en", "name": "Example"},
            {"locale": "ja"},
            {"locale": "ko", "name": "현대산업기계(주)"},
        ]
        row = parse_l1(MAPPINGS / "komachine.yaml", strict=True, **sample)
        self.check(row)
        self.assertEqual(row["source"]["mapping_version"], "1.1")
        self.assertFalse(row["holds"])
        names = [c for c in row["party_context"] if c["kind"] == "company_name"]
        normalized = [normalize(body_field(row, c)) for c in names]
        self.assertEqual([n["value"] for n in normalized], ["Example", "현대산업기계(주)"])
        for n in normalized:
            self.assertEqual(n["reason"], "no_explicit_role")
            self.assertNotIn("role", n)
        (name,) = normalized[1]["input"]["source"]["evidence"]
        self.assertEqual(name["locator"]["path"], "/props/pageProps/product/company/i18n/2/name")
        (locale,) = [
            e
            for e in row["evidence"]
            if e["rule_id"] == "company_locale"
            and e["locator"]["parent_ref"] == name["locator"]["parent_ref"]
        ]
        self.assertEqual(locale["raw_value"], "ko")

    def test_ssangyongtms_replay(self):
        row = self.replay_source("ssangyongtms", ["501", "501", "V-01", "V-02", "red", None])
        self.assertEqual(row["evidence"][5]["raw_type"], "null")
        self.assertEqual(
            [e["locator"]["parent_ref"] for e in row["evidence"][2:6]],
            ["/hasVariant/0", "/hasVariant/1"] * 2,
        )

        self.assertEqual(
            [x["source_item_key"] for x in row["listing_items"]],
            ["P0000ABC000A", "P0000ABC000B", "P0000ABC000C"],
        )
        for item in row["listing_items"]:
            self.assertIsNone(item["product_id"])
            for ref in item["registration_refs"]:
                ev = next(e for e in row["evidence"] if e["evidence_id"] == ref)
                self.assertEqual(ev["source_field_id"], "option_value_mapper")
                self.assertEqual(ev["raw_value"], item["source_item_key"])

    def test_daara_replay(self):
        row = self.replay_source("daara", ["701", "제품 번호", "701", "모델명", "AX / BX"])
        self.assertEqual(row["listing"]["evidence_refs"], ["e0", "e1", "e2"])
        self.assertEqual(row["product_context"][0]["evidence_refs"], ["e3", "e4"])

    def test_gobizkorea_replay(self):
        row = self.replay_source("gobizkorea", ["GS001", "GDS_GS001", "KAMZ / KAMQ"])
        self.assertEqual(row["listing"]["evidence_refs"], ["e0"])
        self.assertEqual(row["product_context"][0]["evidence_refs"], ["e2"])

    def test_tradekorea_replay(self):
        row = self.replay_source("tradekorea", ["801", "801", "801", "KR", "Part #", "156.567", ""])
        self.assertEqual(row["listing"]["evidence_refs"], ["e0"])
        self.assertEqual(row["evidence"][6]["presence"], "present")

    def test_multidocument_regression(self):
        from copy import deepcopy

        for source, field, expected, missing in [
            ("daedanhae", "form_option", "11", "value"),
            ("devicemart", "package_number", "0", "package_option_seq1"),
            ("komachine", "localized_name", "AX", "name"),
            ("ssangyongtms", "variant_name", "AX", "name"),
            ("daara", "title_raw", "AX / BX", "content"),
            ("gobizkorea", "goods_name", "AX", "gdsNm"),
            ("tradekorea", "input_name", "AX", "value"),
        ]:
            with self.subTest(source=source):
                path = FIXTURE.with_name(source + "_sample.json")
                sample = json.loads(path.read_text(encoding="utf8"))
                docs = sample["documents"]
                duplicate = deepcopy(docs[1 if source in ("ssangyongtms", "devicemart") else 0])
                duplicate["document_id"] = "repeat"
                incomplete = deepcopy(duplicate)
                incomplete["document_id"] = "missing"
                data = incomplete["data"]
                if source == "komachine":
                    del data["props"]["pageProps"]["product"]["i18n"][0][missing]
                elif source == "ssangyongtms":
                    del data["hasVariant"][0][missing]
                elif source == "devicemart":
                    del data[0][missing]
                elif source == "gobizkorea":
                    del data["data"][missing]
                else:
                    incomplete["data"] = data.replace(f'{missing}="{expected}"', "", 1)
                docs.extend([duplicate, incomplete])
                mapping = MAPPINGS / (source + ".yaml")
                row = parse_l1(mapping, strict=True, **sample)
                self.check(row)
                self.assertEqual(row, parse_l1(mapping, strict=True, **sample))
                hits = [e for e in row["evidence"] if e["rule_id"] == field]
                self.assertEqual(
                    next(e for e in hits if e["document_id"] == "repeat")["raw_value"], expected
                )
                absent = next(e for e in hits if e["document_id"] == "missing")
                self.assertEqual(absent["presence"], "absent")
                self.assertNotIn("raw_value", absent)
                self.assertNotIn("raw_type", absent)
                self.assertTrue(
                    any(absent["evidence_id"] in h["evidence_refs"] for h in row["holds"])
                )
                self.assertEqual(len(row["listing_items"]), 3 if source == "ssangyongtms" else 0)

    def test_registration_and_stock_are_independent(self):
        sample = json.loads(
            FIXTURE.with_name("ssangyongtms_sample.json").read_text(encoding="utf8")
        )
        data = sample["documents"][-1]["data"]
        mapper = data["option_value_mapper"]
        mapper["녹색"] = mapper["적색"]
        del mapper["황색"]
        mapping = MAPPINGS / "ssangyongtms.yaml"
        row = parse_l1(mapping, strict=True, **sample)
        self.check(row)
        (item,) = row["listing_items"]
        self.assertEqual(len(item["registration_refs"]), 2)
        del data["option_value_mapper"]
        stock_only = parse_l1(mapping, strict=True, **sample)
        self.check(stock_only)
        self.assertEqual(stock_only["listing_items"], [])

    def test_operations(self):
        config = load_mapping(DAEDANHAE)
        rule = config["rules"][0]
        rule["constraints"] = {"key_paths": ["product.id", "item.product_id"]}
        for op in (
            "copy_raw",
            "map_exact",
            "link_by_key",
            "link_structure",
            "preserve_only",
            "regex_split",
            "classify",
            "eval",
            None,
        ):
            with self.subTest(operation=op):
                rule["operation"] = op
                self.check(config, op not in ("regex_split", "classify", "eval", None), MAP)
        rule["operation"] = "copy_raw"
        rule["match"]["regex"] = ".*"
        self.check(config, False, MAP)

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_cli_batch(self):
        code, output, err = self.invoke("--batch")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.invoke("--batch"), (code, output, err))
        rows = json.loads(output)
        expected = {
            "daara": "701",
            "daedanhae": "001",
            "devicemart": "DM001",
            "gobizkorea": "GS001",
            "komachine": 12001,
            "ssangyongtms": "501",
            "tradekorea": "801",
        }
        self.assertEqual([r["source"]["source_id"] for r in rows], sorted(expected))
        for row in rows:
            source = row["source"]["source_id"]
            with self.subTest(source=source):
                self.check(row)
                self.assertEqual(row["listing"]["source_listing_key"], expected[source])
                self.assertEqual(row["listing"]["listing_id"], f"{source}:{expected[source]}")
                for ev in row["evidence"]:
                    self.assertFalse(ev["rule_id"].startswith("test_only:"))

    def test_cli_strict(self):
        code, out, err = self.invoke(
            "--strict", "--mapping", str(DAEDANHAE), "--fixture", str(FIXTURE)
        )
        self.assertEqual((code, err), (0, ""))
        self.check(json.loads(out))
        code, out, err = self.invoke("--batch", "--strict")
        self.assertEqual((code, out, err), self.invoke("--batch"))
        config = load_mapping(DAEDANHAE)
        config["rules"][-1]["id"] = "test_only:processing_fee"
        with self.assertRaisesRegex(ValueError, "test-only"):
            parse_l1(config, [], listing_id="listing", strict=True)

    def test_cli_strict_all_mappings(self):
        for source in (
            "devicemart",
            "komachine",
            "ssangyongtms",
            "daara",
            "gobizkorea",
            "tradekorea",
        ):
            with self.subTest(source=source):
                path = FIXTURE.with_name(source + "_sample.json")
                code, out, err = self.invoke("--strict", "--fixture", str(path))
                self.assertEqual((code, err), (0, ""))
                self.check(json.loads(out))

    def test_cli_strict_preflight(self):
        original = Path.read_text

        def read_mapping(path, *args, **kwargs):
            if path.suffix == ".yaml":
                yaml = original(DAEDANHAE, *args, **kwargs)
                if path.stem == "tradekorea":
                    return yaml.replace("id: processing_fee", "id: test_only:processing_fee")
                return yaml
            return original(path, *args, **kwargs)

        with (
            patch.object(Path, "read_text", read_mapping),
            patch("parsers.l1_parser.parse_l1") as parse,
        ):
            code, out, err = self.invoke("--batch", "--strict")
            parse.assert_not_called()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("tradekorea.yaml: strict: test-only rule", err)

    def test_cli_rejects_invalid_output(self):
        with patch("parsers.l1_parser.parse_l1", return_value={"schema_version": "1.0"}):
            code, out, err = self.invoke("--fixture", str(FIXTURE))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)

    def test_absent(self):
        self.row, ev = observation({})
        self.assertEqual(ev["presence"], "absent")
        self.check(self.row)
        for key, value in (("raw_type", "null"), ("raw_value", None)):
            ev[key] = value
            self.check(self.row, False)
            del ev[key]
        ev["presence"] = "present"
        self.check(self.row, False)

    def test_native_values(self):
        for kind, value, notation in [
            ("null", None, "ordinary"),
            ("string", "", "blank"),
            ("string", "0", "ordinary"),
            ("number", 0, "ordinary"),
            ("string", "-", "missing_symbol"),
            ("string", " ", "blank"),
            ("boolean", False, "ordinary"),
        ]:
            with self.subTest(value=value):
                row, ev = observation({"value": value})
                self.assertEqual((ev["raw_type"], ev["notation"]), (kind, notation))
                self.check(row)
                actual = json.loads(json.dumps(ev))["raw_value"]
                self.assertIs(type(actual), type(value))
                self.assertEqual(actual, value)
                ev["raw_type"] = "number" if kind != "number" else "string"
                self.check(row, False)

    def test_repeated_and_exact_scope(self):
        extra = "<dl><dt>가공비</dt><dd> 1BOX 10FEET 3.3M </dd></dl>"
        other = "<dl><dt>추가가공비</dt><dd>999</dd></dl>"
        row = parse_sample(SAMPLE.replace("</form>", extra + other + "</form>"))
        self.check(row)
        self.assertEqual(len(row["commercial_context"]), 3)
        a, b = row["evidence"][3:6:2]
        self.assertEqual(a["raw_value"], b["raw_value"])
        self.assertNotEqual(a["locator"]["path"], b["locator"]["path"])
        self.assertNotEqual(a["evidence_id"], b["evidence_id"])
        self.assertEqual(row["listing_items"], [])

    def test_forbidden_operation_precedes_input(self):
        def unreadable():
            raise AssertionError("L0 accessed before mapping validation")
            yield

        yaml_text = DAEDANHAE.read_text(encoding="utf8")
        bad = yaml_text.replace("operation: map_exact", "operation: regex_split", 1)
        with self.assertRaisesRegex(ValueError, "Unsupported operation"):
            parse_l1(bad, unreadable(), listing_id="listing")
        with self.assertRaises(ValueError):
            parse_l1(
                yaml_text.replace("tag:", "regex: x, tag:"), unreadable(), listing_id="listing"
            )

    def test_registered_keys_and_repeated_paths(self):
        rule = json_rule("variant", "/variants/*/code", "listing_items", "link_by_key")
        rule["constraints"] = dict(
            key_paths=["/variants/*/code", "/variants/*/registered"],
            registered_only=True,
            same_parent=True,
        )
        data = {
            "id": 0,
            "variants": [
                {"code": "0", "registered": "0"},
                {"code": "0", "registered": "0"},
                {"code": "0", "registered": 0},
            ],
        }
        row = parse_json(data, rule)
        self.check(row)
        (item,) = row["listing_items"]
        self.assertEqual(item["source_item_key"], "0")
        self.assertEqual(len(item["registration_refs"]), 4)
        self.assertEqual(row["holds"][0]["reason"], "key_conflict")
        self.assertEqual(row["listing"]["source_listing_key"], 0)

    def test_structure_and_unclassified_spec(self):
        row = parse_json(
            {"id": "a", "cells": ["1 x 2", "1 x 2"]},
            json_rule("cell", "/cells/*", "structure_context", "link_structure"),
            json_rule("spec", "/cells/*", "spec_context"),
        )
        self.check(row)
        self.assertEqual([c["order"] for c in row["structure_context"]], [0, 1])
        self.assertEqual(
            [s["assignment_status"] for s in row["spec_context"]], ["unclassified", "unclassified"]
        )
        self.assertEqual(row["listing_items"], [])

    def test_csv_url_and_dom_attribute(self):
        key = json_rule("key", "/id", "listing")
        key["match"] = dict(kind="url", parameter="goodsNo")
        cells = json_rule("brand", "/brand", "party_context")
        cells["match"] = dict(kind="csv", column="brand")
        attr = json_rule("code", "/code", "product_context")
        attr["match"] = dict(kind="dom", tag="span", attribute="data-code")
        attr["scope"] = dict(within="form", value="attribute")
        docs = [
            document("url", "https://example.invalid/?goodsNo=001"),
            document("csv", "brand,id\nA,1\nA,1\n"),
            document(
                "dom",
                '<div><span data-code="outside"></span><form>'
                '<span data-code=""></span><span></span></form></div>',
            ),
        ]
        row = parse_l1(
            dict(source_id="fixture", version="1", rules=[key, cells, attr]),
            docs,
            listing_id="listing",
        )
        self.check(row)
        self.assertEqual(
            [e.get("raw_value", "missing") for e in row["evidence"]],
            ["001", "A", "A", "", "missing"],
        )
        self.assertEqual(row["holds"][0]["reason"], "missing")

    def test_conflict(self):
        row = parse_sample(SAMPLE.replace("3.3M </dd>", "3.3M </dd><dd>0</dd>"))
        self.check(row)
        self.assertEqual([c["kind"] for c in row["commercial_context"]], ["list_price_raw"])
        (rel,) = [r for r in row["relations"] if r["status"] == "held"]
        (hold,) = row["holds"]
        self.assertEqual(rel["status"], "held")
        self.assertEqual(rel["hold_id"], hold["hold_id"])
        self.assertEqual(hold["target_ref"], rel["relation_id"])
        self.assertEqual(hold["conflict_refs"], ["e3", "e4"])
        del rel["hold_id"]
        self.check(row, False)


if __name__ == "__main__":
    unittest.main()
