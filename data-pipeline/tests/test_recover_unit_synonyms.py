import unittest

from scripts import recover_unit_synonyms as v3


def decision(kind="current", alias="electric current", unit="mA", raw="75mA"):
    facts = [
        dict(field="spec_name", verbatim_excerpt="Rating"),
        dict(field="raw_value", verbatim_excerpt=raw),
    ]
    if unit:
        facts.append(dict(field="raw_unit", verbatim_excerpt=unit))
    u = dict(
        spec_kind="quantity",
        quantity_kind=kind,
        canonical_unit=unit,
        expression_kind="scalar",
        unit_basis="explicit" if unit else "none",
    )
    w = dict(
        spec_kind="quantity",
        verified_quantity=alias,
        verified_unit=unit,
        expression_preserved=True,
        unit_status="verified",
    )
    return dict(
        status="held",
        reason="unit_disagreement",
        part=1,
        candidate=dict(kind="spec", parent="s", unit=u, facts=facts, evidence=facts),
        review=dict(verdict="confirm", issues=[], unit=w, citations=facts),
    )


class SynonymsTest(unittest.TestCase):
    sales = {(1, "s"): {}}

    def test_exact_alias_preserves_review_and_scales(self):
        for alias in ("electric current", "electric_current", "전류"):
            d = decision(alias=alias)
            result = v3.recover(d, self.sales)
            p = result["normalization"]["product_spec"]
            self.assertEqual(p["spec_data"], {"unit": "A", "value": 0.075})
            self.assertEqual(p["raw_value"], "75mA")
            self.assertEqual(d, decision(alias=alias))

    def test_no_fuzzy_match_or_dimension_change(self):
        for alias in (
            None,
            "75",
            "전압",
            "전류 ",
            "Electric Current",
            "electric current: 75",
            "power",
        ):
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "unmapped"):
                v3.recover(decision(alias=alias), self.sales)
        for kind, alias in (
            ("mass", "mass_density"),
            ("temperature", "temperature difference"),
            ("number", "ratio"),
            ("length", "area_dimensions"),
        ):
            with self.assertRaisesRegex(ValueError, "unmapped"):
                v3.recover(decision(kind, alias), self.sales)

    def test_review_and_parent_required(self):
        for field, value in (
            ("verdict", "hold"),
            ("issues", ["issue"]),
            ("unit_status", "uncertain"),
            ("expression_preserved", 1),
            ("verified_unit", "MA"),
        ):
            d = decision()
            r = d["review"]
            (r if field in r else r["unit"])[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "outside_scope"):
                v3.recover(d, self.sales)
        with self.assertRaisesRegex(ValueError, "unverified_parent"):
            v3.recover(decision(), {(0, "s"): {}})
        with self.assertRaisesRegex(ValueError, "not_candidate"):
            v3.recover(dict(decision(), reason="other"), self.sales)

    def test_l2_rejects_conflicting_raw_unit(self):
        with self.assertRaisesRegex(ValueError, "unit_conflict"):
            v3.recover(decision(raw="75A"), self.sales)

    def test_only_unitless_integer_count(self):
        d = decision("number", "count", None, "4")
        self.assertEqual(
            v3.recover(d, self.sales)["normalization"]["product_spec"]["spec_data"], {"value": 4}
        )
        for raw in ("-1", "1.5"):
            with self.assertRaisesRegex(ValueError, "not_count"):
                v3.recover(decision("number", "count", None, raw), self.sales)

    def test_merge_preserves_prior_and_holds_conflicting_pair(self):
        def row(i, name, value, worker=1):
            return dict(
                worker=worker,
                line=i,
                item_id=1,
                spec_name=name,
                spec_data={"value": value},
                key=str(i),
            )

        old = row(1, "Weight", 5, 0)
        kept, held = v3.base.merge(
            [
                old,
                row(2, "Weight", 6),
                row(3, "Height", 7),
                row(4, "Height", 8),
                row(5, "무게(Weight)", 5),
            ]
        )
        self.assertEqual(kept, [])
        self.assertEqual(
            held,
            {"2": "existing_conflict", "3": "conflict", "4": "conflict", "5": "existing_duplicate"},
        )
