"""Contract examples with synthetic, pre-decided outcomes. No attribution engine."""

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.records import Decision, InputRef, Location, NewItem, Ref
from parsers.l1_parser import parse_l1

L1 = Location("detail", "/rows/0")
L2 = Location("detail", "/rows/1")
COPY = Location("copy", "/rows/0")
SCOPE = InputRef("mall", "1.0", "1.0", "mall:7", "snapshot-1", (L1, L2, COPY))
E1, E2, E3 = (Ref(SCOPE, "evidence", f"e{i}", loc) for i, loc in enumerate(SCOPE.locations))
C = Ref(SCOPE, "candidate", "c1")
R = Ref(SCOPE, "relation", "r0")
BASE = Decision(
    decision_id="d1",
    input_ref=SCOPE,
    listing_item_id="A",
    candidate_ref=C,
    decision_type="registered_configuration",
    target_refs=(R,),
    decision_result="A registered under mall:7",
    evidence_refs=(E1,),
    status="confirmed",
    reason_code="registered_configuration_confirmed",
    reason_codes=("registered_configuration_confirmed",),
    conflict_refs=(),
    inherited_hold_refs=(),
    dependency_refs=(),
)


def example(status, reason, result, **fields):
    return replace(
        BASE,
        status=status,
        reason_code=reason,
        reason_codes=(reason,),
        decision_result=result,
        **fields,
    )


def pending(reason, result, **fields):
    return example("held", reason, result, listing_item_id=None, **fields)


class ContractExamples(unittest.TestCase):
    def test_T01_two_registrations_one_repeat(self):
        a = replace(BASE, evidence_refs=(E1, E3))
        b = replace(
            BASE,
            decision_id="d2",
            listing_item_id="B",
            candidate_ref=None,
            target_refs=(E2,),
            evidence_refs=(E2,),
            decision_result="B registered",
        )
        records = [NewItem(d).to_record() for d in (a, b)]
        self.assertEqual({r["listing_item_id"] for r in records}, {"A", "B"})
        self.assertEqual(len(records[0]["evidence_refs"]), 2)
        self.assertIsNone(records[1]["product_id"])

    def assert_input_error(self, error, *payloads):
        # Synthetic mapping and documents only. No L2 status for invalid inputs.
        mapping = dict(
            source_id="gobizkorea",
            version="1.0",
            rules=[
                dict(
                    id="goods_code",
                    source_field_ids=["F00175"],
                    operation="copy_raw",
                    match=dict(kind="json", path="/data/gdsCd"),
                    scope=dict(within="document", value="self"),
                    on_ambiguous="held",
                    target=dict(context="listing", kind="source_listing_key"),
                )
            ],
        )
        docs = [
            dict(
                document_id=f"doc{i}",
                document_type="json",
                l0_ref=f"synthetic:{i}",
                data={"data": payload},
            )
            for i, payload in enumerate(payloads)
        ]
        with self.assertRaisesRegex(ValueError, error):
            parse_l1(mapping, docs, listing_id="gobizkorea:7")

    def test_T02_a_missing_listing_key(self):
        self.assert_input_error("No verified listing key", {})

    def test_T02_b_conflicting_listing_keys(self):
        self.assert_input_error("Conflicting listing keys", {"gdsCd": "7"}, {"gdsCd": "8"})

    def test_T02_c_missing_option_owner(self):
        d = pending("missing_evidence", "Option owner missing", evidence_refs=())
        self.assertIsNone(d.listing_item_id)
        with self.assertRaises(ValueError):
            NewItem(d)

    def test_T02_d_option_owner_mismatch(self):
        d = pending("listing_mismatch", "Option belongs to mall:8", conflict_refs=(E1, E2))
        self.assertEqual(d.status, "held")
        with self.assertRaises(ValueError):
            NewItem(d)

    def test_T02_e_known_additional_product(self):
        d = example("excluded", "additional_product", "Separate add-on outside A")
        with self.assertRaises(ValueError):
            replace(d, evidence_refs=())

    def test_T03_separator_does_not_confirm_split(self):
        d = pending("ambiguous_model", "A/B may be one model", decision_type="sales_model")
        self.assertEqual((d.candidate_ref, d.listing_item_id), (C, None))
        with self.assertRaises(ValueError):
            replace(d, candidate_ref=None)

    def test_T04_comparison_model(self):
        d = example(
            "excluded",
            "comparison_model",
            "B shown for comparison only",
            listing_item_id=None,
            decision_type="sales_model",
        )
        with self.assertRaises(ValueError):
            NewItem(d)

    def test_T05_same_value_other_model_row(self):
        d = example(
            "confirmed",
            "spec_assignment_confirmed",
            "A = 10 mm",
            decision_type="spec_assignment",
            target_refs=(E1,),
        )
        self.assertEqual([r.location for r in d.evidence_refs], [L1])
        self.assertNotIn(E2, d.evidence_refs)  # B also reads 10 mm

    def test_T06_stock_only(self):
        d = pending("registration_unconfirmed", "Stock only, no registration")
        with self.assertRaises(ValueError):
            NewItem(d)

    def test_T07_missing_symbol(self):
        d = example(
            "held",
            "ambiguous_missing_value",
            "Meaning of '-' unresolved",
            decision_type="spec_assignment",
            candidate_ref=None,
        )
        self.assertEqual((d.listing_item_id, d.evidence_refs), ("A", (E1,)))

    def test_T08_inherited_hold(self):
        rel = replace(R, hold_ids=("h0",))
        d = pending(
            "inherited_hold",
            "Unresolved ownership",
            dependency_refs=(rel,),
            inherited_hold_refs=(Ref(SCOPE, "hold", "h0"),),
        )
        for bad in (
            dict(inherited_hold_refs=()),
            dict(dependency_refs=()),
            dict(reason_codes=("missing_evidence",)),
        ):
            with self.assertRaises(ValueError):
                replace(d, **bad)

    def test_T09_explicit_shared_spec(self):
        a = example(
            "confirmed",
            "shared_spec_confirmed",
            "Shared 10 mm",
            candidate_ref=None,
            decision_type="spec_assignment",
            target_refs=(E1,),
        )
        b = replace(a, listing_item_id="B", decision_id="d2")
        self.assertEqual(a.evidence_refs, b.evidence_refs)
        self.assertNotEqual(a.listing_item_id, b.listing_item_id)

    def test_T10_public_price_and_lead_time(self):
        self.assertIs(BASE.to_record()["pre_quote_recommendation_allowed"], False)
        for value in (True, None, 0):
            with self.assertRaises(ValueError):
                replace(BASE, pre_quote_recommendation_allowed=value)

    def test_T11_direct_sale_without_options(self):
        d = example(
            "confirmed",
            "single_sales_item_confirmed",
            "Only A offered",
            decision_type="sales_target",
            candidate_ref=None,
        )
        self.assertEqual(NewItem(d).to_record()["listing_item_id"], "A")
        with self.assertRaises(ValueError):
            replace(d, listing_item_id=None, candidate_ref=C)

    def test_T12_no_model_or_options_no_inference(self):
        d = pending(
            "item_count_uncertain",
            "Unknown count",
            candidate_ref=None,
            decision_type="item_cardinality",
            target_refs=(Ref(SCOPE, "listing", "mall:7"),),
        )
        self.assertIsNone(d.listing_item_id)
        self.assertIsNone(d.candidate_ref)
        with self.assertRaises(ValueError):
            NewItem(d)

    def test_T13_same_label_distinct_codes(self):
        a = replace(BASE, decision_result="Red, code A")
        b = replace(
            BASE,
            decision_id="d2",
            listing_item_id="B",
            decision_result="Red, code B",
            candidate_ref=replace(C, key="c2"),
            evidence_refs=(E2,),
            target_refs=(E2,),
        )
        self.assertNotEqual(a.candidate_ref, b.candidate_ref)
        self.assertNotEqual(a.listing_item_id, b.listing_item_id)

    def test_T14_repeat_record_projection(self):
        record = BASE.to_record()
        self.assertEqual(record, replace(BASE).to_record())
        self.assertEqual(
            set(record),
            set(
                """
            decision_id source_id schema_version mapping_version input_ref listing_id
            listing_item_id candidate_ref decision_type target_refs decision_result
            evidence_refs status reason_code reason_codes conflict_refs inherited_hold_refs
            dependency_refs contract_version pre_quote_recommendation_allowed purchase_availability
        """.split()
            ),
        )
        self.assertEqual(record["contract_version"], "v0.2")

    def test_T15_no_hold_bypass_by_relabeling(self):
        dep = Ref(SCOPE, "decision", "prior", hold_ids=("h0",))
        d = pending(
            "inherited_hold",
            "Prior model unresolved",
            dependency_refs=(dep,),
            inherited_hold_refs=(Ref(SCOPE, "hold", "h0"),),
        )
        d = replace(d, reason_codes=("inherited_hold", "ambiguous_model"))
        self.assertEqual(d.to_record()["reason_codes"], ("inherited_hold", "ambiguous_model"))
        for status, reason in (
            ("confirmed", "sales_model_confirmed"),
            ("excluded", "reference_model"),
        ):
            for field in ("target_refs", "dependency_refs"):
                with self.assertRaises(ValueError):
                    example(
                        status,
                        reason,
                        "Bypass",
                        decision_id="other",
                        candidate_ref=replace(C, key="other"),
                        **{field: (dep,)},
                    )

    def test_T16_independent_item(self):
        a = pending("ambiguous_model", "Model unresolved", decision_type="sales_model")
        b = replace(
            BASE,
            decision_id="d2",
            listing_item_id="B",
            candidate_ref=None,
            decision_result="B registered",
            target_refs=(E2,),
            evidence_refs=(E2,),
        )
        self.assertEqual((a.status, b.status), ("held", "confirmed"))

    def test_T17_exclude_a_assign_b(self):
        a = example(
            "excluded",
            "not_applicable_to_item",
            "Row 2 outside A",
            decision_type="spec_assignment",
            target_refs=(E2,),
            evidence_refs=(E2,),
        )
        b = example(
            "confirmed",
            "spec_assignment_confirmed",
            "Row 2 applies to B",
            decision_type="spec_assignment",
            decision_id="d2",
            listing_item_id="B",
            candidate_ref=None,
            target_refs=(E2,),
            evidence_refs=(E2,),
        )
        self.assertEqual(a.evidence_refs, b.evidence_refs)
        self.assertEqual((a.status, b.status), ("excluded", "confirmed"))

    def test_T18_local_ids_do_not_cross_inputs(self):
        for field in ("listing_id", "source_id", "mapping_version", "schema_version", "revision"):
            foreign = replace(SCOPE, **{field: "other"})
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(BASE, evidence_refs=(replace(E1, input_ref=foreign),))
        for loc in (L2, COPY):
            self.assertNotEqual(E1, replace(E1, location=loc))
        with self.assertRaises(ValueError):
            replace(E1, location=Location("foreign", "/rows/0"))
        with self.assertRaises(ValueError):
            replace(BASE, evidence_refs=(R,))

    def test_T19_registered_stock_unknown(self):
        d = replace(BASE, purchase_availability="unknown")
        self.assertEqual((d.status, d.purchase_availability), ("confirmed", "unknown"))
        with self.assertRaises(ValueError):
            replace(d, purchase_availability=False)


if __name__ == "__main__":
    unittest.main()
