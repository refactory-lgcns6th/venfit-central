import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryFile
from unittest.mock import patch

from scripts import run_spec_boost_reread61 as b


class Reread61(unittest.TestCase):
    def setUp(self):
        self.frame = dict(
            id=3, flags=dict(shared=False, drawing=False), anchors=[["0", "ABC", "unit", None]]
        )
        self.c = dict(
            id="1",
            parent="0",
            row="Weight",
            column="ABC",
            model="ABC",
            raw_value="46",
            raw_unit="kg",
            quantity="mass",
            component="",
            spec_name="Weight",
            condition="",
        )
        self.r = {k: self.c[k] for k in ["id", *b.vision.KEYS]}
        self.r.update(scope="product", verdict="confirm", reason="ok")
        self.req = dict(
            max_output_tokens=100,
            instructions="check",
            input=[dict(content=[{}, dict(image_url="data")])],
            text=dict(format=dict(schema={})),
        )

    def test_two_blind_batches(self):
        rows = [dict(candidate=dict(self.c, id=i), status="held", review=None) for i in "12"]
        first = {"1": self.r, "2": dict(self.r, id="2", scope="component")}
        with patch.object(
            b.p, "reread", side_effect=[(first, "a"), ({"1": dict(self.r, raw_value="47")}, "b")]
        ) as read:
            b.read_image(None, self.frame, rows)
        self.assertEqual(
            [(len(x.args[2]), x.args[-1]) for x in read.call_args_list], [(2, True), (1, False)]
        )
        self.assertEqual([x["reason"] for x in rows], ["reread_mismatch", "component"])
        self.assertTrue(all(x["status"] == "held" for x in rows))

    def test_gates(self):
        for kw, reason in [
            (dict(component="Sensor"), "component"),
            (dict(scope="drawing"), "drawing"),
            (dict(condition="±3mm"), "reread_mismatch"),
        ]:
            self.assertEqual(b.p.gate(self.frame, self.c, dict(self.r, **kw))[0], reason)
        self.assertTrue(b.match([("0", dict(spec_name="Fluid"))], "0", "적용유체"))
        self.assertFalse(b.match([("0", dict(spec_name="Fluid"))], "1", "적용유체"))
        self.assertEqual(
            b.p.exclude(self.frame, self.c, [("0", dict(spec_name="Weight"))]), "existing_duplicate"
        )

    def test_normalize_and_tolerance(self):
        norm = b.vision.assess(self.frame, self.c, self.r)
        self.assertEqual(b.verify_norm(self.c, norm)["product_spec"]["spec_data"]["value"], 46)
        with self.assertRaises(ValueError):
            b.verify_norm(self.c, dict(norm, product_spec={"wrong": 1}))
        d = dict(
            candidate=self.c,
            prior_review=dict(self.r, condition="±3 kg"),
            frame="k",
            normalization=norm,
            status="confirmed",
            review=self.r,
        )
        data = dict(frames={"k": dict(self.frame, listing="k")}, results={"k": dict(decisions=[])})
        self.assertFalse(b.finalize(data, {"k": []}, [d]))
        self.assertEqual(d["reason"], "missing_condition")

    def test_live_resume_offline_and_integrity(self):
        def send(wire, key):
            req = json.loads(wire)
            self.assertIs(req["store"], False)
            self.assertEqual(req["model"], b.TERRA)
            return "received", dict(
                model=b.TERRA,
                status="completed",
                usage=dict(
                    input_tokens=50,
                    output_tokens=20,
                    input_tokens_details=dict(cache_write_tokens=40),
                ),
                output=[dict(content=[dict(type="output_text", text='{"rows":[{"id":"1"}]}')])],
            )

        with (
            TemporaryFile() as f,
            patch.object(b.v.llm, "credentials", return_value="stub") as creds,
            patch.object(b.v.llm, "send", side_effect=send) as api,
        ):
            for live in [True, True, False]:
                f.seek(0)
                ledger = b.Ledger(f, live)
                rows, _ = ledger.request(self.req.copy(), 3, ["1"], True)
                self.assertEqual(rows, [{"id": "1"}])
                self.assertEqual(ledger.nano, 160000)
            api.assert_called_once()
            creds.assert_called_once()
            f.seek(0)
            raw = f.read().replace(b'"nano":160000', b'"nano":160001')
            f.seek(0)
            f.write(raw)
            f.seek(0)
            with self.assertRaises(ValueError):
                b.Ledger(f, False)

    def test_no_double_spend_on_interruption(self):
        with (
            TemporaryFile() as f,
            patch.object(b.v.llm, "credentials", return_value="stub"),
            patch.object(b.v.llm, "send", side_effect=RuntimeError) as api,
        ):
            with self.assertRaises(RuntimeError):
                b.Ledger(f, True).request(self.req.copy(), 3, ["1"], True)
            f.write(b'{"partial"')
            f.seek(0)
            ledger = b.Ledger(f, True)
            self.assertEqual(ledger.request(self.req.copy(), 3, ["1"], True)[0], [])
            self.assertGreater(ledger.nano, 0)
            api.assert_called_once()

    def test_atomic_caps(self):
        for limit, cap in [(1, b.CAP), (600, 200_000_000)]:
            with (
                TemporaryFile() as f,
                patch.object(b, "LIMIT", limit),
                patch.object(b, "CAP", cap),
                patch.object(b.v.llm, "credentials", return_value="stub"),
                patch.object(b.v.llm, "send", return_value=("TimeoutError", None)) as api,
            ):
                ledger = b.Ledger(f, True)

                def issue(i, *, ledger=ledger):
                    with self.assertRaises(ValueError):
                        ledger.request(self.req.copy(), i, ["1"], True)

                with ThreadPoolExecutor(10) as pool:
                    list(pool.map(issue, range(10)))
                api.assert_called_once()
                self.assertEqual(len(ledger.calls), 1)
                self.assertLessEqual(ledger.nano, cap)

    def test_luna_invalid_batch_once_and_packet(self):
        d = dict(candidate=self.c, frame="k", index=5, status="held", review=None)
        with TemporaryFile() as f:
            ledger = b.Ledger(f, False)
            ledger.calls[3, b.LUNA, False] = {"status": "invalid"}
            batch = {"1": self.r}
            with patch.object(
                b.p, "reread", side_effect=[(batch, "t"), ({}, "bad"), (batch, "l")]
            ) as read:
                b.read_image(ledger, self.frame, [d])
            self.assertEqual([x.args[-1] for x in read.call_args_list], [True, False, False])
        d["l2"] = b.verify_norm(self.c, d["normalization"])
        frame = dict(self.frame, listing="k", uid="u", sha256="s", path="p", frame=1)
        x = b.packet(d, {"k": frame}, {"k": dict(source={})})
        self.assertEqual([r["api_model"] for r in x["reviews"]], [b.TERRA, b.LUNA])
        self.assertEqual([r["model"] for r in x["reviews"]], ["ABC", "ABC"])
        self.assertEqual(x["reviews"][1]["request_sha256"], "l")
