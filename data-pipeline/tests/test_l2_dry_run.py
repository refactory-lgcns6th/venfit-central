import unittest

from l2.dry_run import bind, candidates
from l2.engine import Engine
from test_l2_engine import hold, sample


def snapshot(source, *rows):
    row = sample(*rows)
    row["source"]["source_id"] = source
    return row


def evaluate(row):
    engine = Engine(row, "test")
    return engine.run(list(candidates(engine))).decisions


class DryRunTests(unittest.TestCase):
    def test_exclusion_requires_same_target_and_no_conflict(self):
        for role, reason in (
            ("additional", "additional_product"),
            ("component", "component_only"),
            ("compatibility", "compatibility_target"),
        ):
            with self.subTest(role=role):
                (d,) = evaluate(snapshot("gobizkorea", dict(model_name="A", offer=role)))
                self.assertEqual((d.status, d.reason_code), ("excluded", reason))
                (d,) = evaluate(snapshot("gobizkorea", dict(model_name="A", **{role: "B"})))
                self.assertEqual(d.status, "held")
                (d,) = evaluate(
                    snapshot("gobizkorea", dict(model_name="A", offer="quote", **{role: "A"}))
                )
                self.assertEqual((d.status, d.reason_code), ("held", "conflicting_evidence"))

    def test_unsupported_and_hold_subset_are_disjoint_from_run(self):
        from collections import Counter

        counts = Counter()
        for i in range(3):
            row = snapshot("ssangyongtms", dict(registered_combinations="map"))
            if i == 0:
                row["evidence"][1].update(raw_type="object", raw_value={"red": "A"})
            if i < 2:
                hold(row, "1.registered_combinations", "listing")
            bind(Engine(row, "rev")).count_input(counts)
        bind(Engine(snapshot("ssangyongtms", dict(variant_sku="X")), "rev")).count_input(counts)
        self.assertEqual(
            (counts["run"], counts["unsupported"], counts["unsupported_with_holds"]), (1, 3, 2)
        )
        self.assertEqual(
            sum(
                counts[r]
                for r in (
                    "combination_map_without_code",
                    "no_candidate_with_l1_holds",
                    "no_variant_or_registration",
                )
            ),
            3,
        )

    def test_header_and_real_mismatch(self):
        for path in ("/tr/th", "/tr/th[1]"):
            row = snapshot("daara", dict(number_row="제품 번호"), dict(number_row="7"))
            _, header, value = row["evidence"]
            header["locator"].update(kind="dom", path=path)
            value["locator"].update(kind="dom", path="/tr/td")
            row["listing"]["evidence_refs"].extend(["1.number_row", "2.number_row"])
            self.assertEqual(len(Engine(row, "v").listing_refs), 3)
            for bad in ("8", 7):
                value["raw_value"] = bad
                with self.assertRaisesRegex(ValueError, "conflicting listing keys"):
                    Engine(row, "v")
            value["raw_value"] = "7"
            header["raw_value"] = "8"
            with self.assertRaises(ValueError):
                Engine(row, "v")

    def test_title_is_not_an_offer(self):
        row = snapshot("tradekorea", dict(input_name="Pump", title_raw="Pump", offer="single"))
        (d,) = evaluate(row)
        self.assertEqual((d.status, d.listing_item_id), ("held", None))
        self.assertFalse(d.pre_quote_recommendation_allowed)

    def test_part_precedes_title_and_revision_isolated(self):
        row = snapshot("tradekorea", dict(part_display="A", input_name="B"))
        first, second = Engine(row, "one"), Engine(row, "two")
        (candidate,) = candidates(first)
        self.assertEqual(first.raw(candidate.code), "A")
        with self.assertRaisesRegex(ValueError, "foreign"):
            second.run([candidate])

    def test_header_only_and_non_dom_key_are_rejected(self):
        row = snapshot("daara", dict(number_row="제품 번호"))
        row["listing"]["evidence_refs"] = ["1.number_row"]
        row["evidence"][1]["locator"].update(kind="dom", path="/tr/th")
        with self.assertRaisesRegex(ValueError, "conflicting listing keys"):
            Engine(row, "v")
        row["listing"]["evidence_refs"].append("listing")
        row["evidence"][1]["locator"]["kind"] = "json"
        with self.assertRaisesRegex(ValueError, "conflicting listing keys"):
            Engine(row, "v")

    def test_direct_offer_scope(self):
        (d,) = evaluate(snapshot("gobizkorea", dict(model_name="M", offer="quote")))
        self.assertEqual(d.reason_code, "sales_model_confirmed")
        (d,) = evaluate(snapshot("gobizkorea", dict(model_name="M"), dict(offer="quote")))
        self.assertEqual(d.status, "held")

    def test_registration_requires_explicit_flag_and_owner(self):
        fields = dict(form_option="A", form_goods="7")
        for flag, expected in [(True, "confirmed"), ("true", "held"), (False, "held")]:
            (d,) = evaluate(snapshot("daedanhae", dict(fields, registered=flag)))
            self.assertEqual(d.status, expected)
        (d,) = evaluate(snapshot("daedanhae", dict(form_option="A", registered=True)))
        self.assertEqual(d.status, "held")

    def test_sibling_order_fields_still_held(self):
        row = snapshot("daedanhae", dict(form_option="A"), dict(form_goods="7"))
        for i, ev in enumerate(row["evidence"][1:], 1):
            parent = f"/form/tr/td/input[{i}]"
            ev["locator"].update(kind="dom", path=parent + "/@value", parent_ref=parent)
        (d,) = evaluate(row)
        self.assertIn("2.form_goods", [r.key for r in d.evidence_refs])
        self.assertEqual(d.status, "held")

    def test_inherited_hold(self):
        row = snapshot("gobizkorea", dict(model_name="M", goods_name="Pump", offer="single"))
        hold(row, "1.model_name", "1.goods_name")
        (d,) = evaluate(row)
        self.assertEqual(d.reason_code, "inherited_hold")

    def test_no_implicit_map_expansion_or_row_registration(self):
        row = snapshot("ssangyongtms", dict(registered_combinations="map"))
        row["evidence"][1].update(raw_type="object", raw_value={"red": "A"})
        self.assertFalse(evaluate(row))
        (d,) = evaluate(
            snapshot("devicemart", dict(option_row="2", option_goods_ref="7", registered=True))
        )
        self.assertEqual(d.status, "held")

    def test_likely_single_items_need_explicit_evidence(self):
        cases = [
            ("daara", dict(model_row="TV500", title_raw="LITZ TV-500")),
            ("daara", dict(model_row="DFCA-4050", title_raw="AL DFCA-4050")),
            ("daara", dict(model_row="VM6500", title_raw="두산 VM6500")),
            ("komachine", dict(stock_entry="TP-34A", description_html="Model TP-34A")),
            ("gobizkorea", dict(model_name="HPC-02", description_html="60W wholesale inquiries")),
            ("tradekorea", dict(input_name="PROGRAM EXCHANGER (KPA-PE10)", title_raw="KPA-PE10")),
        ]
        for mall, fields in cases:
            with self.subTest(mall=mall, fields=fields):
                row = snapshot(mall, fields)
                if mall == "daara":
                    row["evidence"][1]["locator"].update(kind="dom", path="/tr/td")
                engine = Engine(row, "v")
                (binding,) = bind(engine).bindings
                self.assertEqual(set(dict(binding.context)), set(fields))
                self.assertIsNone(binding.sale.offer)
                self.assertIsNone(binding.sale.registered)
                (d,) = engine.run([binding.sale]).decisions
                self.assertEqual((d.status, d.reason_code), ("held", "ambiguous_model"))

    def test_conflict_and_series(self):
        for source, fields in [
            ("komachine", dict(stock_entry="TP-34R", description_html="Model TR-34R")),
            (
                "gobizkorea",
                dict(model_name="JSW & JSSV", description_html="JSW Series / JSSV Series"),
            ),
        ]:
            row = snapshot(source, fields)
            e = Engine(row, "v")
            (b,) = bind(e).bindings
            self.assertEqual(e.raw(dict(b.context)["description_html"]), fields["description_html"])
            self.assertEqual(e.run([b.sale]).decisions[0].status, "held")

    def test_offer_context_same_variant_only(self):
        row = snapshot(
            "ssangyongtms",
            dict(variant_sku="A", offer_state_raw="InStock", offer_seller_ref="vendor"),
            dict(offer_seller_ref="other"),
        )
        for ev, path in zip(
            row["evidence"][1:],
            ("0/sku", "0/offers/availability", "0/offers/seller/@id", "1/offers/seller/@id"),
            strict=False,
        ):
            path = "/hasVariant/" + path
            ev["locator"].update(path=path, parent_ref=path.rpartition("/")[0])
        row["commercial_context"] = [
            dict(evidence_refs=["1.offer_state_raw"], pre_quote_recommendation_allowed=False)
        ]
        engine = Engine(row, "rev")
        (b,) = bind(engine).bindings
        self.assertEqual(
            [engine.raw(r) for role, r in b.context if role.startswith("offer_")],
            ["InStock", "vendor"],
        )
        (d,) = engine.run([b.sale]).decisions
        self.assertEqual((d.status, d.purchase_availability), ("held", "unknown"))
        self.assertFalse(d.pre_quote_recommendation_allowed)
        self.assertNotIn(engine.refs["1.offer_state_raw"], d.evidence_refs)

    def test_registration_map_dependency_and_held(self):
        row = snapshot("ssangyongtms", dict(registered_combinations="map", registered_code_1="A"))
        obj, code = row["evidence"][1:]
        obj.update(raw_type="object", raw_value={"적색": "A"})
        obj["locator"].update(path="/option_value_mapper", parent_ref="")
        code["locator"].update(path="/option_value_mapper/적색", parent_ref="/option_value_mapper")
        row["listing_items"] = [
            dict(
                listing_id="test:7",
                listing_item_id="item-A",
                source_item_key="A",
                registration_refs=["1.registered_code_1"],
            )
        ]
        e = Engine(row, "rev")
        (b,) = bind(e).bindings
        self.assertEqual(dict(b.context)["listing_item"].key, "item-A")
        self.assertIn("registered_combinations", dict(b.context))
        self.assertIsNone(b.sale.registered)
        self.assertEqual(e.run([b.sale]).decisions[0].reason_code, "existing_item_matched")
        hold(row, "1.registered_combinations", "listing")
        (d,) = evaluate(row)
        self.assertEqual((d.status, d.reason_code), ("held", "inherited_hold"))
        self.assertEqual(d.inherited_hold_refs[0].key, "h1")
        obj["raw_value"] = {"녹색": "A"}
        with self.assertRaisesRegex(ValueError, "map disagree"):
            bind(Engine(row, "rev"))

    def test_unsupported_diagnostics(self):
        for mall, reason in [
            ("daedanhae", "no_form_option_or_model"),
            ("devicemart", "no_option_row"),
            ("ssangyongtms", "no_variant_or_registration"),
        ]:
            self.assertEqual(bind(Engine(snapshot(mall), "rev")).unsupported_reason, reason)
        row = snapshot("ssangyongtms", dict(registered_combinations="map"))
        row["evidence"][1].update(raw_type="object", raw_value={"red": "A"})
        hold(row, "1.registered_combinations", "listing")
        result = bind(Engine(row, "rev"))
        self.assertFalse(result.bindings)
        self.assertEqual(result.unsupported_reason, "combination_map_without_code")
        self.assertEqual(result.holds[0].key, "h1")
        self.assertEqual(result.combination_maps[0].key, "1.registered_combinations")
