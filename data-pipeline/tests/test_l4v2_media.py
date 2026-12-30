import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from l4 import v2_media as m


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.s = dict(
            anchors=[["0", "A1", "Motor", None]],
            obs=[
                dict(
                    id=5,
                    uid="u",
                    sha256="abc",
                    coordinate="px",
                    kind="IMG",
                    flags=dict(drawing=False, shared=False),
                    observation=dict(
                        frames=[
                            dict(frame=1, ocr=[[["전력", [0, 0, 2, 2]], ["1.2kW", [3, 0, 7, 2]]]])
                        ]
                    ),
                )
            ],
        )
        self.src = m.sources(self.s)
        self.c = dict(
            id="x",
            parent="0",
            quantity="power",
            reason="secret",
            facts=[
                dict(field=k, loc="5F1", verbatim_excerpt=v)
                for k, v in zip(
                    ("spec_name", "raw_value", "raw_unit"), ("전력", "1.2kW", "kW"), strict=False
                )
            ],
            evidence=[dict(loc="5F1", use="support", verbatim_excerpt="전력 1.2kW")],
        )

    def validate(self):
        return m.validate(self.s, self.src, list(self.src), self.c)

    def test_decimal_and_bounds(self):
        d = dict(self.validate(), candidate=self.c)
        self.assertEqual(
            d["normalization"]["product_spec"]["spec_data"], {"value": 1200, "unit": "W"}
        )
        self.assertEqual(d["facts"][1]["boxes"], [[3, 0, 7, 2]])
        self.assertEqual(d["facts"][1]["frame"], 1)
        self.c["facts"][1]["verbatim_excerpt"] = "2kW"
        with self.assertRaisesRegex(ValueError, "partial_value"):
            self.validate()

    def test_model_and_source(self):
        self.c["parent"] = "1"
        with self.assertRaisesRegex(ValueError, "parent"):
            self.validate()
        self.c["parent"] = "0"
        self.s["obs"][0]["flags"]["shared"] = True
        with self.assertRaisesRegex(ValueError, "model_scope"):
            self.validate()
        self.s["obs"][0]["flags"]["drawing"] = True
        self.assertFalse(m.sources(self.s))
        with self.assertRaisesRegex(ValueError, "drawing"):
            self.validate()

    def test_exact(self):
        self.c["facts"][1]["verbatim_excerpt"] = "1.2KW"
        with self.assertRaisesRegex(ValueError, "absent_quote"):
            self.validate()

    def test_review_needs_value(self):
        d = dict(self.validate(), candidate=self.c)
        with self.assertRaisesRegex(ValueError, "review_value"):
            m.review(
                self.src,
                list(self.src),
                d,
                dict(
                    verdict="confirm",
                    issues=[],
                    reason="ok",
                    citations=[dict(loc="5F1", use="support", verbatim_excerpt="전력")],
                ),
            )
        self.assertNotIn("status", d)
        self.assertFalse(json.loads(m.request(self.s, self.src, list(self.src)))["store"])

    def test_collision(self):
        d = dict(self.validate(), status="confirmed", candidate=self.c)
        existing = dict(product_spec=dict(spec_name="전력", raw_value="original"))
        m.resolve([dict(specs=[existing])], [d])
        self.assertEqual(d["reason"], "existing")
        self.assertEqual(existing["product_spec"]["raw_value"], "original")
        a, b = [dict(d, status="confirmed") for _ in range(2)]
        m.resolve([dict(specs=[])], [a, b])
        self.assertEqual((a["status"], b["reason"]), ("confirmed", "duplicate"))
        b.update(
            status="confirmed", normalization=dict(name="전력", product_spec={"raw_value": "2"})
        )
        m.resolve([dict(specs=[])], [a, b])
        self.assertEqual((a["reason"], b["reason"]), ("conflict", "conflict"))

    def test_blind_review_and_resume(self):
        self.s["row"] = {"items": [{"specs": []}]}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            ledger = m.Ledger(path)

            def call(k, body, claims=None):
                req = json.loads(body)
                self.assertFalse(req["store"])
                self.assertEqual(req["model"], "gpt-6-luna")
                if claims is None:
                    rows = [self.c]
                else:
                    self.assertNotIn("secret", req["input"])
                    self.assertNotIn("reason", claims[0])
                    self.assertNotIn("confidence", claims[0])
                    rows = [
                        dict(
                            id="x",
                            verdict="confirm",
                            reason="ok",
                            issues=[],
                            citations=self.c["evidence"],
                        )
                    ]
                h = m.sha256(k.encode() + body).hexdigest()
                ledger.record(
                    dict(
                        attempt=len(ledger.calls) + 1, hash=h, nano=1, status="completed", rows=rows
                    )
                )
                return rows

            ledger.call = call
            self.s.update(snapshot="v", group=m.IMG)
            result = m.process("test", self.s, ledger)
            self.assertEqual(result["decisions"][0]["status"], "confirmed")
            self.assertEqual(m.process("test", self.s, m.Ledger(path)), result)

    def test_table_alignment(self):
        self.s["obs"] = [
            dict(
                id=2,
                kind="PDF",
                flags=dict(drawing=False, shared=False),
                uid="p",
                page=3,
                sha256="hash",
                coordinate="pt",
                native_text="",
                ocr_text="",
                observation=dict(
                    tables=[
                        dict(cells=[[0, 0, "전력", [0, 0, 2, 2]], [1, 1, "1.2kW", [2, 2, 4, 4]]])
                    ]
                ),
            )
        ]
        self.src = m.sources(self.s)
        for i, q in enumerate(self.c["facts"]):
            q["loc"] = "2T0r1c1" if i else "2T0r0c0"
        self.c["evidence"] = [dict(loc="2T0r1c1", use="support", verbatim_excerpt="1.2kW")]
        with self.assertRaisesRegex(ValueError, "wrong_cell"):
            self.validate()

    def test_ocr_error_and_review_hold(self):
        d = dict(self.validate(), candidate=self.c)
        review = dict(verdict="hold", issues=[], reason="ambiguous", citations=self.c["evidence"])
        with self.assertRaisesRegex(ValueError, "review_hold"):
            m.review(self.src, list(self.src), d, review)
        self.c["facts"][0]["verbatim_excerpt"] = "lnner Shield"
        with self.assertRaisesRegex(ValueError, "ocr_symbol"):
            m.review(self.src, list(self.src), d, dict(review, verdict="confirm"))

    def test_atomic_resume(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger"
            ledger = m.Ledger(path)

            def attempt(n):
                try:
                    ledger.reserve("k", str(n), 1, 10000000, 0)
                    return 1
                except ValueError:
                    return 0

            with ThreadPoolExecutor(14) as pool:
                self.assertEqual(sum(pool.map(attempt, range(14))), 3)
            with path.open("ab") as f:
                f.write(b'{"attempt":')
            resume = m.Ledger(path)
            self.assertEqual(resume.spent, 3000000000)
            with self.assertRaisesRegex(ValueError, "budget_limit"):
                resume.reserve("k", "a", 2, 1, 1)
