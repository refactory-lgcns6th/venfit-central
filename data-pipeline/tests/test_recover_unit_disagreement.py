import unittest

from l4 import v2_batch as batch
from scripts.recover_unit_disagreement import recover


def decision(raw="1,200kg", unit="kg", code="kg", quantity="mass", verified="1200", shape="scalar"):
    facts = [
        dict(field=k, verbatim_excerpt=v)
        for k, v in (("raw_value", raw), ("raw_unit", unit), ("spec_name", "Attribute"))
    ]
    candidate = dict(
        kind="spec",
        parent="s",
        facts=facts,
        evidence=[],
        unit=dict(
            spec_kind="quantity",
            canonical_unit=code,
            quantity_kind=quantity,
            unit_basis="explicit",
            expression_kind=shape,
        ),
    )
    review = dict(
        verdict="confirm",
        issues=[],
        citations=[],
        unit=dict(
            spec_kind="quantity",
            verified_quantity=verified,
            verified_unit=code,
            expression_preserved=True,
            unit_status="verified",
        ),
    )
    return dict(
        part=0, candidate=candidate, review=review, status="held", reason="unit_disagreement"
    )


def data(d):
    return recover(d, {(0, "s")})["normalization"]["product_spec"]


class RecoveryTest(unittest.TestCase):
    def test_regression(self):
        self.assertEqual(data(decision())["spec_data"], dict(value=1200, unit="kg"))
        p = data(decision("5.5kw", "kw", "kW", "power", "5.5"))
        self.assertEqual(p["raw_value"], "5.5kw")
        self.assertEqual(p["spec_data"], dict(value=5500, unit="W"))
        live = decision("5.5kw", "kw", "kW", "power", "power")
        self.assertEqual(batch.specification(live["candidate"], live["review"])["product_spec"], p)
        with self.assertRaisesRegex(ValueError, "unit_conflict"):
            batch.specification(live["candidate"], live["review"], legacy=True)
        p = data(decision("-10℃~+5℃", "℃", "°C", "temperature", "-10~+5", "range"))
        self.assertEqual((p["spec_data"]["min"], p["spec_data"]["max"]), (-10, 5))

    def test_expression(self):
        for raw, unit, code, q, verified, shape in [
            ("3ms 이하", "ms", "ms", "time", "≤3 ms", "bound"),
            ("-30℃ ~ 70℃", "℃", "°C", "temperature", "-30 to 70", "range"),
            ("10±0.2mm", "mm", "mm", "length", "10±0.20", "tolerance"),
            ("3×4cm", "cm", "cm", "length", "3 x 4", "dimension"),
        ]:
            self.assertEqual(
                data(decision(raw, unit, code, q, verified, shape))["spec_type"], shape
            )

    def test_conflicts(self):
        for q in (
            "length",
            "질량",
            "1201",
            "-1200",
            "1,20,0",
            "1200g",
            "1200 or 1300",
            "≤1200",
            "1200 (max)",
            None,
            1200,
        ):
            with self.subTest(q=q), self.assertRaisesRegex(ValueError, "unit_disagreement"):
                data(decision(verified=q))
        for verified in ("10", "10~6", "10~5", "5~-10", "-10~5°F", "-10×5"):
            with self.subTest(verified=verified), self.assertRaises(ValueError):
                data(decision("-10℃~+5℃", "℃", "°C", "temperature", verified, "range"))
        for value in (">3", "<3", "3"):
            with self.assertRaises(ValueError):
                data(decision("3ms 이하", "ms", "ms", "time", value, "bound"))
        with self.assertRaises(ValueError):
            data(decision("5.5KW", "KW", "kW", "power", "5.5"))

    def test_gate(self):
        for field, value in (
            ("verdict", "hold"),
            ("issues", ["conflict"]),
            ("unit_status", "ambiguous"),
            ("expression_preserved", False),
            ("verified_unit", "g"),
        ):
            d = decision()
            r = d["review"]
            (r if field in r else r["unit"])[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                data(d)
        with self.assertRaisesRegex(ValueError, "unverified_parent"):
            recover(decision(), {(1, "s")})
        with self.assertRaisesRegex(ValueError, "not_candidate"):
            data(dict(decision(), reason="review_hold"))

    def test_contracts(self):
        d = decision()
        with self.assertRaisesRegex(ValueError, "unit_disagreement"):
            batch.specification(d["candidate"], d["review"], legacy=True)
        r = d["review"]
        r["unit"]["verified_quantity"] = "mass"
        self.assertEqual(batch.specification(d["candidate"], r)["quantity"], "mass")
        for schema, legacy in ((batch.REVIEW, False), (batch.LEGACY_REVIEW, True)):
            unit = schema["properties"]["reviews"]["items"]["properties"]["unit"]["anyOf"][0]
            valid = batch.Draft202012Validator(unit["properties"]["verified_quantity"]).is_valid
            self.assertTrue(valid("mass") and valid(None))
            self.assertEqual(valid("1200"), legacy)
            self.assertEqual(valid("electric current"), legacy)
