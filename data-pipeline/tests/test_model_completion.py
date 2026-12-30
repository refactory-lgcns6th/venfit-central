import json
import unittest
from copy import deepcopy

from l4.model_completion import complete_models


def sample():
    source = dict(
        mall="komachine", listing_id="1", url="https://example.org/1", revision="r", sha256="h"
    )
    packet = dict(source=source, items=[])
    sources = dict(title=dict(kind="localized_name", text="Coupling", locator=dict(path="/name")))
    for i, model in enumerate(("AX-1", "AX-2", "AX-3")):
        loc = dict(path=f"/props/pageProps/product/stockNo/{i}", document="doc")
        sources[model] = dict(kind="stock_entry", text=model, locator=loc)
        if i < 2:
            evidence = dict(ref=model, excerpt=model, locator=json.dumps(dict(location=loc)))
            packet["items"].append(
                dict(
                    raw_model_name=model,
                    raw_item_name="Coupling",
                    raw_configuration=None,
                    decision="confirmed",
                    evidence_ref=model,
                    evidence=[evidence],
                    specs=[],
                )
            )
    return packet, dict(
        source=dict(source, listing="komachine:1"),
        capture={"h": "time"},
        restored=True,
        block=None,
        sources=sources,
    )


def table(s, name):
    for i, row in enumerate(
        (
            ("Size", "Dimensions (mm)", None, "HP Per100rpm", "Price"),
            (None, "A", "B", None, None),
            ("AX-3", "20", "12", "1,200", "99"),
            ("AX-1", "20", "14", "15", "99"),
            ("AX-2", "22", "15", "17", "99"),
        ),
        1,
    ):
        for j, text in enumerate(row, 1):
            if text is None:
                continue
            loc = f"{name}.{i}.{j}"
            span = [1, 2] if i == 1 and j == 2 else [2, 1] if i == 1 else [1, 1]
            s["sources"][loc] = dict(
                kind="td", text=text, locator=dict(xpath=loc), cell=[name, i, j, *span]
            )


class ModelCompletion(unittest.TestCase):
    def test_copies_keep_exact_row_and_headers_even_for_equal_values(self):
        p, s = sample()
        table(s, "T1")
        table(s, "T2")
        result = complete_models(p, s)
        self.assertEqual(
            (result["added_items"], result["added_specs"], result["duplicate"]), (1, 9, 9)
        )
        a, b, c = p["items"]
        self.assertEqual([x["raw_model_name"] for x in (a, b, c)], ["AX-1", "AX-2", "AX-3"])
        self.assertEqual(
            json.loads(c["evidence"][0]["locator"])["location"], s["sources"]["AX-3"]["locator"]
        )
        for item, row in ((a, 4), (c, 3)):
            locator = json.loads(item["evidence"][1]["locator"])
            self.assertEqual(locator["model_loc"], f"T1.{row}.1")
            self.assertEqual(locator["evidence_loc"], f"T1.{row}.2")
            self.assertEqual(locator["header_locs"], ["T1.1.2", "T1.2.2"])
        self.assertEqual(c["specs"][1]["product_spec"]["spec_data"], dict(value=12, unit="mm"))
        self.assertEqual(c["specs"][2]["product_spec"]["spec_data"], dict(value=1200))
        before = deepcopy(p)
        self.assertEqual(complete_models(p, s)["added_specs"], 0)
        self.assertEqual(before, p)

    def test_conflict_held_spec_and_excluded_sale(self):
        p, s = sample()
        table(s, "T1")
        table(s, "T2")
        s["sources"]["T2.4.3"]["text"] = "13"
        result = complete_models(
            p, s, blocked=[[0, "Dimensions (mm) / A"]], excluded_models=["ax-3"]
        )
        self.assertEqual((result["conflict"], result["missing_models"], len(p["items"])), (2, 1, 2))
        self.assertEqual(
            [x["product_spec"]["spec_name"] for x in p["items"][0]["specs"]], ["HP Per100rpm"]
        )

    def test_duplicate_axis_cannot_assign_values(self):
        p, s = sample()
        table(s, "T1")
        s["sources"]["T1.3.1"]["text"] = "AX-1"
        self.assertEqual(complete_models(p, s)["added_specs"], 0)
        self.assertFalse(any(x["specs"] for x in p["items"]))

    def test_duplicate_headers_do_not_discard_other_columns(self):
        p, s = sample()
        table(s, "T1")
        s["sources"]["T1.2.3"]["text"] = "A"
        result = complete_models(p, s)
        self.assertEqual((result["ambiguous_headers"], result["added_specs"]), (2, 3))
        self.assertEqual(
            [x["specs"][0]["product_spec"]["spec_name"] for x in p["items"]], ["HP Per100rpm"] * 3
        )

    def test_stock_prefix_only(self):
        p, s = sample()
        self.assertEqual(complete_models(None, s)["missing_models"], 3)
        self.assertEqual(complete_models(p, s, excluded_models=["AX-3"])["missing_models"], 1)
        self.assertEqual(complete_models(p, s)["prefix_items"], 1)
        item = p["items"][-1]
        self.assertEqual(item["specs"], [])
        self.assertEqual(json.loads(item["evidence"][0]["locator"])["confirmed_prefix"], 2)
        self.assertEqual(complete_models(p, s)["added_items"], 0)

    def test_broken_prefix_or_different_family(self):
        for value in ("AX-2", "AX-3 SERIES", "BX-3", "AX-3 OPTION", "AX-3/4"):
            p, s = sample()
            s["sources"]["AX-3"]["text"] = value
            self.assertEqual(complete_models(p, s)["added_items"], 0, value)
        p, s = sample()
        p["items"].reverse()
        self.assertEqual(complete_models(p, s)["added_items"], 0)
        p["items"].reverse()
        s["sources"]["AX-3"]["locator"]["path"] = "/props/pageProps/product/stockNo/4"
        self.assertEqual(complete_models(p, s)["added_items"], 0)

    def test_prefix_several_confirmed_families(self):
        p, s = sample()
        s["sources"]["AX-2"]["text"] = "BX-2"
        p["items"][1]["raw_model_name"] = p["items"][1]["evidence"][0]["excerpt"] = "BX-2"
        self.assertEqual(complete_models(p, s)["added_items"], 1)

    def test_slash_only_accepted_when_present_in_confirmed_family(self):
        p, s = sample()
        for i in range(3):
            value = f"AX-{i + 1}/10"
            s["sources"][f"AX-{i + 1}"]["text"] = value
            if i < 2:
                p["items"][i]["raw_model_name"] = p["items"][i]["evidence"][0]["excerpt"] = value
        self.assertEqual(complete_models(p, s)["added_items"], 1)

    def test_disjoint_tables_keep_their_own_headers(self):
        p, s = sample()
        s["sources"]["AX-4"] = dict(kind="stock_entry", text="AX-4", locator=dict(path="/four"))
        for t, models, name in (
            ("A", ["AX-1", "AX-2"], "Length (mm)"),
            ("B", ["AX-3", "AX-4"], "Width (mm)"),
        ):
            for i, pair in enumerate([["Model", name], [models[0], "12"], [models[1], "14"]], 1):
                for j, value in enumerate(pair, 1):
                    loc = f"{t}.{i}.{j}"
                    s["sources"][loc] = dict(
                        kind="td", text=value, cell=[t, i, j, 1, 1], locator=dict(path=loc)
                    )
        self.assertEqual(complete_models(p, s)["added_specs"], 4)
        self.assertEqual(
            [i["specs"][0]["product_spec"]["spec_name"] for i in p["items"]],
            ["Length (mm)"] * 2 + ["Width (mm)"] * 2,
        )

    def test_enumerated_models_do_not_inherit_unscoped_values(self):
        p, s = sample()
        for j, value in enumerate(["Model No", "AX-1 AX-2 AX-3"], 1):
            s["sources"][str(j)] = dict(
                kind="td", text=value, cell=["t", 1, j, 1, 1], locator=dict(path=str(j))
            )
        p["items"].reverse()
        self.assertEqual(complete_models(p, s)["added_items"], 1)
        self.assertFalse(p["items"][-1]["specs"])

    def test_source_mismatch_no_mutation(self):
        p, s = sample()
        s["source"]["revision"] = "foreign"
        with self.assertRaisesRegex(ValueError, "source mismatch"):
            complete_models(p, s)
        self.assertEqual(len(p["items"]), 2)
