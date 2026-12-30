"""Sales contract v0.1.1: scoped source extracts, not generated sale flags."""

import json
import unittest
from dataclasses import replace

from l2.dry_run import bind
from l2.engine import Engine, Spec
from l2.records import REASONS
from test_l2_dry_run import snapshot
from test_l2_engine import hold, sample


def mapped(source, listing, fields):
    row = snapshot(source, {role: value for role, path, value in fields})
    row["listing"].update(listing_id=f"{source}:{listing}", source_listing_key=listing)
    row["evidence"][0].update(
        raw_value=listing, raw_type="number" if type(listing) is int else "string"
    )
    owner = "/props/pageProps/product/id" if source == "komachine" else "/data/gdsCd"
    row["evidence"][0]["locator"].update(path=owner, parent_ref=owner.rpartition("/")[0])
    for ev, (_, path, _) in zip(row["evidence"][1:], fields, strict=False):
        ev["locator"].update(path=path, parent_ref=path.rpartition("/")[0])
    return row


def pump(code="TP-34A", model="TP-34A"):
    title = "DC Servo Motor Pump for Constant Dispenses"
    root = "/props/pageProps/product/"
    desc = (
        f"<p>{title}<br/>Model&nbsp;<strong>{model}</strong></p>"
        "<p>Controller is integrated in pump assembly</p>"
        "<p>Specifications</p><table><tr><td>Weight</td><td>Pump 2.84kg</td></tr></table>"
    )
    return mapped(
        "komachine",
        101884 if code == "TP-34A" else 101883,
        [
            ("query_id", "/query/id", "101884" if code == "TP-34A" else "101883"),
            ("stock_array", root + "stockNo", [code]),
            ("stock_entry", root + "stockNo/0", code),
            ("localized_name", root + "i18n/0/name", title),
            ("description_html", root + "i18n/0/description", desc),
        ],
    )


def cable():
    title = "Haribo 60W USB to Type-C Fast Charging Cable"
    desc = (
        f"<p>{title} – Premium Performance with a Unique Touch</p>"
        f"<p>The {title} combines high-speed charging, exceptional durability, and a distinctive design.</p>"
        "<p>1.5m Convenient Length</p><p>Compatible with Samsung Galaxy</p>"
        "<p>We offer competitive wholesale pricing and customizable branding options</p>"
        "<p>Contact us today for wholesale inquiries and partnership opportunities!</p>"
    )
    return mapped(
        "gobizkorea",
        "GS2025022045953",
        [
            ("goods_id", "/data/gdsId", "GDS_GS2025022045953"),
            ("model_name", "/data/mdlNm", "HPC-02"),
            ("goods_name", "/data/gdsNm", title + " Turbo Charge High Speed Data Transfer 1.5m"),
            ("description_html", "/data/dtlExpln", desc),
        ],
    )


def batch(row):
    e = Engine(row, "sample")
    sales = [b.sale for b in bind(e).bindings]
    return e, sales


def single(row):
    engine, sales = batch(row)
    (decision,) = engine.run(sales).decisions
    return decision


class SalesContext(unittest.TestCase):
    def check(self, d, reason, status="held"):
        self.assertEqual((d.status, d.reason_code), (status, reason))
        self.assertIn(reason, REASONS[status])
        self.assertFalse(d.pre_quote_recommendation_allowed)

    def test_S01_conflict(self):
        d = single(pump("TP-34R", "TR-34R"))
        self.check(d, "conflicting_evidence")
        self.assertTrue({"1.stock_entry", "1.description_html"} <= {r.key for r in d.conflict_refs})

    def test_S02_multiple_models_are_not_an_inventory(self):
        e, sales = batch(
            snapshot("komachine", *(dict(stock_entry=f"UDS-{n}") for n in (50, 100, 200, 300, 400)))
        )
        out = e.run(sales)
        self.assertFalse(out.new_items)
        self.check(e.cardinality(out), "item_count_uncertain")

    def test_S03_two_series(self):
        self.check(
            single(
                snapshot(
                    "gobizkorea",
                    dict(model_name="JSW & JSSV", description_html="JSW Series and JSSV Series"),
                )
            ),
            "ambiguous_model",
        )

    def test_S04_configuration(self):
        row = snapshot("daara", dict(model_row="DFCA-4050", configuration="선택사양 구매문의"))
        row["evidence"][1]["locator"]["path"] = "/1/td"
        self.check(single(row), "ambiguous_scope")

    def test_S05_model_spelling(self):
        row = snapshot("daara", dict(model_row="TV500", title_raw="LITZ TV-500", number_row="7"))
        row["evidence"][1]["locator"]["path"] = "/1/td"
        row["listing"]["evidence_refs"].append("1.number_row")
        self.check(single(row), "item_identity_uncertain")

    def test_S06_no_sale_evidence(self):
        row = pump()
        row["evidence"][-1]["raw_value"] = ""
        self.check(single(row), "missing_evidence")

    def test_S07_generic_inquiry(self):
        row = cable()
        row["evidence"][-1]["raw_value"] = "<p>Contact us today for wholesale inquiries!</p>"
        self.check(single(row), "missing_evidence")

    def exclusion(self, role, expected):
        row = snapshot("gobizkorea", dict(model_name="M", **{role: "M"}))
        self.check(single(row), expected, "excluded")

    def test_S08_comparison(self):
        self.exclusion("comparison", "comparison_model")

    def test_S09_compatibility(self):
        self.exclusion("compatibility", "compatibility_target")

    def test_S10_component(self):
        self.exclusion("component", "component_only")

    def test_S11_no_registration(self):
        self.check(
            single(snapshot("ssangyongtms", dict(registered_code_1="A"))),
            "registration_unconfirmed",
        )

    def test_S12_seller_and_state_only(self):
        row = cable()
        row["evidence"][-1]["raw_value"] = ""
        state = sample(dict(offer_state_raw="InStock", offer_seller_ref="vendor"))["evidence"][1:]
        row["evidence"].extend(state)
        row["commercial_context"].append(
            dict(evidence_refs=["1.offer_state_raw"], pre_quote_recommendation_allowed=False)
        )
        d = single(row)
        self.check(d, "missing_evidence")
        self.assertNotIn("1.offer_state_raw", [r.key for r in d.evidence_refs])

    def test_S13_owner(self):
        self.check(
            single(snapshot("devicemart", dict(option_row="3", option_goods_ref="8"))),
            "listing_mismatch",
        )

    def test_S14_wrong_row(self):
        row = pump()
        row["evidence"].extend(
            sample(dict(value=10, applies="TP-34A"), dict(value=10, applies="other"))["evidence"][
                1:
            ]
        )
        e, sales = batch(row)
        d = e.run(sales, [Spec(sales[0], e.refs["2.value"], e.refs["1.applies"])]).decisions[-1]
        self.check(d, "row_assignment_uncertain")

    def test_S15_held_description(self):
        row = pump()
        hold(row, "1.description_html", "1.localized_name")
        d = single(row)
        self.check(d, "inherited_hold")
        self.assertEqual(d.inherited_hold_refs[0].key, "h1")

    def test_S16_dependency(self):
        row = pump("TP-34R", "TR-34R")
        hold(row, "1.description_html", "1.localized_name")
        e, sales = batch(row)
        parent, child = e.run(sales, [Spec(sales[0], e.refs["1.localized_name"])]).decisions
        self.check(parent, "inherited_hold")
        self.assertIn("conflicting_evidence", parent.reason_codes)
        self.check(child, "inherited_hold")
        self.assertIn("dependency_unconfirmed", child.reason_codes)

    def test_S17_repeated_unknown(self):
        row = snapshot("komachine", dict(stock_entry="X"), dict(stock_entry="X"))
        row["documents"].append(dict(document_id="second"))
        row["evidence"][-1]["document_id"] = "second"
        e, sales = batch(row)
        out = e.run(sales)
        self.assertFalse(out.new_items)
        self.assertEqual(len({d.candidate_ref for d in out.decisions}), 2)
        for d in out.decisions:
            self.check(d, "item_identity_uncertain")

    def test_S18_conflicting_locales(self):
        row = pump()
        for ev in pump("TP-34R", "TR-34R")["evidence"][-2:]:
            ev["evidence_id"] += "-other"
            for name in ("path", "parent_ref"):
                ev["locator"][name] = ev["locator"][name].replace("i18n/0", "i18n/1")
            row["evidence"].append(ev)
        self.check(single(row), "conflicting_evidence")

    def test_S19_foreign_listing(self):
        e, sales = batch(pump())
        other = pump()
        other["listing"]["listing_id"] = "other"
        with self.assertRaises(ValueError):
            Engine(other, "sample").run(sales)

    def test_S20_a_revision(self):
        e, sales = batch(pump())
        ref = Engine(pump(), "other").refs["1.description_html"]
        with self.assertRaises(ValueError):
            e.run([replace(sales[0], context=(ref,))])

    def test_S20_b_altered_location(self):
        e, sales = batch(pump())
        ref = replace(e.refs["1.description_html"], location=e.refs["1.stock_entry"].location)
        with self.assertRaises(ValueError):
            e.run([replace(sales[0], context=(ref,))])

    def spec(self, mixed):
        row = pump()
        extra = sample(dict(applies="TP-34A"), dict(value=10, applies="other"))
        row["evidence"].extend(extra["evidence"][1:])
        e, sales = batch(row)
        applies = e.refs["1.applies" if mixed else "2.applies"]
        return e.run(sales, [Spec(sales[0], e.refs["2.value"], applies)]).decisions[-1]

    def test_S20_c_mixed(self):
        self.check(self.spec(True), "row_assignment_uncertain")

    def test_S20_d_not_applicable(self):
        self.check(self.spec(False), "not_applicable_to_item", "excluded")

    def verify(self, row):
        e, sales = batch(row)
        self.assertIsNone(sales[0].offer)
        self.assertIsNone(sales[0].registered)
        out = e.run(sales)
        (d,) = out.decisions
        self.check(d, "sales_model_confirmed", "confirmed")
        self.assertEqual(len(out.new_items), 1)
        for citation in json.loads(d.decision_result)["description_evidence"]:
            ref = e.refs[citation["evidence_id"]]
            self.assertIn(ref, d.evidence_refs)
            self.assertTrue(citation["xpath"] and citation["excerpt"])
        self.assertEqual(out, e.run(sales))

    def test_komachine_101884_extract(self):
        self.verify(pump())

    def test_gobiz_GS2025022045953_extract(self):
        self.verify(cable())

    def test_page_footer_is_not_an_item_offer(self):
        row = cable()
        field = row["evidence"][-1]
        field["raw_value"] = (
            field["raw_value"].replace("<p>We offer", "<footer><p>We offer") + "</footer>"
        )
        self.check(single(row), "missing_evidence")

    def test_omitted_second_locale_cannot_bypass_hold_or_conflict(self):
        row = pump()
        other = pump("TP-34R", "TR-34R")["evidence"][-1]
        other["evidence_id"] = "different-locale"
        other["locator"].update(
            path="/props/pageProps/product/i18n/1/description",
            parent_ref="/props/pageProps/product/i18n/1",
        )
        row["evidence"].append(other)
        hold(row, "different-locale", "1.description_html")
        e, sales = batch(row)
        obs = replace(
            sales[0], context=tuple(r for r in sales[0].context if r.key != "different-locale")
        )
        (d,) = e.run([obs]).decisions
        self.check(d, "inherited_hold")
        self.assertIn("conflicting_evidence", d.reason_codes)
        self.assertIn(e.refs["different-locale"], d.evidence_refs)

    def test_individual_evidence_does_not_prove_total(self):
        e, sales = batch(cable())
        result = e.run(sales)
        self.check(result.decisions[0], "sales_model_confirmed", "confirmed")
        self.check(e.cardinality(result), "item_count_uncertain")

    def test_second_product_subject_or_different_power_blocks_confirmation(self):
        row = cable()
        field = row["evidence"][-1]
        field["raw_value"] += "<p>Also available in 100W</p>"
        self.check(single(row), "ambiguous_scope")

    def test_input_count_is_disjoint(self):
        from collections import Counter

        counts = Counter()
        row = snapshot("ssangyongtms", dict(registered_combinations="map"))
        row["evidence"][1].update(raw_type="object", raw_value={"A": "C"})
        hold(row, "1.registered_combinations", "listing")
        bind(Engine(row, "v")).count_input(counts)
        self.assertEqual(
            (counts["unsupported"], counts["unsupported_with_holds"], counts["run"]), (1, 1, 0)
        )
