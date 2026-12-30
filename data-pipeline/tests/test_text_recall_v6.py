import json
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from l4 import table_extractor as te

from scripts import recover_text_recall_v6 as r


class RecallTest(unittest.TestCase):
    def test_upper(self):
        root = te.html.fromstring("""<div id="ATTRIBUTES"><table>
          <tr><th>Size</th><td>  10 × 20 mm </td><th>Weight</th><td> 3 kg</td></tr>
          <tr><th>MOQ</th><td>12</td><th>HS Code</th><td>139</td></tr></table></div>""")
        src = {}
        pairs = list(te.attributes(root, src))
        self.assertEqual(
            [(src[h]["text"], src[link_row]["text"]) for h, link_row in pairs],
            [("Size", "10 × 20 mm"), ("Weight", "3 kg")],
        )
        for loc, item in src.items():
            self.assertEqual(root.getroottree().xpath(loc)[0].text_content().strip(), item["text"])

    def test_commercial(self):
        for name in (
            "MOQ",
            "Price",
            "Payment Terms",
            "Lead time",
            "Shipping port",
            "HS 코드",
            "포장수량/박스",
            "박스당 수량",
            "납기",
            "회사소개",
            "Freight",
            "선적항",
            "결제조건",
            "Stock",
            "Packaging",
        ):
            self.assertFalse(te.relevant(name, "10"), name)
        for value in (
            "고품질",
            "친환경",
            "간편 조작",
            "0 mg",
            "N/A",
            "10/box",
            "high quality",
            "$400",
        ):
            self.assertFalse(te.relevant("Feature", value), value)

    def test_scope_and_spans(self):
        models = {1: "T10", 2: "T20"}

        def pairs(table):
            return [
                (i, x.raw_text) for i, _, x, _ in te.spec_pairs(te.text_table(table, "p"), models)
            ]

        self.assertEqual(pairs("Pressure\t4 bar"), [])
        self.assertEqual(pairs("Model\tT10\nPressure\t4 bar"), [(1, "4 bar")])
        self.assertEqual(pairs("전 모델 공통\nPressure\t4 bar"), [(1, "4 bar"), (2, "4 bar")])
        self.assertEqual(
            pairs("Model\tT10\tT20\nPressure\t4 bar\t5 bar"), [(1, "4 bar"), (2, "5 bar")]
        )
        self.assertEqual(pairs("Model\tPressure\nT10\t4 bar\nOther\t5 bar"), [(1, "4 bar")])

    def test_pair_index_only(self):
        jobs = {"k": [dict(item_id=1, spec_name="Power (kW)", header_locs=["h"], evidence_loc="v")]}
        sources = {"k": {"sources": {"h": {"text": "Power (kW)"}, "v": {"text": "2.5"}}}}
        held = Counter()
        (x,) = r.pair_rows(jobs, {"k": {"keep": [-1, 0, 0, 1]}}, sources, held)
        self.assertEqual(x["spec_data"], dict(value=2500, unit="W"))
        self.assertEqual(held["index"], 2)

    def test_quote(self):
        items = {1: dict(raw_model_name="T10"), 2: dict(raw_model_name="T20")}
        text = "T10 재질 SUS304, 전원 220/380V"

        def extract(q, loc="a", i=1):
            return list(
                r.text_rows(
                    "post",
                    items,
                    [["a", text]],
                    dict(specs=[dict(loc=loc, item_id=i, quote=q, name="전원")]),
                    Counter(),
                )
            )

        for args in [("220/380 V",), ("220/380V", "b"), ("220/380V", "a", 2), ("20/380V",), ("",)]:
            self.assertEqual(extract(*args), [])
        (x,) = extract("220/380V")
        self.assertEqual(x["spec_type"], "text")
        self.assertEqual(x["raw_value"], text[x["start"] : x["end"]])
        self.assertEqual(x["spec_data"]["value"], x["raw_value"])
        self.assertFalse(r.scope_ok("T100 10 W", 1, items))
        self.assertFalse(r.scope_ok("T10 and T20 10 W", 1, items))

    def test_dedup(self):
        for a, b in [
            ("Weight (kg)", "중량"),
            ("Size", "외형치수"),
            ("구동방식", "Drive method"),
            ("Material", "재질"),
            ("정격전압", "Rated Voltage"),
            ("IP rating", "보호등급"),
        ]:
            self.assertTrue(r.equivalent(a, b))
        self.assertFalse(r.equivalent("Input Voltage", "Output Voltage"))

        def row(name, val):
            return dict(spec_name=name, raw_value=val, listing="k", item_id=1, track=1)

        prior = {"k": [dict(listing_item_id=1, spec_name="소재")]}
        rows = [row("Weight", "30 kg"), row("중량", "35 kg"), row("Material", "SUS304")]
        self.assertEqual(r.select(rows, prior, Counter()), [])
        self.assertEqual(len(r.select([rows[0]] * 2, prior, Counter())), 1)

    def test_ledger_and_resume(self):
        b = r.batch
        req = r.request("k", 1, {1: dict(raw_item_name="pump", raw_model_name="T")}, [], [])

        def send(body, key):
            self.assertIs(json.loads(body)["store"], False)
            self.assertEqual(json.loads(body)["model"], "gpt-6-luna")
            self.assertEqual(json.loads(path.read_bytes())["status"], "reserved")
            return "received", dict(
                status="completed",
                model="gpt-6-luna",
                usage=dict(input_tokens=12, output_tokens=10),
                output=[dict(content=[dict(type="output_text", text='{"keep":[]}')])],
            )

        with (
            TemporaryDirectory() as folder,
            patch.multiple(
                b, OUTPUTS=r.OUTPUTS, checked=r.checked, RETRY=set(), LIMIT=1, CAP=r.CAP
            ),
            patch.object(b.llm, "credentials", return_value="mock"),
            patch.object(b.llm, "send", side_effect=send) as mock,
        ):
            path = Path(folder) / "test.jsonl"
            for live in (True, True, False):
                ledger = b.Ledger(path, live, 12)
                self.assertEqual(r.review(ledger, 1, {"k": req}), {"k": {"keep": []}})
            path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
            ledger = b.Ledger(path, True, 12)
            self.assertEqual(r.review(ledger, 1, {"k": req}), {"k": None})
            self.assertGreater(ledger.summary()["outstanding"], 0)
            self.assertIsNone(ledger.invoke(req + b" ", "q", 2, 0, "v6"))
            self.assertEqual(ledger.halt, "budget_limit")
            with patch.object(b, "CAP", 1):
                ledger = b.Ledger(Path(folder) / "other.jsonl", True, 12)
                self.assertIsNone(ledger.invoke(req, "k", 1, 0, "v6"))
                self.assertEqual(ledger.halt, "budget_limit")
            mock.assert_called_once()

    def test_qualifiers_and_exact_whitespace(self):
        def extract(text, raw):
            return list(
                r.text_rows(
                    "post",
                    {1: {}},
                    [["a", text]],
                    dict(specs=[dict(loc="a", item_id=1, quote=raw, name="Speed")]),
                    Counter(),
                )
            )

        self.assertFalse(extract("Up to 3500 rpm", "3500 rpm"))
        self.assertFalse(extract("10/20/30 rpm", "10/20/"))
        self.assertFalse(extract("angles such as 30 degrees", "30 degrees"))
        self.assertFalse(extract("Aerosol 420㎖/Can", "Aerosol 420㎖/Can"))
        self.assertFalse(extract("passed ISO9001:2000", "ISO9001:2000"))
        (x,) = extract("100 rpm ", "100 rpm ")
        self.assertEqual(x["raw_value"], "100 rpm ")
        self.assertEqual(x["end"], 8)

    def test_audit_unknown_header_unit_and_translation(self):
        def row(name, raw):
            return dict(listing="k", item_id=1, track=1, table="T1", **te.product_spec(name, raw))

        prior = {"k": [dict(listing_item_id=1, spec_name="측정범위", raw_value="20 mm")]}
        (x,) = r.audited(
            [
                row("Force (tonf)", "3"),
                row("Measuring Range", "30 mm"),
                row("Pole / 4 / 4", "4"),
                row("Lifting Speed (m/min) / mm", "7"),
            ],
            prior,
            Counter(),
        )
        self.assertEqual(x["spec_type"], "text")
        self.assertEqual(x["spec_data"], dict(value="3"))

    def test_description_scope(self):
        src = {
            "1": dict(kind="detail", text="공장 출고 제품으로 반품/교환/환불 불가"),
            "2": dict(kind="media", text="Rated voltage 220V"),
            "3": dict(kind="detail", text="연락처 test@example.com"),
        }
        self.assertEqual(r.details(src), [])
        src["4"] = dict(kind="detail", text="구동 방식은 공압식입니다")
        self.assertEqual(r.details(src), [["4", src["4"]["text"]]])

    def test_equal_values_are_not_duplicate_fields(self):
        prior = {"k": [dict(listing_item_id=1, spec_name="Height", raw_value="10 mm")]}

        def row(name, loc):
            return dict(
                listing="k",
                item_id=1,
                track=1,
                evidence_loc=loc,
                start=0,
                end=5,
                **te.product_spec(name, "10 mm"),
            )

        width = row("Width", "w")
        self.assertEqual(r.audited([width, row("높이", "h")], prior, Counter()), [width])

    def test_repeated_value_requires_unambiguous_field_location(self):
        def extract(text):
            answer = dict(
                specs=[
                    dict(loc="1", item_id=1, quote="10 mm", name=name)
                    for name in ("Width", "Height")
                ]
            )
            rows = r.text_rows("k", {1: {}}, [["1", text]], answer, Counter())
            return {x["spec_name"]: x["start"] for x in r.audited(rows, {"k": []}, Counter())}

        text = "Width: 10 mm; Height: 10 mm"
        self.assertEqual(
            extract(text), {"Width": text.index("10 mm"), "Height": text.rindex("10 mm")}
        )
        self.assertEqual(extract("Width: 10 mm; Width: 10 mm"), {})
        self.assertEqual(extract("Inner Width: 10 mm; Outer Width: 10 mm"), {})
        self.assertEqual(extract("10 mm and 10 mm"), {})
        self.assertEqual(r.quote_start("Width: 1,000 mm; Height: 1", "Width", "1"), -1)

    def test_shared_sentence(self):
        rows = [
            dict(
                listing="k",
                item_id=1,
                track=2,
                evidence_loc="9",
                start=0,
                end=17,
                **te.product_spec(name, "DC motor and fan."),
            )
            for name in ("Drive", "Cooling")
        ]
        held = Counter()
        self.assertEqual(r.audited(rows, {"k": []}, held), [])
        self.assertEqual(held["shared_quote"], 2)

    def test_model_variant_and_sql_line_endings(self):
        self.assertFalse(r.scope_ok("ABC-C charger", 1, {1: dict(raw_model_name="ABC")}))
        with TemporaryDirectory() as tmp:
            seed = r.LiteralSeed(tmp) / "seed.sql"
            seed.write_bytes(b"SELECT 'a\r\nb';\n")
            self.assertEqual(seed.read_text(encoding="utf8").encode(), seed.read_bytes())

    def test_duplicate_dropdown_display(self):
        raw = "CARBON FIBER\r\n + \r\n CARBON FIBER\r\n -"
        x = dict(
            listing="k",
            track=1,
            item_id=1,
            table="KV",
            start=0,
            end=len(raw),
            **te.product_spec("Material", raw),
        )
        (y,) = r.audited([x], {"k": []}, Counter())
        self.assertEqual(raw[y["start"] : y["end"]], "CARBON FIBER")
        self.assertEqual(y["spec_data"]["value"], "CARBON FIBER")
