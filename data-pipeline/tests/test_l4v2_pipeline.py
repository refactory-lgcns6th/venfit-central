"""Expectations fixed before live evaluation. Mock verdicts test propagation only."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from l4 import v2 as v


def q(i, text, field=None):
    return dict(loc=i, verbatim_excerpt=text, **({"field": field} if field else {"use": "support"}))


def claim(i, kind, fs, role="product", parent="s"):
    return dict(
        id=i,
        kind=kind,
        parent=None if kind == "sale" else parent,
        role=role,
        configuration="base",
        facts=fs,
        evidence=[q(fs[0]["loc"], fs[0]["verbatim_excerpt"])],
        status="propose",
        reason="direct",
        uncertainties=[],
    )


def verify(claims):
    return [
        dict(
            id=x["id"], verdict="confirm", reason="direct", citations=[q(*x["refs"][0])], issues=[]
        )
        for x in claims
    ]


class V2(unittest.TestCase):
    def setUp(self):
        self.s = dict(
            block=None,
            protected_roles=[],
            sources={
                i: dict(text=t, kind="detail", locator={})
                for i, t in zip(
                    "1234567",
                    ["AX-1", "출력 100 W", "AX-2", "길이 1.5m", "회사A", "회사B", "W"],
                    strict=False,
                )
            },
        )
        self.sale = claim("s", "sale", [q("1", "AX-1", "model")])
        self.spec = claim(
            "p",
            "spec",
            [q("2", "출력", "spec_name"), q("2", "100 W", "raw_value"), q("7", "W", "raw_unit")],
        )
        self.rows = [self.sale, self.spec]
        self.ids = list(self.s["sources"])

    def judge(self, review=verify):
        return v.resolve(v.assess(self.s, self.ids, self.rows, review))

    def test_entities(self):
        self.assertEqual(v.clean(" A&amp;B\n  5-Hz ±㎜ "), " A&B 5-Hz ±㎜ ")

    def test_detail_html_with_multiple_bodies(self):
        markup = (
            "<!DOCTYPE html><html><head><title>metadata</title></head>"
            "<body><table><tr><td>5 mm</td></tr></table></body>"
            "<body><table><tr><td>8 mm</td></tr></table></body></html>"
        )
        evidence = dict(
            rule_id="detail_frame_html",
            raw_value=markup,
            document_id="detail-frame-test",
            locator={"path": "/html"},
        )
        case = SimpleNamespace(
            engine=SimpleNamespace(ev={"e0": evidence}, commercial=set()),
            links=[],
            packet={"source": {"path": "test.html"}, "observations": []},
        )
        sources, _ = v.sources(case, "<html></html>", [])
        self.assertEqual(
            [(s["kind"], s["text"]) for s in sources.values()], [("td", "5 mm"), ("td", "8 mm")]
        )

    def test_multi_and_roles(self):
        self.rows.extend(
            [
                claim("b", "sale", [q("3", "AX-2", "model")]),
                claim(
                    "n",
                    "spec",
                    [q("4", "길이", "spec_name"), q("4", "1.5m", "raw_value")],
                    parent="b",
                ),
                claim("a", "vendor", [q("5", "회사A", "vendor_name")], "manufacturer"),
                claim("z", "vendor", [q("6", "회사B", "vendor_name")], "seller"),
            ]
        )
        self.assertTrue(v.Draft202012Validator(v.EXTRACT).is_valid(dict(candidates=self.rows)))
        ds = self.judge()
        self.assertEqual([d["status"] for d in ds], ["confirmed"] * 6)
        self.assertEqual(ds[3]["normalization"]["spec_data"], dict(value=1500, unit="mm"))

    def test_name_only(self):
        self.sale["facts"][0]["field"] = "product_name"
        self.assertEqual(self.judge()[0]["status"], "confirmed")

    def test_mock_semantics(self):
        for case in (
            "타사 제품 사양",
            "출력 미지원 100W",
            "옵션",
            "타 모델",
            "호환품",
            "구성품",
            "조건 생략",
            "브랜드 제조사 오인",
            "판매사 제조사 오인",
        ):
            with self.subTest(case=case):

                def review(claims, *, case=case):
                    rows = verify(claims)
                    rows[1].update(verdict="reject", reason=case)
                    return rows

                self.assertEqual([d["status"] for d in self.judge(review)], ["confirmed", "held"])

    def test_missing_duplicate_foreign(self):
        for fn in (lambda a: a[:1], lambda a: a + a, lambda a: [a[0], dict(a[1], id="other")]):
            self.assertTrue(
                all(d["status"] == "held" for d in self.judge(lambda x, fn=fn: fn(verify(x))))
            )

    def test_parent(self):
        def review(c):
            a = verify(c)
            a[0]["verdict"] = "hold"
            return a

        self.assertEqual(self.judge(review)[1]["reason"], "parent_unconfirmed")

    def test_changed_source(self):
        for i, t in (
            ("1", "AX1"),
            ("2", "100W"),
            ("2", "100 w"),
            ("2", "101 W"),
            ("5", "회사C"),
            ("x", "100 W"),
            ("4", "100 W"),
        ):
            with self.assertRaises(ValueError):
                v.locate(self.s, self.ids, [q(i, t)])
        self.s["sources"]["2"]["text"] += " 100 W"
        with self.assertRaises(ValueError):
            v.locate(self.s, self.ids, [q("2", "100 W")])

    def test_second_quote(self):
        def review(c):
            a = verify(c)
            a[1]["citations"] = [q("2", "200 W")]
            return a

        self.assertEqual(self.judge(review)[1]["reason"], "absent_quote")

    def test_cells(self):
        self.s["sources"]["7"]["cell"] = ["t", 1, 2, 1, 1]
        self.s["sources"]["2"]["cell"] = ["t", 2, 2, 1, 1]
        self.assertEqual(self.judge()[1]["status"], "confirmed")
        self.s["sources"]["7"]["cell"][2] = 3
        self.assertEqual(self.judge()[1]["reason"], "wrong_cell")

    def test_normalization(self):
        for u in ("MPa", "ms", "kg", "HZ", "mA", "g"):
            self.assertEqual(
                v.normalized(dict(spec_name="x", raw_value="10 " + u, raw_unit=u))["reason"],
                "unsupported_unit",
            )
        for val in ("2-3", "10~50°C", "123abc", "10 V"):
            self.assertIsNone(v.normalized(dict(spec_name="전력", raw_value=val))["product_spec"])
        self.assertEqual(
            v.normalized(dict(spec_name="소재", raw_value="스틸"))["spec_type"], "text"
        )

    def test_conflicts(self):
        self.s["sources"]["2"]["text"] += " 200 W"
        self.rows.append(
            dict(self.spec, id="x", facts=[self.spec["facts"][0], q("2", "200 W", "raw_value")])
        )
        self.assertEqual([d["reason"] for d in self.judge()], ["confirmed", "conflict", "conflict"])

    def test_block(self):
        for reason in ("deleted", "frozen", "l1_held", "hash_mismatch"):
            self.s["block"] = reason
            with self.assertRaises(ValueError):
                self.judge()

    def test_budget(self):
        for calls in ([dict(usd=0)] * 110, [dict(usd=0.34601)]):
            with self.assertRaisesRegex(ValueError, "budget_limit"):
                v.budget(calls, 20000, 4000)
        self.assertEqual(v.budget([dict(usd=0.346)], 20000, 4000), 0.004)

    def test_invalid_output(self):
        for status, t in (("incomplete", "{}"), ("completed", "{"), ("completed", "{}")):
            with self.assertRaises(ValueError):
                v.checked_response(
                    dict(
                        status=status,
                        model=v.llm.MODEL,
                        output=[dict(content=[dict(type="output_text", text=t)])],
                    ),
                    None,
                )

    @patch.object(v.llm, "send", side_effect=AssertionError)
    @patch.object(v.llm, "credentials", side_effect=AssertionError)
    def test_resume_no_transmission(self, *_):
        s = dict(
            self.s,
            source=dict(listing="k", url="https://example.org"),
            groups=[self.ids],
            omitted=[],
            restored=True,
        )
        h = v.sha256(v.body(s, self.ids)).hexdigest()
        for status in ("started", "TimeoutError", "completed"):
            d = dict(samples={"k": s}, calls=[dict(sha256=h, status=status)])
            self.assertEqual(v.call(d, "k", self.ids, None, False)["status"], status)
            self.assertEqual(v.call(d, "k", self.ids, None, True)["status"], status)

    def test_split_lossless(self):
        self.s["sources"]["2"]["text"] = "텍스트  A-B! 100 W " * 50
        part = v.subdivide(dict(self.s, groups=[self.ids]))
        self.assertEqual(
            "".join(x["text"] for x in part["sources"].values() if "base" in x["locator"]),
            self.s["sources"]["2"]["text"],
        )

    def test_protected_state(self):
        row = dict(holds=[], relations=[], evidence=[])
        state = dict(unsupported_reason=None, decisions=[])
        self.assertFalse(v.protection(row, state, []))
        self.assertEqual(v.protection(row, dict(state, unsupported_reason="frozen"), []), "frozen")
        self.assertEqual(v.protection(dict(row, holds=[1]), state, []), "l1_held")
        self.assertEqual(
            v.protection(
                row, dict(state, decisions=[dict(inherited_hold_refs=[], conflict_refs=["x"])]), []
            ),
            "protected_dependency",
        )
        self.assertEqual(
            v.protection(
                dict(row, evidence=[dict(rule_id="title_raw", raw_value="삭제된 제품입니다.")]),
                state,
                [],
            ),
            "deleted",
        )

    def test_media_risk(self):
        self.s["sources"]["2"].update(kind="media", locator=dict(risks=["uncertain"]))
        self.assertEqual(self.judge()[1]["reason"], "media_uncertain")

    def test_broken_approval_chain(self):
        self.rows[0]["status"] = "hold"
        self.assertEqual(self.judge()[1]["reason"], "unverified_parent")
        self.rows[0]["status"] = "propose"
        self.spec["facts"][1]["verbatim_excerpt"] = "101 W"
        self.assertEqual([d["reason"] for d in self.judge()], ["confirmed", "absent_quote"])

    def test_option_identity(self):
        self.sale["configuration"] = "option"
        self.rows.append(dict(self.sale, id="z"))
        self.assertFalse(any(x["status"] == "confirmed" for x in self.judge()))

    @patch.object(v, "save")
    @patch.object(v.llm, "send", return_value=("TimeoutError", {}))
    @patch.object(v.llm, "credentials", return_value="mock")
    def test_timeout(self, credentials, send, save):
        s = dict(
            self.s,
            source=dict(listing="k", url="https://example.org"),
            groups=[self.ids],
            omitted=[],
            restored=True,
        )
        d = dict(samples={"k": s}, selection=["k"], calls=[])
        entry = v.call(d, "k", self.ids, None, True)
        self.assertEqual(entry["usd"], entry["reserved"])
        self.assertEqual(entry["status"], "TimeoutError")
        self.assertEqual(v.call(d, "k", self.ids, None, True), entry)
        self.assertEqual([send.call_count, save.call_count, credentials.call_count], [1, 2, 1])
