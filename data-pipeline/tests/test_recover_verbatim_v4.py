import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import recover_verbatim_v4 as v4


class VerbatimTest(unittest.TestCase):
    def test_no_numeric_conversion(self):
        for raw in (
            "2,300W x 1,100L x 1,900H",
            "1,200Pairs/8hours",
            "2RT",
            "100 L (28 gallon)",
            "3/4 inch",
            "Up to 8 bar",
            " 1/24000 ",
        ):
            s = v4.text_spec(dict(spec_name="Rating", raw_value=raw))
            self.assertEqual(
                (s["raw_value"], s["spec_type"], s["spec_data"]), (raw, "text", {"value": raw})
            )

    def test_qualifiers(self):
        for f in [dict(raw_unit="kW"), dict(condition="at 25°C")]:
            with self.assertRaisesRegex(ValueError, "detached"):
                v4.text_spec(dict(spec_name="Power", raw_value="5", **f))
        v4.text_spec(
            dict(spec_name="Power (kW)", raw_value="5 at 25°C", raw_unit="kW", condition="at 25°C")
        )

    def test_scope(self):
        for raw in ("2RT (optional)", "10% above OEM", "별매", "Rating"):
            with self.assertRaises(ValueError):
                v4.text_spec(dict(spec_name="Rating", raw_value=raw))

    def test_dimensions(self):
        u = dict(quantity_kind="voltage", canonical_unit="V")
        v4.check_dimension(u, dict(verified_quantity="전압", verified_unit="V"))
        for qty, unit in [("frequency", "Hz"), ("전압", "A"), ("electric_current", "V")]:
            with self.assertRaisesRegex(ValueError, "dimension_conflict"):
                v4.check_dimension(u, dict(verified_quantity=qty, verified_unit=unit))

    def test_v3_and_competing_claims(self):
        def row(n, label, worker=1):
            return dict(
                key=str(n),
                worker=worker,
                line=n,
                listing="L",
                item_id=1,
                spec_name=label,
                spec_data=dict(kind="text", value=str(n)),
            )

        held = {}
        kept = v4.merge(
            [row(1, "Weight", 0)],
            [row(2, "Weight"), row(3, "Size"), row(4, "Size"), row(5, "Flow")],
            held,
        )
        self.assertEqual([x["key"] for x in kept], ["5"])
        self.assertEqual(set(held), {"2", "3", "4"})
        self.assertTrue(v4.base.same_label("무게(Weight)", "Weight"))

    def test_offline_reservation_and_resume(self):
        req = json.dumps(dict(input='{"claims":[]}', max_output_tokens=4400)).encode()
        with (
            TemporaryDirectory() as folder,
            patch.object(v4, "LOG", Path(folder) / "reviews.jsonl"),
            patch.object(v4.batch.llm, "credentials", return_value="test"),
            patch.object(v4.batch.llm, "send", return_value=("http_500", None)) as send,
        ):
            _, usage = v4.review({"post": req}, True)
            self.assertEqual(usage["calls"], 1)
            self.assertEqual(usage["outstanding"], v4.batch.nano(12000, 4400) / 1e9)
            v4.review({"post": req}, True)
            self.assertEqual(send.call_count, 1)
            with v4.batch.offline():
                v4.review({"post": req}, False)
                with self.assertRaisesRegex(ValueError, "missing saved response"):
                    v4.review({"post": req, "next": req + b" "}, False)

    def test_confirm_alone_insufficient(self):
        x = dict(key="k", decision=dict(candidate={}, part=0))
        for verdict, issues in [("confirm", ["unit"]), ("hold", []), ("reject", [])]:
            with self.assertRaisesRegex(ValueError, "review_"):
                v4.recover({}, x, dict(verdict=verdict, issues=issues, reason="r"))
