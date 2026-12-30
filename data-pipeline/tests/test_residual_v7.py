import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pipeline.archive_profile import enabled

if not enabled:
    raise unittest.SkipTest("v7 requires the historical spec audit")
from scripts import recover_residual_v7 as r


class Budget(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name) / "journal"
        self.ledger = r.Ledger(self.log, True)
        self.wire = r.v6.request("a", 2, {}, [], [["1", "weight 1 kg"]])

    def test_crash_blocks_second_send(self):
        with (
            patch.object(r.batch.llm, "credentials", return_value="mock"),
            patch.object(r.batch.llm, "send", side_effect=RuntimeError) as send,
        ):
            with self.assertRaises(RuntimeError):
                self.ledger.invoke("body/a", self.wire)
            resumed = r.Ledger(self.log, True)
            self.assertIsNone(resumed.invoke("body/a", self.wire))
            self.assertGreater(resumed.nano, 0)
            self.assertEqual(send.call_count, 1)
            with self.assertRaises(ValueError):
                resumed.invoke("body/a", self.wire + b" ")

    def test_caps_before_send(self):
        for limit, model in [("CAP", r.LUNA), ("LIMIT", r.LUNA), ("TERRA_LIMIT", r.TERRA)]:
            with patch.object(r, limit, 0), patch.object(r.batch.llm, "send") as send:
                ledger = r.Ledger(self.log, True)
                ledger.key = "mock"
                with self.assertRaises(ValueError):
                    ledger.apply(
                        dict(
                            key="check/i" if model == r.TERRA else "body/a",
                            model=model,
                            status="reserved",
                            bounds=[20000, 3200],
                        )
                    )
                send.assert_not_called()
                self.assertFalse(ledger.calls)

    def test_no_store_or_offline_send(self):
        with r.batch.offline(), self.assertRaises(ValueError):
            r.Ledger(self.log, False).invoke("body/a", self.wire)
        with self.assertRaises(ValueError):
            self.ledger.invoke("body/a", json.dumps(dict(json.loads(self.wire), store=True)))

    def test_tamper_fails_closed(self):
        with (
            patch.object(r.batch.llm, "credentials", return_value="mock"),
            patch.object(r.batch.llm, "send", return_value=("timeout", {})),
        ):
            self.ledger.invoke("body/a", self.wire)
        self.log.write_bytes(self.log.read_bytes().replace(b"body/a", b"body/b"))
        with self.assertRaises(ValueError):
            r.Ledger(self.log, True)

    def test_settlement_replay(self):
        payload = dict(
            status="completed",
            model=r.LUNA,
            usage=dict(
                input_tokens=100, output_tokens=40, input_tokens_details={"cache_write_tokens": 20}
            ),
            output=[dict(content=[dict(type="output_text", text='{"specs":[]}')])],
        )
        self.ledger.key = "mock"
        with patch.object(r.batch.llm, "send", return_value=("received", payload)) as send:
            self.ledger.invoke("body/a", self.wire)
            resumed = r.Ledger(self.log, True)
            self.assertEqual(resumed.invoke("body/a", self.wire), {"specs": []})
            self.assertEqual(send.call_count, 1)
            self.assertEqual(resumed.nano, 30500)
            self.assertEqual(resumed.summary()["outstanding"], 0)


class Evidence(unittest.TestCase):
    def test_literal(self):
        def extract(value):
            answer = dict(specs=[dict(item_id=5, loc="s", quote=value, name="중량")])
            return list(
                r.v6.text_rows("k", {5: {}}, [["s", "제품 중량 1.25 kg"]], answer, r.Counter())
            )

        (row,) = extract("1.25 kg")
        self.assertEqual("제품 중량 1.25 kg"[row["start"] : row["end"]], "1.25 kg")
        self.assertFalse(extract("1.25kg"))
        self.assertFalse(extract("1.26 kg"))

    def test_classify(self):
        def page(text):
            return {"words": [[w, None] for w in text.split()]}

        self.assertEqual(
            r.classify(page("Table of contents 1 2 3 4 5 6 7 8 9"), True), "front_matter"
        )
        self.assertTrue(
            r.classify(page("Specification Input Voltage 12V Current 1A"), True).startswith("pick")
        )
        self.assertFalse(
            r.classify({"size": [600, 450], "filter": "low_signal"}, False).startswith("pick")
        )
        self.assertFalse(
            r.classify({"size": [600, 450], **page("배송안내 12kg")}, False).startswith("pick")
        )

    def test_model(self):
        anchors = {1: dict(raw_model_name="AZ-20"), 2: dict(raw_model_name="AZ-20L")}
        self.assertTrue(r.same_model(dict(item_id=1, model="AZ-20"), anchors, True))
        self.assertFalse(r.same_model(dict(item_id=1, model="AZ-20L"), anchors, True))
        self.assertFalse(r.same_model(dict(item_id=1, model=""), {1: anchors[1]}, True))
        self.assertFalse(r.model_hit("AZ-20L AZ-20/B AZ-20-9", "AZ-20"))
        self.assertTrue(r.model_hit("장치 AZ- 20, 12 V", "AZ-20"))

    def test_reread(self):
        x = dict(item_id=3, model="A33", name="Output", unit="mA", raw="0.15")
        self.assertTrue(r.agreement(x, x))
        for change in [
            dict(item_id=4),
            dict(model="A33B"),
            dict(unit="A"),
            dict(raw="0.16"),
            dict(raw="-0.15"),
        ]:
            self.assertFalse(r.agreement(x, dict(x, **change)))

    def test_conflicts(self):
        def row(i, name, value):
            return dict(
                item_id=i,
                listing="k",
                track=1,
                evidence_loc=name,
                start=0,
                end=len(value),
                **r.te.product_spec(name, value),
            )

        prior = {"k": [dict(listing_item_id=1, spec_name="무게", raw_value="3 kg")]}
        rows = [
            row(1, "Weight (kg)", "4 kg"),
            row(2, "Weight", "4 kg"),
            row(2, "input voltage", "24V"),
            row(2, "입력전압", "12V"),
        ]
        self.assertEqual(r.select(rows, prior, r.Counter()), [rows[1]])

    def test_same_value_different_spec(self):
        prior = {"k": [dict(listing_item_id=1, spec_name="Height", raw_value="10 mm")]}
        width = dict(
            item_id=1,
            listing="k",
            track=1,
            evidence_loc="w",
            start=0,
            end=5,
            **r.te.product_spec("Width", "10 mm"),
        )
        self.assertEqual(r.select([width], prior, r.Counter()), [width])

    def test_types(self):
        self.assertEqual(r.te.product_spec("Length", "0.035", "mm")["spec_type"], "numeric")
        for value in ("0.035(0.020)", "10 to 20 mm", "600mmHg", "NBR"):
            s = r.te.product_spec("Value", value)
            self.assertEqual(s["spec_type"], "text")
            self.assertEqual(s["spec_data"]["value"], value)

    def test_sample_shortage(self):
        rows = [
            dict(track=t, item_id=i, listing="k", media={"location": "table"})
            for t, n in [(2, 35), (3, 4)]
            for i in range(n)
        ]
        audit = r.sample(
            rows,
            {"k": {i: dict(raw_model_name="A", raw_item_name="P") for i in range(35)}},
            {"k": {"sources": {}}},
        )
        self.assertEqual(len({(x["track"], x["item_id"]) for x in audit}), 30)
        self.assertEqual(sum(x["track"] == 3 for x in audit), 4)
