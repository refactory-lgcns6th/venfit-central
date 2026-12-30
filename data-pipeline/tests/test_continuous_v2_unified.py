"""No live credentials, transport, raw corpus or writable production database."""

import json
import sqlite3
import unittest
from collections import Counter
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from l4 import table_extractor as te
from pipeline import run_continuous as p
from pipeline.archive_profile import archive_only


def claim(ident, kind, loc, **values):
    facts = [dict(field=k, loc=loc, verbatim_excerpt=v) for k, v in values.items()]
    support = [dict(loc=loc, verbatim_excerpt=list(values.values())[-1], use="support")]
    return dict(
        id=ident,
        kind=kind,
        facts=facts,
        evidence=support,
        status="propose",
        role="supplier" if kind == "vendor" else "product",
        configuration="base",
        parent=None if kind == "sale" else "s",
        reason="explicit",
        uncertainties=[],
        unit=None,
    )


class Unified(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.path = self.root / "in.jsonl"
        stack.enter_context(patch.object(p.unified.recall, "RAW", self.root))
        stack.enter_context(patch.object(p, "protected", return_value={}))
        stack.enter_context(patch.object(p, "references", return_value={}))
        stack.enter_context(patch.object(p.m.bridge, "media_db", return_value=ExitStack()))
        self.media = stack.enter_context(patch.object(p.m.bridge, "load_media", return_value=[]))
        stack.enter_context(patch.object(p.v.llm, "credentials", return_value="mock"))
        stack.enter_context(patch.object(p.v.llm, "send", self.send))
        self.trace, self.extra, self.cells, self.issues = [], [], [], {}
        self.verified = {}
        self.excluded_pairs = set()
        self.claims = [claim("s", "sale", "1", model="AX-1")]
        self.sources = {"1": "AX-1"}
        self.db = sqlite3.connect(self.root / "work.sqlite")
        stack.callback(self.db.close)
        with patch(
            "sys.argv",
            [
                "pipeline",
                "--input",
                str(self.path),
                "--cross-check",
                "--escalation-model",
                "gpt-6.1-terra",
                "--max-usd",
                "50",
            ],
        ):
            self.args = p.options()

    def source(self, markup, listing="1"):
        data = markup.encode()
        h = sha256(data).hexdigest()
        path = self.root / (h + ".html")
        path.write_bytes(data)
        src = dict(
            mall="test",
            listing_id=listing,
            listing="test:" + listing,
            path=path.name,
            revision=h,
            sha256=h,
            url="https://example.test/" + listing,
        )
        return dict(
            source=src,
            block=False,
            restored=True,
            protected_roles=[],
            capture={h: p.v.now()},
            sources={
                i: dict(kind="title" if i == "1" else "detail", text=t, locator=dict(path=i))
                for i, t in self.sources.items()
            },
        )

    def send(self, wire, key):
        req = json.loads(wire)
        name = req["text"]["format"]["name"]
        data = req["input"]
        if name == "vision":
            data = data[0]["content"][0]["text"]
        payload = json.loads(data)
        self.trace.append((name, req["model"], payload))
        if name == "venfit_extract":
            result = dict(candidates=self.claims)
        elif name == "venfit_review":
            reviews = []
            for c in self.claims:
                unit = None
                if c["unit"]:
                    unit = dict(
                        unit_status="raw_only",
                        spec_kind=c["unit"]["spec_kind"],
                        verified_unit=None,
                        verified_quantity=None,
                        expression_preserved=True,
                    )
                    if c["id"] in self.verified:
                        unit.update(
                            unit_status="verified",
                            verified_unit=c["unit"]["canonical_unit"],
                            verified_quantity=self.verified[c["id"]],
                        )
                reviews.append(
                    dict(
                        id=c["id"],
                        verdict="confirm",
                        reason="literal",
                        citations=c["evidence"],
                        issues=self.issues.get(c["id"], []),
                        unit=unit,
                    )
                )
            result = dict(reviews=reviews)
        elif name == "table_decisions":
            result = dict(
                reviews=[
                    dict(id=str(x[0]), keep=x[3] not in self.excluded_pairs, reason="검토 " + x[3])
                    for x in reversed(payload["pairs"])
                ]
            )
        elif "pairs" in payload:
            result = dict(keep=[x[0] for x in payload["pairs"] if x[3] not in self.excluded_pairs])
        elif name == "review":
            result = dict(specs=self.extra)
        else:
            self.assertEqual(name, "vision")
            rows = self.cells
            if "locations" in payload:
                rows = [
                    dict(
                        {k: self.cells[int(x["id"])][k] for k in ("id", *p.vision.KEYS)},
                        verdict="confirm",
                        scope="product",
                        reason="match",
                    )
                    for x in payload["locations"]
                ]
            result = dict(rows=rows)
        return "received", dict(
            model=req["model"],
            status="completed",
            usage=dict(input_tokens=20, output_tokens=10),
            output=[dict(content=[dict(type="output_text", text=p.pack(result))])],
        )

    def extract(self, *samples):
        self.path.write_text("".join(p.pack(s) + "\n" for s in samples), encoding="utf8")
        self.ledger = p.Ledger(self.db, self.args)
        self.ledger.finished = self.ledger.config["started"]
        return p.packets(p.continuous(self.ledger, self.path), self.ledger, "continuous")

    @archive_only
    def test_models_resume_and_real_load(self):
        self.sources.update({"1": "AX-1 AX-2", "2": "재질은 강철입니다. 제어 방식은 자동입니다."})
        self.claims.append(claim("t", "sale", "1", model="AX-2"))
        s = self.source("""<table><tr><th>Model<th>온도 (℃)<th>압력 (bar)<th>크기 (cm)<th>공차 (mm)<th>밸브 호칭</tr>
          <tr><td>AX-1<td>-40~85<td>≤2<td>2×3×4<td>5±0.1<td>25A</tr>
          <tr><td>AX-2<td>10~30<td>3 이상<td>2x5<td>10±0.2<td>125A</tr></table>""")
        rows = self.extract(s)
        a, b = rows[0]["items"]
        specs = [x["product_spec"] for x in a["specs"]]
        self.assertEqual(
            [x["spec_type"] for x in specs], ["range", "bound", "dimension", "tolerance", "text"]
        )
        self.assertEqual(
            specs[0]["spec_data"], dict(min=-40, max=85, inclusive=[None, None], unit="°C")
        )
        self.assertEqual(specs[1]["spec_data"], dict(op="<=", value=200000, unit="Pa"))
        self.assertEqual(specs[2]["spec_data"]["dims"], [20, 30, 40])
        self.assertEqual(specs[3]["spec_data"]["tol_value"], 0.1)
        self.assertEqual(specs[4]["spec_data"], dict(value="25A"))
        self.assertEqual(b["specs"][-1]["product_spec"]["spec_data"], dict(value="125A"))
        self.assertEqual(len(self.trace), 3)
        self.assertIn("pairs", self.trace[-1][2])
        with (
            patch.object(p, "body", side_effect=AssertionError),
            patch.object(p, "frames", side_effect=AssertionError),
            patch.object(p.unified, "tables", side_effect=AssertionError),
            patch.object(p, "references", side_effect=AssertionError),
        ):
            self.assertEqual(self.extract(s), rows)
        self.assertEqual(self.ledger.new, 0)
        self.assertEqual(len(self.trace), 3)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM work WHERE status='done'").fetchone()[0], 3
        )
        result = p.database(rows, self.root / "seed.sql", self.ledger)
        self.assertEqual(result["primary"]["counts"]["product_spec"], 10)
        for run in result["primary"]["runs"][1:]:
            self.assertEqual(sum(c["inserted"] for c in run["counts"].values()), 0)
        self.args.offline_verify = True
        self.assertEqual(self.extract(s), rows)
        self.assertEqual(len(self.trace), 3)

    def test_kv_residual_and_trade(self):
        self.sources.update(
            {
                "2": "냉각방식은 수냉식이며 정격전압은 220 V입니다.",
                "3": "포장 30개",
                "4": "할인 홍보 100원",
                "5": "배송 15일",
                "6": "거래조건은 선불입니다.",
            }
        )
        self.extra = [
            dict(loc=i, item_id=0, name=n, quote=q)
            for i, n, q in [
                ("2", "냉각방식", "수냉식"),
                ("2", "정격전압", "220 V"),
                ("2", "출력", "123 kW"),
                ("3", "MOQ", "30개"),
                ("4", "FOB Price", "100원"),
                ("5", "납기", "15일"),
                ("6", "Payment Terms", "선불"),
                ("2", "소재", "수냉식"),
            ]
        ]
        s = self.source("""<div class="goods_spec_table"><dl><dt>재질</dt><dd>SUS304</dd></dl></div>
                           <table><tr><th>무게 (kg)<td>5</tr></table>""")
        (item,) = self.extract(s)[0]["items"]
        self.assertEqual(
            [x["product_spec"]["raw_value"] for x in item["specs"]],
            ["SUS304", "5", "수냉식", "220 V"],
        )
        self.assertEqual(item["specs"][-1]["product_spec"]["spec_type"], "text")
        self.assertEqual(
            dict(self.trace[-1][2]["description"]),
            {k: v for k, v in self.sources.items() if k != "1"},
        )
        for e in item["evidence"][-2:]:
            loc = json.loads(e["locator"])
            self.assertEqual(
                e["excerpt"], s["sources"][loc["evidence_loc"]]["text"][loc["start"] : loc["end"]]
            )

    def test_fallback_review_and_conflict(self):
        self.sources.update(
            {
                "2": "주파수 50/60Hz",
                "3": "표면 SUS304",
                "4": "출력 15ufx",
                "5": "회사A",
                "6": "직경 50Z",
            }
        )
        for i, text in self.sources.items():
            if i == "1" or i == "5":
                continue
            name, raw = text.split()
            c = claim(i, "spec", i, spec_name=name, raw_value=raw)
            c["unit"] = dict(
                spec_kind="text" if i == "3" else "quantity",
                canonical_unit=None,
                quantity_kind=None,
                unit_basis="uncertain",
                expression_kind="compound",
            )
            self.claims.append(c)
        self.claims.append(claim("supplier", "vendor", "5", vendor_name="회사A"))
        self.issues["6"] = ["cross context conflict"]
        (item,) = self.extract(
            self.source("<table><tr><th>주파수<td>60Hz</tr><tr><th>직경<td>50Z</tr></table>")
        )[0]["items"]
        self.assertEqual(
            [x["product_spec"]["spec_data"] for x in item["specs"]],
            [dict(value=v) for v in ("50/60Hz", "SUS304", "15ufx")],
        )
        self.assertEqual(item["suppliers"][0]["raw_vendor_name"], "회사A")
        self.assertEqual(len(self.trace[1][2]["claims"]), 6)

    @archive_only
    def test_media_selection_and_chunks(self):
        s = self.source("<p>AX-1</p>")

        def obs(i, text, pdf=False, shared=False, drawing=False):
            h = str(i) * 64
            s["capture"][h] = p.v.now()
            f = dict(frame=1, size=[600, 400], table_candidate=False, ocr=[[[text, []]]])
            return dict(
                kind="PDF" if pdf else "IMG",
                id=i,
                uid=str(i),
                path="unused",
                sha256=h,
                page=2 if pdf else None,
                flags=dict(drawing=drawing, shared=shared),
                observation=f if pdf else dict(frame_count=1, frames=[f]),
            )

        self.media.return_value = [
            dict(
                version=dict(document_revision=s["source"]["revision"]),
                observations=[
                    obs(1, "기술 사양 24 V"),
                    obs(2, "기 밀 사양 24 V"),
                    obs(3, "AX-1 CONFIDENTIAL 24 V", True),
                    obs(4, "AX-1 도면 24 V"),
                    obs(5, "AX-2 전압 24 V", shared=True),
                    obs(6, "AX-1 24 V", drawing=True),
                    obs(7, "풍경사진"),
                    obs(8, "AX-1 전압 24 V", True),
                ],
            )
        ]
        self.cells = [
            dict(
                id=str(i),
                row=f"Length {i}",
                column="AX-1",
                parent="0",
                model="AX-1",
                spec_name=f"Length {i}",
                raw_value=str(i + 1),
                raw_unit="mm",
                component="",
                condition="",
                quantity="length",
            )
            for i in range(26)
        ]
        self.cells[0].update(spec_name="Current", raw_value="25A", raw_unit="A", quantity="current")
        from PIL import Image

        with patch(
            "scripts.run_spec_boost_pdf_nontable.source", return_value=Image.new("RGB", (20, 20))
        ):
            (item,) = self.extract(s)[0]["items"]
        self.assertEqual(len(item["specs"]), 26)
        self.assertEqual(item["specs"][0]["product_spec"]["spec_data"], {"value": "25A"})
        self.assertEqual(
            [len(d["locations"]) for _, model, d in self.trace if model == "gpt-6.1-terra"],
            [25, 1, 25, 1],
        )
        plan = self.db.execute("SELECT result FROM completed WHERE image='frames'").fetchone()[0]
        self.assertEqual([(f["id"], f["frame"]) for f in json.loads(plan)], [(1, 1), (8, 2)])

    def test_pending_and_changed(self):
        self.sources["2"] = "재질은 특수강입니다."
        a, b = self.source("A"), self.source("B", "2")
        self.args.max_calls = 2
        with self.assertRaisesRegex(ValueError, "budget_limit"):
            self.extract(a, b)
        pending = set(self.db.execute("SELECT listing,stage FROM work WHERE status='pending'"))
        self.assertIn(("test:1", "residual"), pending)
        self.assertIn(("test:2", "body"), pending)
        self.args.max_calls = 30
        with patch.object(p.unified, "tables", wraps=p.unified.tables) as tables:
            self.assertEqual(len(self.extract(a, b)), 2)
            self.assertEqual(tables.call_count, 1)
            self.sources["2"] = "재질은 합금강입니다."
            self.extract(a, self.source("C", "2"))
            self.assertEqual(tables.call_count, 2)
        self.assertEqual(self.ledger.new, 3)

    @archive_only
    def test_same_measurement_across_fields_and_sources(self):
        self.sources["2"] = "Width: 10 mm; Height: 10 mm"
        self.extra = [dict(loc="2", item_id=0, name="Width", quote="10 mm")]
        rows = self.extract(self.source("<table><tr><th>Height<td>10 mm</tr></table>"))
        (item,) = rows[0]["items"]
        specs = [x["product_spec"] for x in item["specs"]]
        self.assertEqual(
            [(s["spec_name"], s["raw_value"]) for s in specs],
            [("Height", "10 mm"), ("Width", "10 mm")],
        )
        loc = json.loads(item["evidence"][-1]["locator"])
        self.assertEqual((loc["start"], loc["end"]), (7, 12))
        result = p.database(rows, self.root / "equal-values.sql", self.ledger)
        self.assertEqual(result["primary"]["counts"]["product_spec"], 2)

    def test_no_residual_when_body_exhausted(self):
        self.sources["2"] = "표면 재질 SUS304"
        spec = claim("m", "spec", "2", spec_name="표면 재질", raw_value="SUS304")
        spec["unit"] = dict(
            spec_kind="text",
            canonical_unit=None,
            quantity_kind=None,
            unit_basis="none",
            expression_kind="other",
        )
        self.claims.append(spec)
        (item,) = self.extract(self.source("test"))[0]["items"]
        self.assertEqual(item["specs"][0]["product_spec"]["spec_data"], dict(value="SUS304"))
        self.assertEqual([x[0] for x in self.trace], ["venfit_extract", "venfit_review"])

    def test_unit_guards(self):
        for raw, header in [
            ("25A", ""),
            ("125A", "A"),
            ("10K", ""),
            ("10", "K"),
            ("1~2 cm", "mm"),
            ("50/60Hz", ""),
            ("2×3×4×5", "mm"),
            ("1~3", ""),
        ]:
            self.assertEqual(te.product_spec("등급", raw, header)["spec_data"], dict(value=raw))
        for raw, typ in [
            ("1~3 MPa", "range"),
            ("최대 5kg", "bound"),
            ("2×3 mm", "dimension"),
            ("5mm±2%", "tolerance"),
            ("3 m/s", "numeric"),
        ]:
            self.assertEqual(te.product_spec("값", raw)["spec_type"], typ)

    def test_quantity_requires_independent_confirmation(self):
        for name, raw, unit, kind in [
            ("정격전류", "25A", "A", "current"),
            ("온도", "300K", "K", "temperature"),
            ("Power", "2W", "W", "power"),
            ("Length", "2m", "m", "length"),
        ]:
            for proposed, reviewed in [
                (None, None),
                (kind, None),
                (None, kind),
                (kind, "mass"),
                ("mass", "mass"),
            ]:
                spec = te.product_spec(
                    name, raw, quantity_kind=proposed, verified_quantity=reviewed
                )
                self.assertEqual(spec, te.verbatim(name, raw))
            self.assertEqual(te.product_spec(name, "25", unit)["spec_type"], "text")
            spec = te.product_spec(name, raw, quantity_kind=kind, verified_quantity=kind)
            self.assertEqual(spec["spec_type"], "numeric")
        for i, name, raw, kind in [
            ("2", "전류", "25A", "current"),
            ("3", "정격전류", "125A", "current"),
            ("4", "온도", "300K", "temperature"),
            ("5", "절대온도", "310K", "temperature"),
        ]:
            self.sources[i] = name + " " + raw
            spec = claim(i, "spec", i, spec_name=name, raw_unit=raw[-1], raw_value=raw)
            spec["unit"] = dict(
                spec_kind="quantity",
                canonical_unit=raw[-1],
                quantity_kind=kind,
                expression_kind="scalar",
                unit_basis="explicit",
            )
            self.claims.append(spec)
        self.verified = {"2": "current", "4": "temperature", "5": "length"}
        (item,) = self.extract(self.source("AX-1"))[0]["items"]
        self.assertEqual(
            [x["product_spec"]["spec_data"] for x in item["specs"]],
            [
                dict(value=25, unit="A"),
                dict(value="125A"),
                dict(value=26.85, unit="°C"),
                dict(value="310K"),
            ],
        )

    @archive_only
    def test_marked_table_and_pdf_sibling(self):
        def observation(kind, text, page):
            f = dict(ocr=[[[text, []]]], table_candidate=True, frame=1, size=[640, 480])
            return dict(
                kind=kind,
                id=page,
                page=page,
                uid="u",
                path="unused",
                sha256=sha256(kind.encode()).hexdigest(),
                flags=dict(drawing=False, shared=False),
                observation=f if kind == "PDF" else dict(frame_count=1, frames=[f]),
            )

        group = dict(
            observations=[
                observation("IMG", "전압 10 V C O N F I D E N T I A L", 1),
                observation("PDF", "AX-1 정격전압 10 V", 2),
                observation("PDF", "기밀", 3),
            ]
        )
        for mode in ("pilot", "continuous"):
            self.assertEqual(list(p.frame_images(group, mode)), [])

        first = observation("PDF", "AX-1 정격전압 10 V", 1)
        for text in ("기밀시험 압력 0.8 MPa", "방수 기밀성", "기밀검사", "기밀도", "기밀 패킹"):
            with self.subTest(text=text):
                pages = dict(observations=[first, observation("PDF", text, 2)])
                self.assertEqual([f["page"] for f in p.frame_images(pages)], [1, 2])
        for mark in (
            "대외비",
            "사외비",
            "비공개",
            "외부유출금지",
            "무단복제금지",
            "기밀문서",
            "기밀자료",
            "기밀도면",
            "기밀사항",
            "기밀정보",
            "기밀등급",
            "기밀유지",
            "CONFIDENTIAL",
            "INTERNAL USE ONLY",
            "PROPRIETARY",
            "기밀시험 압력 0.8 MPa 대외비",
        ):
            with self.subTest(mark=mark):
                pages = dict(observations=[first, observation("PDF", mark, 2)])
                self.assertEqual(list(p.frame_images(pages)), [])
        second = observation("PDF", "기밀시험 압력 0.8 MPa", 2)
        second["flags"]["confidential"] = True
        self.assertEqual(list(p.frame_images(dict(observations=[first, second]))), [])

    def test_conditions_and_contacts_in_tables_and_residual(self):
        conditions = {"2": "100 W @ 25 °C", "3": "10 A @ 250 VAC"}
        values = conditions | {"4": "sales@example.com", "5": "https://example.com"}
        self.sources.update(values)
        s = self.source("AX-1")
        row = dict(items=[dict(raw_model_name="AX-1", raw_item_name="AX-1", specs=[])])
        jobs = [
            dict(item_id=0, evidence_loc=loc, start=0, end=len(raw), **te.product_spec(name, raw))
            for (loc, raw), name in zip(
                values.items(), ("출력", "정격전류", "메일", "주소"), strict=False
            )
        ]
        self.extra = [
            dict(loc=x["evidence_loc"], item_id=0, name=x["spec_name"], quote=x["raw_value"])
            for x in jobs[:2]
        ]
        table = p.unified.select(row, s["sources"], jobs, Counter(), [])
        residual = p.unified.residual(p.Ledger(self.db, self.args), s, row, [])
        self.assertEqual(table["holds"], {"non_spec": 2})
        for result in (table, residual):
            self.assertEqual(
                [x["raw_value"] for x in result["accepted"]], list(conditions.values())
            )
        self.assertEqual(dict(self.trace[-1][2]["description"]), conditions)

    def test_restored_cells_and_duplicate_labels(self):
        s = self.source("test")
        for n, t in enumerate(("길이", "10", "중량 (kg)", "5", "Weight", "8 kg")):
            s["sources"][str(n + 2)] = dict(
                kind="td", text=t, locator=dict(index=n), cell=["T", 1 + n // 2, 1 + n % 2, 1, 1]
            )
        s["sources"]["3"]["header_unit"] = "mm"
        (item,) = self.extract(s)[0]["items"]
        (x,) = item["specs"]
        self.assertEqual(x["product_spec"]["spec_data"], dict(unit="mm", value=10))
        self.assertEqual(len(self.trace), 3)

    def test_shared_spec_preserves_individual_candidate(self):
        source = self.source("""<table><tr><th>Model<th>Pressure (bar)</tr>
            <tr><td>AX-1<td>6</tr><tr><td>AX-2<td></tr></table>
            <table><tr><th>Model<th>AX-1<th>AX-2</tr>
            <tr><th>Pressure (bar)<td colspan=2>5</tr></table>""")
        row = dict(items=[dict(raw_model_name=model, specs=[]) for model in ("AX-1", "AX-2")])
        result = p.unified.tables(source, row, [])
        self.assertEqual(
            [(x["scope"], x["raw_value"]) for x in result["accepted"]],
            [("AX-1", "6"), ("AX-2", "5")],
        )
        self.assertEqual(result["holds"]["individual_spec_precedence"], 1)

    def test_literal_attribute_decisions_and_replay(self):
        self.excluded_pairs = {"Shipping weight", "Price(FOB)"}
        s = self.source("""<div id="ATTRIBUTES"><table>
            <tr><th>Size<td>5 * 1.8 * 0.5 mm<th>Weight<td>44 mg</tr>
            <tr><th>Material<td><span>STEEL, SUS</span> + <span>STEEL, SUS</span> -</tr>
            <tr><th>Shipping weight<td>10 kg<th>Price(FOB)<td>$115 / Pack</tr>
            <tr><th>MOQ<td>500 Packs<th>Length<td>N/A</tr></table></div>""")
        rows = self.extract(s)
        pairs = self.trace[2][2]["pairs"]
        self.assertEqual(
            [x[3] for x in pairs], ["Size", "Weight", "Material", "Shipping weight", "Price(FOB)"]
        )
        specs = [x["product_spec"] for x in rows[0]["items"][0]["specs"]]
        self.assertEqual(
            [x["raw_value"] for x in specs],
            ["5 * 1.8 * 0.5 mm", "44 mg", "STEEL, SUS + STEEL, SUS -"],
        )
        self.assertEqual(specs[1]["spec_data"], dict(value=0.000044, unit="kg"))
        self.args.offline_verify = True
        self.assertEqual(self.extract(s), rows)
        self.assertEqual(self.ledger.new, 0)

    def test_table_reasons_and_legacy_replay(self):
        self.excluded_pairs = {"Weight"}
        s = self.source("<table><tr><th>Size<td>5 mm</tr><tr><th>Weight<td>44 mg</tr></table>")
        self.extract(s)
        stage = json.loads(
            self.db.execute("SELECT result FROM completed WHERE image='tables'").fetchone()[0]
        )
        self.assertEqual(stage["holds"]["review_excluded"], [1])
        with patch.object(p, "write_result") as write:
            p.report(self.ledger, {}, self.root)
            (report,) = write.call_args.args[1]["table_reviews"]
            self.assertEqual(report["reviews"], stage["reviews"])
            self.assertEqual(report["listing"], "test:1")
        self.assertEqual(
            {d["spec_name"]: (d["keep"], d["reason"]) for d in stage["reviews"]},
            {"Size": (True, "검토 Size"), "Weight": (False, "검토 Weight")},
        )
        row = dict(items=[dict(raw_model_name="AX-1", raw_item_name=None, specs=[])])
        plan = p.unified.tables(s, row, [])
        with patch.object(self.ledger, "request", return_value=([], None)) as mock:
            p.unified.request(self.ledger, s, row, 1, [[0], [1]])
            req, _, expected = mock.call_args.args
        a, b = stage["reviews"]

        def decision(x):
            return {k: x[k] for k in ("id", "reason", "keep")}

        for bad in [[a], [a, a], [a, dict(b, reason=" ")], [a, dict(b, id="9")]]:
            with self.assertRaises(ValueError):
                p.validate(req, dict(reviews=list(map(decision, bad))), expected)
        self.ledger.config.pop("table_reasons")
        legacy = p.unified.review_tables(self.ledger, s, row, plan)
        self.assertNotIn("reviews", legacy)
        self.assertEqual(legacy["accepted"], stage["accepted"])

    def test_contextual_trade_review_and_exact_keys(self):
        self.sources["2"] = (
            "기어박스는 스테인리스 박스 구조이며 포장 속도는 60개/분입니다. 배송은 무료입니다."
        )
        self.extra = [
            dict(loc="2", item_id=0, name="기어박스", quote="스테인리스 박스"),
            dict(loc="2", item_id=0, name="포장 속도", quote="60개/분"),
        ]
        self.excluded_pairs = {"운송 안내"}
        s = self.source("""<div id="ATTRIBUTES"><table>
            <tr><th>Delivery pressure<td>4 bar</tr><tr><th>제어박스 재질<td>ABS</tr>
            <tr><th>운송 안내<td>익일 배송</tr><tr><th>최소주문수량<td>12개</tr>
            <tr><th>fOb Price<td>100 USD</tr></table></div>""")
        (item,) = self.extract(s)[0]["items"]
        self.assertEqual(
            [x[3] for x in self.trace[2][2]["pairs"]],
            ["Delivery pressure", "제어박스 재질", "운송 안내"],
        )
        self.assertEqual(
            [x["product_spec"]["spec_name"] for x in item["specs"]],
            ["Delivery pressure", "제어박스 재질", "기어박스", "포장 속도"],
        )
        self.assertEqual(self.trace[3][2]["description"], [["2", self.sources["2"]]])
        for name in ("MOQ", "FOB Price", "Payment Terms", "최소주문수량"):
            self.assertTrue(te.commercial(name))
            self.assertFalse(te.commercial(name + " sensor"))
