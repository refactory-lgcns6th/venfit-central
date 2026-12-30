import json
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from l4 import table_extractor as te

from scripts import recover_multimodel_tables_v5 as v5


def mapping(names, columns=False):
    return dict(
        is_spec_table=True,
        orientation="models_in_columns" if columns else "models_in_rows",
        model_axis_mapping=[dict(index=i, listing_item_id=i + 10) for i in (2, 3)],
        spec_axis_mapping=[
            dict(index=j, spec_name=name, header_unit=unit, is_valid_spec=True)
            for j, (name, unit) in enumerate(names, 2)
        ],
    )


class TableTest(unittest.TestCase):
    items = {12: "A-1", 13: "A-2"}

    def test_basic_torque_preserves_literal_unit(self):
        name = "BasicTorque(kg·cm)"
        spec = te.product_spec(name, "5,730")
        self.assertEqual(spec["spec_data"], {"value": 5730, "unit": "kg·cm"})
        self.assertEqual(spec["raw_value"], "5,730")
        for raw in ("5,73", "5,730 max.", "1 / 2"):
            self.assertEqual(te.product_spec(name, raw)["spec_type"], "text")

    def extract(self, grid, m):
        return list(te.extract(grid, m, self.items, Counter()))

    def test_spans_and_literal_evidence(self):
        (grid,) = (
            te.html_tables("""<table><tr><th>Model</th><th>Weight (kg)</th><th>Material</th></tr>
            <tr><td>A-1</td><td rowspan=2>1,200</td><td>SUS304</td></tr>
            <tr><td>A-2</td><td>—</td></tr></table>""")
        )
        self.assertIs(grid[2, 2], grid[3, 2])
        rows = self.extract(grid, mapping([("Weight (kg)", "kg"), ("Material", "")]))
        self.assertEqual(
            [(x["item_id"], x["raw_value"]) for x in rows],
            [(12, "1,200"), (12, "SUS304"), (13, "1,200")],
        )
        self.assertEqual(rows[2]["spec_data"], {"value": 1200, "unit": "kg"})
        self.assertEqual(rows[2]["origin"], [2, 2])
        self.assertEqual(rows[2]["evidence_loc"], "/div/table/tr[2]/td[2]")

    def test_columns_no_fill_down(self):
        (g,) = te.html_tables("""<table><tr><th>Model<th>A-1<th>A-2</tr>
            <tr><td>Power (kW)<td colspan=2>2.5</tr><tr><td>Material<td>PE<td></tr></table>""")
        rows = self.extract(g, mapping([("Power (kW)", "kW"), ("Material", "")], True))
        self.assertEqual([x["raw_value"] for x in rows], ["2.5", "PE", "2.5"])
        self.assertEqual(rows[-1]["spec_data"], {"value": 2500, "unit": "W"})
        self.assertEqual(rows[-1]["col"], 3)

    def test_shared_model_pairs_preserve_each_witness_and_origin(self):
        (grid,) = te.html_tables("""<table>
            <tr><th rowspan=2>Model</th><th colspan=2>Series</th></tr>
            <tr><th>A-1</th><th>A-2</th></tr>
            <tr><th>Operating Pressure (bar)</th><td colspan=2>5</td></tr>
            <tr><th>Price</th><td colspan=2>100</td></tr>
            <tr><th>Weight (kg)</th><td>2</td><td></td></tr></table>""")
        pairs = list(te.shared_model_pairs(grid, self.items))
        self.assertEqual(
            [
                (ident, [h.raw_text for h in path], (value.row, value.col), (model.row, model.col))
                for ident, path, value, model in pairs
            ],
            [
                (12, ["Operating Pressure (bar)"], (3, 2), (2, 2)),
                (13, ["Operating Pressure (bar)"], (3, 2), (2, 3)),
            ],
        )

    def test_shared_model_pairs_require_every_covered_model(self):
        (grid,) = te.html_tables("""<table>
            <tr><th>Model</th><th>Weight (kg)</th><th>Other measurement</th></tr>
            <tr><td>A-1</td><td rowspan=2>5</td><td rowspan=3>10</td></tr>
            <tr><td>A-2</td></tr>
            <tr><td>unknown</td><td></td></tr></table>""")
        pairs = [
            (ident, value.raw_text)
            for ident, _, value, _ in te.shared_model_pairs(grid, self.items)
        ]
        self.assertEqual(pairs, [(12, "5"), (13, "5")])

    def test_untrusted_axes(self):
        g = te.text_table("Model\tWidth (mm)\nA-1\t10\nA-2\t10", "detail")
        m = mapping([("Width (mm)", "mm")])
        m["model_axis_mapping"][0]["listing_item_id"] = 13
        self.assertEqual([x["row"] for x in self.extract(g, m)], [3])
        m["spec_axis_mapping"][0]["spec_name"] = "Height (mm)"
        self.assertEqual(self.extract(g, m), [])
        m["model_axis_mapping"][1]["listing_item_id"] = 999
        m["spec_axis_mapping"][0]["spec_name"] = "Width (mm)"
        self.assertEqual(self.extract(g, m), [])

    def test_text_offsets_and_commercial_exclusions(self):
        text = "Model|Price|Weight|MOQ|Packing|Remark|Input|Material\r\nA-1|30| - |2|6|note|220/380V|Option"
        g = te.text_table(text, "p", "|")
        for x in g.values():
            self.assertEqual(text[x.start : x.end], x.raw_text)
        m = mapping([(name, "") for name in text.splitlines()[0].split("|")[1:]])
        self.assertEqual([x["raw_value"] for x in self.extract(g, m)], ["220/380V"])
        m["is_spec_table"] = False
        self.assertEqual(self.extract(g, m), [])

    def test_neighboring_model_block(self):
        g = te.text_table("Model\tL\tModel\tW\nA-1\t6\tX\t9", "p")
        rows = self.extract(g, mapping([("L", ""), ("Model", ""), ("W", "")]))
        self.assertEqual([x["raw_value"] for x in rows], ["6"])

    def test_title_and_unit_evidence(self):
        (g,) = te.html_tables("""<table><tr><td colspan=2>Pipe</tr><tr><td colspan=2>Unit: mm</tr>
            <tr><th>Model<th>Diameter</tr><tr><td>A-1<td>90</tr></table>""")
        m = mapping([("Diameter", "kg")])
        m["model_axis_mapping"] = [dict(index=4, listing_item_id=12)]
        (row,) = self.extract(g, m)
        self.assertEqual(row["spec_data"], dict(value=90, unit="mm"))
        self.assertEqual(len(row["header_locs"]), 2)
        h = te.header(
            te.text_table("Model\tAl(min)", "p"), 2, 2, dict(spec_name="Al(min)", header_unit="min")
        )
        self.assertEqual(h[2], "")

    def test_text_is_not_partially_normalized(self):
        for raw in [
            "220/380V",
            "50/60Hz",
            '1/2" PT',
            "SUS304",
            " 40A ",
            "3.2 x 4P",
            "1~3",
            "1-2",
            "2.5±0.1",
        ]:
            result = te.product_spec("Pipe Size", raw, "mm")
            self.assertEqual(result["spec_type"], "text")
            self.assertEqual(result["spec_data"], {"value": raw})
        for raw in ["", "-", "—", "N/A", "Option"]:
            g = te.text_table("Model\tL\nA-1\t" + raw, "p")
            self.assertEqual(self.extract(g, mapping([("L", "")])), [])

    def test_bilingual_existing(self):
        for a, b in [
            ("Weight(kg)", "무게"),
            ("중량[Kg]", "Weight"),
            ("압력", "압력"),
            ("튜브치수", "TUBE SIZE"),
            ("적용온도 °C", "CORRECT TEMPERATURE TO BE APPLIED (°C)"),
        ]:
            self.assertTrue(v5.equivalent(a, b))
        self.assertFalse(v5.equivalent("Input Voltage", "Output Voltage"))

    def test_checkpoint_no_double_send(self):
        jobs = {"post/T1": te.text_table("Model\tL\nA-1\t6\nA-2\t7", "p")}
        result = mapping([("L", "")])

        def send(req, _):
            body = json.loads(req)
            self.assertIs(body["store"], False)
            self.assertEqual(body["model"], "gpt-6-luna")
            self.assertIn('"status":"reserved"', v5.LOG.read_text())
            return "received", dict(
                status="completed",
                model=body["model"],
                usage=dict(input_tokens=100, output_tokens=100),
                output=[dict(content=[dict(type="output_text", text=json.dumps(result))])],
            )

        with (
            TemporaryDirectory() as tmp,
            patch.object(v5, "LOG", Path(tmp) / "test.jsonl"),
            patch.object(v5.batch.llm, "credentials", return_value="mock"),
            patch.object(v5.batch.llm, "send", side_effect=send) as mock,
        ):
            for live in (True, True, False):
                answers, usage = v5.mappings(jobs, {"post": self.items}, live)
                self.assertEqual(answers["post/T1"], result)
                self.assertEqual(usage["calls"], 1)
            v5.LOG.write_bytes(v5.LOG.read_bytes().splitlines(keepends=True)[0])
            answers, usage = v5.mappings(jobs, {"post": self.items}, True)
            self.assertIsNone(answers["post/T1"])
            self.assertGreater(usage["outstanding"], 0)
            self.assertEqual(mock.call_count, 1)
