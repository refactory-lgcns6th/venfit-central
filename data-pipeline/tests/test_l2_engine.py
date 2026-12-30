"""Structured L1 scenarios. No pre-built decisions or status inputs to Engine."""

import sys
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.engine import Engine, Sale, Spec
from parsers.l1_parser import parse_l1


def sample(*rows):
    # Each object is one source row. Preserve the raw types and occurrence positions.
    result = dict(
        schema_version="1.0",
        source=dict(source_id="test", mapping_version="1.0"),
        listing=dict(listing_id="test:7", source_listing_key="7", evidence_refs=["listing"]),
        listing_items=[],
        documents=[dict(document_id="d", document_type="json", l0_ref="memory:rows")],
        evidence=[],
        relations=[],
        holds=[],
    )
    for name in ("product", "structure", "spec", "option", "party", "commercial"):
        result[name + "_context"] = []
    for i, row in enumerate(({"listing": "7"}, *rows)):
        for field, value in row.items():
            path = f"/{i}/{field}"
            kind = {
                str: "string",
                bool: "boolean",
                int: "number",
                list: "array",
                type(None): "null",
            }[type(value)]
            result["evidence"].append(
                dict(
                    evidence_id=field if not i else f"{i}.{field}",
                    rule_id=field,
                    document_id="d",
                    source_field_id=field,
                    presence="present",
                    raw_value=value,
                    raw_type=kind,
                    notation="missing_symbol" if value == "-" else "ordinary",
                    locator=dict(
                        kind="json",
                        path=path,
                        parent_ref=f"/{i}",
                        occurrence_index=len(result["evidence"]),
                        structure_ref=None,
                    ),
                )
            )
    return result


def hold(row, eid, conflict):
    row["relations"].append(
        dict(
            relation_id="r1",
            from_ref=eid,
            to_ref="test:7",
            relation_type="model",
            status="held",
            hold_id="h1",
            evidence_refs=[eid, conflict],
        )
    )
    row["holds"].append(
        dict(
            hold_id="h1",
            scope="code",
            target_ref="r1",
            reason="key_conflict",
            evidence_refs=[eid, conflict],
            conflict_refs=[eid, conflict],
        )
    )


def sale(engine, i=1):
    return Sale(
        **{
            field: engine.refs[f"{i}.{field}"]
            for field in ("code", "owner", "registered", "stock", "label", "offer", "purchasable")
            if f"{i}.{field}" in engine.refs
        }
    )


def run_one(**row):
    engine = Engine(sample(row), "rev")
    return engine.run([sale(engine)]).decisions[0]


A = dict(code="A", registered=True, owner="7")
B = dict(code="B", registered=True, owner="7")


class Scenarios(unittest.TestCase):
    def test_T01_repeated_registration(self):
        row = sample(A, B, A)
        before = deepcopy(row)
        e = Engine(row, "v")
        out = e.run([sale(e, i) for i in (1, 2, 3)])
        self.assertEqual(len(out.new_items), 2)
        self.assertEqual(
            {r.key for r in out.decisions[0].evidence_refs if r.key.endswith(".code")},
            {"1.code", "3.code"},
        )
        self.assertEqual(row, before)

    def test_T02_a_missing_key(self):
        row = sample(A)
        del row["listing"]["source_listing_key"]
        with self.assertRaisesRegex(ValueError, "missing listing key"):
            Engine(row, "v")

    def test_T02_b_conflict(self):
        row = sample(dict(other="8"))
        row["listing"]["evidence_refs"].append("1.other")
        with self.assertRaisesRegex(ValueError, "conflicting listing keys"):
            Engine(row, "v")

    def test_T02_c_missing_owner(self):
        d = run_one(code="A", registered=True)
        self.assertEqual(
            (d.status, d.reason_code, d.listing_item_id), ("held", "missing_evidence", None)
        )

    def test_T02_d_wrong_owner(self):
        for owner in ("8", 7):
            d = run_one(**dict(A, owner=owner))
            self.assertEqual((d.status, d.reason_code), ("held", "listing_mismatch"))
            self.assertTrue(d.conflict_refs)

    def test_T02_e_separate_addon(self):
        d = run_one(code="B", owner="8", offer="additional")
        self.assertEqual((d.status, d.reason_code), ("excluded", "additional_product"))

    def test_T03_delimiter(self):
        d = run_one(code="A/B")
        self.assertEqual((d.status, d.reason_code), ("held", "ambiguous_model"))
        self.assertIsNotNone(d.candidate_ref)

    def test_T04_quote_vs_comparison(self):
        e = Engine(sample(dict(code="A", offer="quote"), dict(code="B", offer="comparison")), "v")
        out = e.run([sale(e), sale(e, 2)])
        self.assertEqual([d.status for d in out.decisions], ["confirmed", "excluded"])
        self.assertEqual(len(out.new_items), 1)

    def test_T05_equal_values_wrong_row(self):
        e = Engine(sample(A, dict(applies="A", value=10), dict(applies="B", value=10)), "v")
        a, r = sale(e), e.refs
        good, wrong, mixed = e.run(
            [a],
            [
                Spec(a, r["2.value"], r["2.applies"]),
                Spec(a, r["3.value"], r["3.applies"]),
                Spec(a, r["3.value"], r["2.applies"]),
            ],
        ).decisions[1:]
        self.assertEqual(
            [good.status, wrong.status, mixed.status], ["confirmed", "excluded", "held"]
        )
        self.assertEqual(good.evidence_refs, (r["2.value"], r["2.applies"]))
        self.assertEqual(mixed.reason_code, "row_assignment_uncertain")

    def test_T06_stock_only(self):
        d = run_one(code="A", stock=10)
        self.assertEqual((d.status, d.listing_item_id), ("held", None))

    def test_T07_missing_not_zero(self):
        for raw, expected in [
            ("-", "ambiguous_missing_value"),
            (0, "spec_assignment_confirmed"),
            ("0", "spec_assignment_confirmed"),
            (None, "missing_evidence"),
        ]:
            e = Engine(sample(A, dict(applies="A", value=raw)), "v")
            a = sale(e)
            d = e.run([a], [Spec(a, e.refs["2.value"], e.refs["2.applies"])]).decisions[-1]
            self.assertEqual(d.reason_code, expected)
            self.assertEqual(e.raw(d.evidence_refs[0]), raw)

    def test_T08_preserve_hold_and_other_reasons(self):
        row = sample(dict(A, owner="8"))
        hold(row, "1.code", "1.owner")
        before = deepcopy(row)
        e = Engine(row, "v")
        d = e.run([sale(e)]).decisions[0]
        self.assertEqual(d.reason_codes, ("inherited_hold", "listing_mismatch"))
        self.assertEqual(d.dependency_refs, (e.relation("r1"),))
        self.assertEqual(d.inherited_hold_refs[0].key, "h1")
        self.assertEqual(row, before)

    def test_T09_shared(self):
        e = Engine(sample(A, B, dict(applies=["A", "B"], value=10)), "v")
        sales = [sale(e), sale(e, 2)]
        specs = [Spec(s, e.refs["3.value"], e.refs["3.applies"]) for s in sales]
        a, b = e.run(sales, specs).decisions[-2:]
        self.assertEqual(a.evidence_refs, b.evidence_refs)
        self.assertNotEqual(a.listing_item_id, b.listing_item_id)
        for d in (a, b):
            self.assertEqual(d.reason_code, "shared_spec_confirmed")

    def test_T10_price_lead_time(self):
        row = sample(A, dict(price=12, lead=3))
        row["commercial_context"] = [
            dict(pre_quote_recommendation_allowed=False, evidence_refs=["2.price", "2.lead"])
        ]
        e = Engine(row, "v")
        d = e.run([sale(e)]).decisions[0]
        self.assertIs(d.to_record()["pre_quote_recommendation_allowed"], False)
        self.assertFalse({"2.price", "2.lead"} & {r.key for r in d.evidence_refs})
        row["commercial_context"][0]["pre_quote_recommendation_allowed"] = True
        with self.assertRaises(ValueError):
            Engine(row, "v")

    def test_T11_single_no_options(self):
        d = run_one(code="pump", offer="single")
        self.assertEqual(d.reason_code, "single_sales_item_confirmed")
        self.assertIsNotNone(d.listing_item_id)

    def test_T12_no_inference(self):
        d = run_one(code=None, label="pump")
        self.assertEqual((d.reason_code, d.listing_item_id), ("item_count_uncertain", None))

    def test_T13_same_label(self):
        e = Engine(sample(dict(A, label="red"), dict(B, label="red")), "v")
        out = e.run([sale(e), sale(e, 2)])
        self.assertEqual(len({i.decision.listing_item_id for i in out.new_items}), 2)

    def test_T14_replay(self):
        row = sample(A, dict(code="C"), A)

        def replay(order):
            e = Engine(row, "v")
            return e.run([sale(e, i) for i in order])

        out = replay([1, 2, 3])
        self.assertEqual(out, replay([3, 2, 1]))
        self.assertEqual([d.status for d in out.decisions], ["confirmed", "held"])

    def test_T15_no_bypass(self):
        row = sample(A, dict(A, offer="additional"), dict(applies="A", value=10))
        hold(row, "1.code", "1.owner")
        e = Engine(row, "v")
        for i in (1, 2):
            a = sale(e, i)
            out = e.run([a], [Spec(a, e.refs["3.value"], e.refs["3.applies"])])
            self.assertFalse(out.new_items)
            for d in out.decisions:
                self.assertEqual((d.status, d.reason_code), ("held", "inherited_hold"))
                self.assertEqual(d.inherited_hold_refs[0].key, "h1")
                self.assertEqual({r.key for r in d.conflict_refs}, {"1.code", "1.owner"})
            self.assertIn("dependency_unconfirmed", out.decisions[-1].reason_codes)

    def test_T16_independent(self):
        row = sample(A, B)
        hold(row, "1.code", "1.owner")
        e = Engine(row, "v")
        a, b = e.run([sale(e), sale(e, 2)]).decisions
        self.assertEqual((a.status, b.status), ("held", "confirmed"))
        indirect = replace(sale(e, 2), relations=(e.relation("r1"),))
        self.assertEqual(e.run([indirect]).decisions[0].reason_code, "inherited_hold")

    def test_T17_scope(self):
        e = Engine(sample(A, B, dict(applies="B", value="steel")), "v")
        sales = [sale(e), sale(e, 2)]
        specs = [Spec(s, e.refs["3.value"], e.refs["3.applies"]) for s in sales]
        a, b = e.run(sales, specs).decisions[-2:]
        self.assertEqual((a.status, b.status), ("excluded", "confirmed"))
        self.assertNotEqual(a.listing_item_id, b.listing_item_id)
        self.assertEqual(a.evidence_refs, b.evidence_refs)

    def test_T18_scope(self):
        row = sample(A)
        e = Engine(row, "v")
        for field in (
            "source_id",
            "schema_version",
            "mapping_version",
            "listing_id",
            "document_id",
            "locator",
            "revision",
            "content",
        ):
            other = deepcopy(row)
            if field == "document_id":
                for doc in other["documents"] + other["evidence"]:
                    doc[field] = "other"
            elif field == "locator":
                other["evidence"][1][field]["occurrence_index"] += 1
            elif field == "content":
                other["evidence"][1]["raw_value"] = "new"
            elif field != "revision":
                target = (
                    other["listing"]
                    if field == "listing_id"
                    else (other if field == "schema_version" else other["source"])
                )
                target[field] = "other"
            foreign = Engine(other, "v2" if field == "revision" else "v")
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "foreign"):
                e.run([sale(foreign)])

    def test_T19_availability(self):
        for value, expected in [(None, "unknown"), (False, "unavailable"), (True, "available")]:
            d = run_one(**(A if value is None else dict(A, purchasable=value)))
            self.assertEqual((d.status, d.purchase_availability), ("confirmed", expected))

    def test_equal_unverified_candidates_keep_distinct_locations(self):
        e = Engine(sample(dict(code="A/B"), dict(code="A/B")), "v")
        a, b = e.run([sale(e), sale(e, 2)]).decisions
        self.assertEqual((a.status, b.status), ("held", "held"))
        self.assertNotEqual(a.candidate_ref, b.candidate_ref)

    def test_hold_alias_and_shared_listing_key(self):
        row = sample(A, B)
        hold(row, "1.code", "listing")
        alias = deepcopy(row["evidence"][1])
        alias.update(evidence_id="alias", rule_id="other_rule")
        alias["locator"]["occurrence_index"] = len(row["evidence"])
        row["evidence"].append(alias)
        e = Engine(row, "v")
        a = replace(sale(e), code=e.refs["alias"])
        held, independent = e.run([a, sale(e, 2)]).decisions
        self.assertEqual((held.reason_code, independent.status), ("inherited_hold", "confirmed"))

    def test_held_spec_cannot_be_excluded_or_block_independent_row(self):
        row = sample(A, dict(applies="B", value=10), dict(applies="A", value=10))
        hold(row, "2.value", "2.applies")
        e = Engine(row, "v")
        a = sale(e)
        specs = [Spec(a, e.refs[f"{i}.value"], e.refs[f"{i}.applies"]) for i in (2, 3)]
        parent, held, independent = e.run([a], specs).decisions
        self.assertEqual(
            (parent.status, held.reason_code, independent.status),
            ("confirmed", "inherited_hold", "confirmed"),
        )
        self.assertEqual(held.listing_item_id, parent.listing_item_id)

    def test_option_row_number_is_not_registration_code(self):
        row = sample(A)
        row["evidence"][1]["rule_id"] = "option_row"
        e = Engine(row, "v")
        out = e.run([sale(e)])
        self.assertFalse(out.new_items)
        self.assertEqual(out.decisions[0].reason_code, "item_identity_uncertain")

    def test_existing_l1_item_from_parser(self):
        mapping = dict(source_id="ssangyongtms", version="1.0", rules=[])
        for name, context, kind in [
            ("id", "listing", "source_listing_key"),
            ("code", "listing_items", "registered_order_code"),
        ]:
            rule = dict(
                id=name,
                source_field_ids=[name],
                match=dict(kind="json", path="/" + name),
                scope=dict(within="document", value="self"),
                operation="copy_raw",
                target=dict(context=context, kind=kind),
                on_ambiguous="held",
            )
            if name == "code":
                rule["constraints"] = dict(registered_only=True, raw_type="string")
            mapping["rules"].append(rule)
        docs = [
            dict(
                document_id="doc",
                document_type="json",
                l0_ref="memory:doc",
                data=dict(id="7", code="A"),
            )
        ]
        row = parse_l1(mapping, docs, listing_id="ssangyongtms:7")
        e = Engine(row, "rev")
        out = e.run([Sale(e.refs["e1"])])
        self.assertEqual(
            out.decisions[0].listing_item_id, row["listing_items"][0]["listing_item_id"]
        )
        self.assertFalse(out.new_items)


if __name__ == "__main__":
    unittest.main()
