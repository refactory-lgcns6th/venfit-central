import unittest
from unittest.mock import patch

from scripts import run_spec_boost_pdf_nontable as b


class BoostTest(unittest.TestCase):
    def test_detail_only(self):
        f = dict(filter="detail", table_candidate=False, ocr=[[["Rated voltage 24V", []]]])
        o = dict(
            flags=dict(drawing=False),
            path="1.jpg",
            state="image_ocr",
            observation=dict(frame_count=1, frames=[f]),
        )
        self.assertGreater(b.score(o), 0)
        for changes in (dict(state="filtered"), dict(path="1.svg"), dict(flags=dict(drawing=True))):
            self.assertEqual(b.score(dict(o, **changes)), 0)
        for changes in (
            dict(table_candidate=True),
            dict(table_candidate=None),
            dict(filter="low_signal"),
            dict(ocr=[]),
        ):
            self.assertEqual(
                b.score(dict(o, observation=dict(frame_count=1, frames=[dict(f, **changes)]))), 0
            )

    def test_pilot(self):
        frames = {i: dict(track="B", listing=i // 2, rank=i, id=i) for i in range(60)}
        self.assertEqual(b.pilot_keys(frames), list(range(59, 10, -2)))
        self.assertEqual(b.batch_keys(["B1", "B2", "A/1"], ["B1"], [1]), ["B1", "A/1"])
        self.assertEqual(b.batch_keys(["B1", "B2", "A/1"], ["B1"], [1, 2]), ["B1", "B2", "A/1"])

    def test_prior_and_bilingual(self):
        for a, c in (
            (" 중 량", "Weight"),
            ("무게", "Weight"),
            ("Ingress protection", "Enclosure Protection Rating"),
            ("1회배출용량", "Unit Capacity"),
            ("재질", "Materials"),
        ):
            self.assertTrue(b.duplicate(a, c))
        self.assertFalse(b.duplicate("Voltage", "Input Voltage"))

    def test_bounds_and_retry(self):
        with patch.object(b, "LOG") as log:
            log.exists.return_value = False
            ledger = b.Ledger()
        e = dict(
            status="started",
            listing="A",
            stage=1,
            hash="x",
            bound=100000,
            nano=b.cost([100000, 16000, 0]),
        )
        with patch.object(b, "CAP", e["nano"] - 1), self.assertRaises(ValueError):
            ledger.account(e)
        ledger.account(e)
        with patch.object(b, "LIMIT", 1), self.assertRaises(ValueError):
            ledger.account(dict(e, stage=2))
        ledger.account(
            dict(e, status="completed", tokens=[100, 200, 0], nano=b.cost([100, 200, 0]))
        )
        self.assertEqual(ledger.spent, 110000)
        with self.assertRaises(ValueError):
            ledger.account(e)

    def test_reread(self):
        c = dict(id="a", row="Voltage", column="X1", raw_value="23.4V", condition="1bar")
        with patch.object(b, "source", return_value=b.Image.new("RGB", (2, 2))):
            req = b.request(dict(anchors=[], flags=dict(shared=False), track="A"), [c])
        self.assertFalse(req["store"])
        self.assertEqual(req["model"], "gpt-6-luna")
        text = req["input"][0]["content"][0]["text"]
        self.assertNotIn("23.4V", text)
        self.assertNotIn("1bar", text)

    def test_tolerance(self):
        c = dict(
            spec_name="Length",
            raw_value="30",
            condition="",
            row="Length",
            column="LIMIT",
            model="X",
        )
        d = dict(
            candidate=c,
            normalization=dict(product_spec=dict(spec_name="Length", spec_data=dict(value=30))),
        )
        self.assertIs(b.vision.missing_condition(d, [d]), d)
