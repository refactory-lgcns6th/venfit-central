from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from l4 import v2_media_vision as vision


class VisionTest(TestCase):
    def setUp(self):
        self.frame = dict(
            anchors=[["0", "X1", "press", ""], ["1", "X2", "press", ""]], flags=dict(shared=False)
        )
        self.c = dict(
            id="a",
            parent="0",
            model="X1",
            row="Length",
            column="X1",
            spec_name="Length",
            raw_value="2 cm",
            raw_unit="cm",
            condition="",
            component="",
            quantity="length",
        )
        self.r = dict(self.c, verdict="confirm", scope="product", reason="X1 cell")

    def test_blind(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.jpg"
            path.write_bytes(b"image")
            with patch.object(vision.pilot, "original", return_value=path):
                req = vision.request(self.frame, [dict(self.c, confidence=1, reason="secret")])
        self.assertIs(req["store"], False)
        self.assertEqual(req["model"], "gpt-6-luna")
        payload = vision.json.loads(req["input"][0]["content"][0]["text"])
        self.assertEqual(payload["locations"], [dict(id="a", row="Length", column="X1")])

    def test_value_and_scope(self):
        n = vision.assess(self.frame, self.c, dict(self.r, raw_value="2cm"))
        self.assertEqual(n["product_spec"]["spec_data"], dict(value=20, unit="mm"))
        for change in [
            dict(raw_value="2.0 cm"),
            dict(model="X2"),
            dict(parent="1"),
            dict(scope="drawing"),
            dict(scope="ambiguous"),
            dict(scope="component"),
            dict(component="Camera specification"),
            dict(verdict="hold"),
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                vision.assess(self.frame, self.c, dict(self.r, **change))
        for change in [
            dict(column="X2"),
            dict(column="X1 X2"),
            dict(model="X2"),
            dict(row="Camera specification > IP"),
            dict(row="Sensor > Length"),
            dict(row="Pump > Length"),
            dict(column="Power supply / X1"),
            dict(row="도면 치수선"),
            dict(raw_value="–"),
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                vision.assess(self.frame, dict(self.c, **change), dict(self.r, **change))

    def test_verbatim(self):
        for kind, unit, value in [("grade", "", "IP67"), ("industrial", "VA", "10 VA")]:
            c = dict(self.c, quantity=kind, raw_unit=unit, raw_value=value)
            n = vision.assess(self.frame, c, dict(self.r, **c))
            self.assertEqual(n["route"], "verbatim")
            self.assertEqual(n["product_spec"]["raw_value"], value)

    def test_wrong_model_with_same_value(self):
        wrong = dict(self.c, row="X2", column="X2", model="X2")
        with self.assertRaisesRegex(ValueError, "model_scope"):
            vision.assess(self.frame, wrong, dict(self.r, **wrong))
        frame = dict(self.frame, anchors=[self.frame["anchors"][0]], multi_model=True)
        with self.assertRaisesRegex(ValueError, "model_scope"):
            vision.assess(frame, dict(self.c, model=""), dict(self.r, model=""))

    def test_camera_merged_header(self):
        c = dict(
            self.c,
            row="Camera specification > Waterproof performance",
            spec_name="Waterproof performance",
            quantity="grade",
            raw_value="IP69K",
            raw_unit="",
        )
        with self.assertRaisesRegex(ValueError, "component"):
            vision.assess(self.frame, c, dict(self.r, **c))

    def test_offline_never_sends(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(vision.v.llm, "send") as send,
            patch.object(vision.v.llm, "credentials") as credentials,
        ):
            path = Path(tmp) / "test.png"
            path.write_bytes(b"image")
            ledger = vision.Ledger(Path(tmp) / "ledger")
            with patch.object(vision.pilot, "original", return_value=path):
                with self.assertRaisesRegex(ValueError, "missing checkpoint"):
                    ledger.call("k", self.frame)
                wire = vision.pack(vision.request(self.frame)).encode()
                h = vision.sha256(b"k" + wire).hexdigest()
                ledger.cache[h] = dict(listing="k", stage=1, rows=[self.c])
                self.assertEqual(ledger.call("k", self.frame)["rows"], [self.c])
            send.assert_not_called()
            credentials.assert_not_called()

    def test_prior_and_new_conflicts(self):
        def spec(n):
            return dict(spec_name="Length", spec_data=dict(value=n, unit="mm"))

        ds = [
            dict(
                status="confirmed",
                candidate=dict(parent=p),
                normalization=dict(product_spec=spec(x)),
            )
            for p, x in [("0", 1), ("0", 2), ("1", 1), ("1", 2), ("2", 1), ("2", 1)]
        ]
        vision.resolve([("0", spec(1))], ds)
        self.assertEqual(
            [d.get("reason") for d in ds],
            ["existing_duplicate", "existing_conflict", "conflict", "conflict", None, "duplicate"],
        )

    def cell(self, index, label, value, **fields):
        c = dict(self.c, spec_name=label, raw_value=value, **fields)
        spec = dict(spec_name=label, spec_data=dict(value=value))
        return dict(
            frame="a",
            index=index,
            candidate=c,
            review=dict(c),
            status="confirmed",
            normalization=dict(product_spec=spec),
        )

    def test_separate_limit_even_if_held(self):
        for column, value in [
            ("LIMIT", "±3 mm"),
            ("허용공차", "3 mm"),
            ("조건", "No load"),
            ("X1", "±3 mm"),
        ]:
            with self.subTest(column=column):
                dims = self.cell(0, "Dimensions", "195×89×365", row="23")
                limit = self.cell(1, "Dimensions", value, row="23", column=column)
                limit.update(status="held", reason="model_scope")
                other = self.cell(2, "Weight", "12", row="24")
                vision.refine([dims, limit, other])
                self.assertEqual(dims["reason"], "missing_condition")
                self.assertEqual(dims["related_cell"], dict(frame="a", index=1))
                self.assertEqual(limit["reason"], "model_scope")
                self.assertEqual(other["status"], "confirmed")

    def test_other_frame_and_inline_tolerance(self):
        volts = self.cell(0, "DC input voltage", "24V")
        peer = self.cell(1, "입력전압 / DC input voltage", "24V", condition="LIMIT: 21~30 V")
        peer.update(frame="b", status="held")
        kept = self.cell(2, "Accuracy", "±1.0 % F.S", row="Accuracy")
        lost = self.cell(3, "Height", "15 mm", condition="±3 mm", row="Height")
        vision.refine([volts, peer, kept, lost])
        self.assertEqual(volts["reason"], "missing_condition")
        self.assertEqual(lost["reason"], "missing_condition")
        self.assertEqual(kept["status"], "confirmed")

    def test_bilingual_duplicates(self):
        for reverse in (False, True):
            en = self.cell(0, "Output wave form", "Pure sine wave (D.S.P)")
            both = self.cell(1, "출력파형 / Output Waveform", "Pure sine\nwave (D.S.P)")
            other = self.cell(2, "Output wave form", "Pure sine wave (D.S.P)", parent="1")
            different = self.cell(3, "Output wave form", "Square wave")
            ds = [en, both, other, different]
            vision.refine(ds[::-1] if reverse else ds)
            self.assertEqual(en["reason"], "bilingual_duplicate")
            self.assertEqual(en["related_cell"], dict(frame="a", index=1))
            self.assertTrue(all(d["status"] == "confirmed" for d in ds[1:]))
        self.assertTrue(vision.same_label("소비 전력", "Power consumption"))
        self.assertFalse(vision.same_label("Voltage", "입력전압 Input Voltage"))
        self.assertFalse(vision.same_label("Input Voltage", "Output Voltage"))

    def test_scope_in_normalized_name_and_single_item(self):
        c = dict(
            self.c,
            spec_name="Voltage (V)",
            row="Output > Voltage (V)",
            raw_value="24",
            raw_unit="V",
            quantity="voltage",
        )
        spec = vision.assess(self.frame, c, dict(self.r, **c))["product_spec"]
        self.assertEqual(spec["spec_name"], c["row"])
        self.assertEqual(spec["spec_data"], dict(value=24, unit="V"))
        frame = dict(self.frame, anchors=self.frame["anchors"][:1])
        c = dict(self.c, model="", column="basic functions")
        vision.assess(frame, c, dict(self.r, **c))
        with self.assertRaisesRegex(ValueError, "model_scope"):
            vision.assess(dict(frame, flags=dict(shared=True)), c, dict(self.r, **c))

    def test_reserve_and_restart(self):
        with TemporaryDirectory() as tmp, patch.object(vision, "CAP", vision.m.price(50, 100) * 3):
            path = Path(tmp) / "calls"
            ledger = vision.Ledger(path)

            def reserve(i):
                try:
                    ledger.reserve("k", str(i), 1, 50, 100)
                    return True
                except ValueError:
                    return False

            with ThreadPoolExecutor(14) as workers:
                self.assertEqual(sum(workers.map(reserve, range(20))), 3)
            with path.open("ab") as f:
                f.write(b'{"partial"')
            restarted = vision.Ledger(path)
            self.assertEqual(restarted.spent, vision.CAP)
            self.assertEqual(restarted.calls, ledger.calls)
            with self.assertRaisesRegex(ValueError, "budget_limit"):
                restarted.reserve("k", "h", 1, 50, 100)
