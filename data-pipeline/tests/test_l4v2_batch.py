import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import sleep
from unittest.mock import patch

from l4 import units_v2 as u
from l4 import v2_batch as b
from pipeline.archive_profile import archive_only
from tests.test_l4v2_pipeline import claim, q, verify


def spec(value, unit, kind, canonical=None, **kw):
    f = dict(spec_name="X", raw_value=value, raw_unit=unit)
    if "condition" in kw:
        f["condition"] = kw.pop("condition")
    return u.convert(f, canonical or unit, kind, **kw)["product_spec"]["spec_data"]


class Units(unittest.TestCase):
    def test_conversions(self):
        for kind, target, values in [
            ("length", "mm", [("1.5", "m", 1500), ("250", "cm", 2500), ("1", "in", 25.4)]),
            ("power", "W", [("15", "kW", 15000), ("1", "PS", 735.49875)]),
            ("voltage", "V", [("250", "mV", 0.25), ("380", "V", 380), ("220", "V", 220)]),
            ("current", "A", [("20", "mA", 0.02)]),
            ("frequency", "Hz", [("2.5", "kHz", 2500), ("1.5", "MHz", 1500000)]),
            ("pressure", "Pa", [("1", "MPa", 1000000), ("2", "bar", 200000)]),
            ("mass", "kg", [("500", "g", 0.5)]),
            ("force", "N", [("3", "kN", 3000)]),
            ("resistance", "Ω", [("10", "kΩ", 10000), ("1", "MΩ", 1000000)]),
            ("volume", "L", [("500", "mL", 0.5), ("1000", "cc", 1)]),
            ("torque", "N·m", [("2", "Nm", 2)]),
            ("speed", "m/s", [("36", "km/h", 10)]),
            ("flow", "L/min", [("3", "m³/h", 50)]),
            ("rotation", "rpm", [("3,000", "rpm", 3000)]),
        ]:
            for n, s, x in values:
                with self.subTest(unit=s):
                    self.assertEqual(spec(n + s, s, kind), dict(value=x, unit=target))

    def test_ranges(self):
        for value, unit, kind, a, z in [
            ("-10~60°C", "°C", "temperature", -10, 60),
            ("1~50mm", "mm", "length", 1, 50),
            ("0.1~0.5A", "A", "current", 0.1, 0.5),
            ("1.71V~1.995V", "V", "voltage", 1.71, 1.995),
        ]:
            self.assertEqual(
                spec(value, unit, kind), dict(min=a, max=z, unit=unit, inclusive=[None, None])
            )
        self.assertEqual(
            spec("10±0.5mm", "mm", "length"),
            dict(base=10, tol_kind="absolute", tol_value=0.5, unit="mm"),
        )
        self.assertEqual(
            spec("≤10MPa", "MPa", "pressure"), dict(op="<=", value=10000000, unit="Pa")
        )
        self.assertEqual(spec("≥1.5kΩ", "kΩ", "resistance"), dict(op=">=", value=1500, unit="Ω"))
        self.assertNotEqual(*[spec("1A", "A", "current", condition=t) for t in ("10°C", "20°C")])

    def test_offset(self):
        self.assertEqual(spec("50℃ (Max.)", "℃", "temperature"), dict(unit="°C", value=50, op="<="))
        self.assertEqual(spec("-10°C", "°C", "temperature")["value"], -10)
        self.assertEqual(spec("6500K", "K", "temperature")["value"], 6226.85)
        self.assertEqual(spec("10K", "K", "temperature_delta")["value"], 10)
        self.assertEqual(spec("32°F", "°F", "temperature")["value"], 0)
        self.assertEqual(spec("273.15±1K", "K", "temperature")["tol_value"], 1)
        self.assertNotEqual(spec("1hp", "hp", "power"), spec("1PS", "PS", "power"))
        self.assertEqual(
            spec("10K", "K", "resistance", "kΩ", basis="contextual", proof=True)["value"], 10000
        )

    def test_rejections(self):
        for raw, s, c, quantity in [
            ("1kW", "kW", "K", "temperature"),
            ("3kn", "kn", "kN", "force"),
            ("1MV", "MV", "mV", "voltage"),
            ("1MA", "MA", "mA", "current"),
            ("10K", "K", "kΩ", "resistance"),
            ("3.2파이", "파이", "mm", "length"),
            ("3마력", "마력", "hp", "power"),
            ("600bpm", "bpm", "rpm", "rotation"),
            ("50cst", "cst", "s", "time"),
            ("IP65", "", "", "number"),
            ("ISO VG 46", "", "", "number"),
            ("1nm", "nm", "Nm", "torque"),
            ("1m", "m", "m", "area"),
            ("1m²", "m²", "m²", "volume"),
            ("1Wh", "Wh", "W", "power"),
            ("1HZ", "HZ", "Hz", "frequency"),
            ("X-200", "", "", "number"),
            ("±100mm", "mm", "mm", "length"),
            ("AC110V 50/60Hz", "V", "V", "voltage"),
            ("1mV", "V", "V", "voltage"),
            ("5~1A", "A", "A", "current"),
            ("1mm", "cm", "cm", "length"),
            ("0,12kg", "kg", "kg", "mass"),
        ]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                spec(raw, s, quantity, c)


class Scope(unittest.TestCase):
    def setUp(self):
        self.s = dict(
            block=None,
            protected_roles=[],
            sources={
                str(i): dict(kind="td", text=t, locator={}, cell=["T", r, c, 1, 1])
                for i, (t, r, c) in enumerate(
                    [
                        ("AX-1", 2, 1),
                        ("Current", 1, 2),
                        ("20", 2, 2),
                        ("mA", 1, 2),
                        ("A", 1, 2),
                        ("mA", 3, 3),
                    ]
                )
            },
        )
        self.sale = dict(claim("s", "sale", [q("0", "AX-1", "model")]), unit=None)
        self.spec = dict(
            claim(
                "p",
                "spec",
                [
                    q("1", "Current", "spec_name"),
                    q("2", "20", "raw_value"),
                    q("3", "mA", "raw_unit"),
                ],
            ),
            unit=dict(
                spec_kind="quantity",
                canonical_unit="mA",
                quantity_kind="current",
                unit_basis="explicit",
                expression_kind="scalar",
            ),
        )

    def judge(self, status="verified"):
        def review(xs):
            rs = verify(xs)
            rs[0]["unit"] = None
            if len(rs) > 1:
                rs[1]["unit"] = dict(
                    spec_kind="quantity",
                    verified_unit="mA",
                    verified_quantity="current",
                    unit_status=status,
                    expression_preserved=True,
                )
            return rs

        return b.v.resolve(
            b.assess(self.s, list(self.s["sources"]), [self.sale, self.spec], review)
        )[-1]

    def test_scope(self):
        self.assertEqual(self.judge()["status"], "confirmed")
        for status in ("raw_only", "ambiguous", "invalid"):
            self.assertEqual(self.judge(status)["status"], "held")
        self.spec["facts"][-1]["loc"] = "5"
        self.assertEqual(self.judge()["reason"], "wrong_cell")

    def test_header(self):
        self.spec["evidence"].append(q("4", "A"))
        self.assertEqual(self.judge()["reason"], "header_conflict")

    def test_model(self):
        self.s["sources"]["0"]["cell"][1] = 3
        self.assertEqual(self.judge()["reason"], "wrong_model_cell")

    def test_absent(self):
        self.spec["facts"][1]["verbatim_excerpt"] = "30"
        self.assertEqual(self.judge()["reason"], "absent_quote")

    def test_protection(self):
        self.s["block"] = "deleted"
        with self.assertRaises(ValueError):
            self.judge()

    def test_quota(self):
        counts = dict(a=20, b=0, c=2000, d=900)
        q = b.allocate(counts)
        self.assertEqual(q, b.allocate(dict(reversed(list(counts.items())))))
        self.assertEqual((sum(q.values()), q["a"], q["b"]), (2000, 20, 0))


def response(req, key):
    stage = "claims" in json.loads(json.loads(req)["input"])
    data = {"reviews" if stage else "candidates": []}
    return "received", dict(
        model=b.llm.MODEL,
        status="completed",
        usage=dict(input_tokens=500, output_tokens=20),
        output=[dict(content=[dict(type="output_text", text=json.dumps(data))])],
    )


class Parallel(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "journal.jsonl"
        self.l = b.Ledger(self.path, True, 16)
        for p in (
            patch.object(b.llm, "credentials", return_value="mock"),
            patch.object(b.llm, "send", side_effect=response),
            patch.object(b.time, "sleep", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def ask(self, n=0, stage=1):
        req = b.pack(dict(n=n, input=b.pack({"claims": []} if stage == 2 else {}))).encode()
        return self.l.invoke(req, str(n), stage, 0, "pilot")

    def test_interrupt_resume(self):
        self.ask()
        self.l = b.Ledger(self.path, True)
        self.ask()
        self.ask(stage=2)
        self.assertEqual(b.llm.send.call_count, 2)
        with b.offline():
            self.l = b.Ledger(self.path, False)
            self.assertEqual(self.ask(stage=2), [])
            with self.assertRaises(ValueError):
                self.ask(2)
            with self.assertRaises(AssertionError):
                b.llm.credentials()
            with self.assertRaises(AssertionError):
                b.llm.send(b"", None)

    def test_unknown(self):
        b.llm.send.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.ask()
        self.l = b.Ledger(self.path, True)
        self.assertIsNone(self.ask())
        self.assertEqual(b.llm.send.call_count, 1)
        self.assertEqual(self.l.cost, b.nano(20000, b.OUTPUTS[0]))
        self.assertEqual(self.l.summary()["statuses"], {"unknown": 1})

    def test_partial(self):
        self.ask()
        with self.path.open("ab") as f:
            f.write(b'{"broken"')
        self.l = b.Ledger(self.path, True)
        self.ask()
        self.assertEqual(b.llm.send.call_count, 1)
        self.path.write_bytes(self.path.read_bytes().replace(b'"pilot"', b'"other"'))
        with self.assertRaises(ValueError):
            b.Ledger(self.path, True)

    def test_429(self):
        b.llm.send.side_effect = [("http_429", {}), response(b'{"input":"{}"}', None)]
        self.ask()
        self.assertEqual(self.l.limit, 8)
        self.assertEqual(self.l.summary()["retries"], 1)
        self.assertGreater(self.l.cost, self.l.settled)

    def test_retry_limit(self):
        b.llm.send.side_effect = lambda *_: ("http_503", {})
        self.ask()
        self.assertEqual(len(self.l.attempts), 3)

    def test_truncation(self):
        req = b.pack(dict(input="{}", max_output_tokens=5400)).encode()
        extended = b.pack(dict(input="{}", max_output_tokens=10800)).encode()
        b.llm.send.side_effect = [
            (
                "received",
                dict(
                    model=b.llm.MODEL,
                    status="incomplete",
                    usage=dict(input_tokens=500, output_tokens=5400),
                ),
            ),
            response(req, None),
        ]
        for live in (True, False):
            ledger = b.Ledger(self.path, live)
            self.assertIsNone(ledger.invoke(req, "x", 1, 0, "main"))
            self.assertEqual(ledger.invoke(extended, "x", 1, 0, "main", extended=True), [])
            self.assertEqual(ledger.attempts[-1]["reserve"], b.nano(20000, 10800))
        self.assertEqual(b.llm.send.call_count, 2)

    def test_review_only_holds(self):
        d = dict(status="confirmed", candidate=dict(kind="spec"))
        row = dict(listing="x", decisions=[d])
        b.apply_holds(row, {b.digest(d): dict(listing="x", reason="compound")})
        self.assertEqual(d["status"], "held")
        self.assertFalse(b.apply_holds(row, {}))

    def test_timeout(self):
        b.llm.send.side_effect = lambda *_: ("TimeoutError", {})
        self.ask()
        self.ask()
        self.assertEqual(len(self.l.attempts), 1)
        self.assertGreater(self.l.cost, 0)

    def test_concurrent(self):
        def slow(*args):
            sleep(0.02)
            return response(*args)

        b.llm.send.side_effect = slow
        with patch.object(b, "LIMIT", 28), ThreadPoolExecutor(16) as pool:
            list(pool.map(self.ask, range(64)))
        restored = b.Ledger(self.path, False)
        self.assertEqual(len(restored.attempts), 28)
        self.assertEqual(self.l.cost, restored.cost)
        self.assertLessEqual(self.l.peak, 16)

    def test_cost(self):
        b.llm.send.side_effect = lambda *_: ("TimeoutError", {})
        with (
            patch.object(b, "CAP", b.nano(20000, b.OUTPUTS[0]) * 4),
            ThreadPoolExecutor(16) as pool,
        ):
            list(pool.map(self.ask, range(32)))
            self.assertEqual(self.l.cost, b.CAP)
            self.assertEqual(b.llm.send.call_count, 4)

    def test_order(self):
        with ThreadPoolExecutor(10) as pool:
            list(pool.map(self.ask, reversed(range(20))))
        self.l = b.Ledger(self.path, False)
        self.assertEqual([self.ask(k) for k in range(20)], [[]] * 20)

    def test_duplicate(self):
        with ThreadPoolExecutor(16) as pool:
            list(pool.map(self.ask, [1] * 16))
        self.assertEqual(b.llm.send.call_count, 1)


class Contracts(unittest.TestCase):
    def test_two_units(self):
        s = dict(
            sources={
                "1": dict(kind="detail", text="AX", locator={}),
                "2": dict(kind="detail", text="V1: 1.71V~1.995V", locator={}),
            }
        )
        p = claim(
            "p",
            "spec",
            [
                q("2", "V1", "spec_name"),
                q("2", "1.71V~1.995V", "raw_value"),
                q("2", "V", "raw_unit"),
            ],
        )
        parents = {"s": claim("s", "sale", [q("1", "AX", "model")])}
        refs = b.grounding(s, ["1", "2"], p, parents)
        self.assertEqual([x["start"] for x in refs if x.get("field") == "raw_unit"], [8, 15])

    @archive_only
    def test_legacy_all(self):
        old = b.v.read(b.v.OUT)
        count = 0
        for ds in old["decisions"].values():
            for d in ds:
                if d["status"] != "confirmed" or d["candidate"]["kind"] != "spec":
                    continue
                count += 1
                p = d["normalization"]["product_spec"]
                f = b.v.fields(d["candidate"])
                code = p["spec_data"].get("unit")
                if p["spec_type"] == "text":
                    result = u.normalize(
                        dict(raw_value=f["raw_value"], raw_name=f["spec_name"], kind="text")
                    )
                else:
                    unit = f.setdefault("raw_unit", code)
                    result = u.convert(
                        f,
                        unit,
                        {"mm": "length", "W": "power", "V": "voltage", None: "number"}[code],
                    )
                self.assertEqual(p, result["product_spec"])
        self.assertEqual(count, 14)

    @archive_only
    def test_packet_order(self):
        old = b.v.read(b.v.OUT)
        keys = list(old["samples"])
        m = dict(
            pilot_start=old["started_at"],
            pilot_end=old["finished_at"],
            pilot=keys,
            selection_sha256="0" * 64,
        )

        def packets(seq):
            by_key = {
                k: b.packet(
                    m,
                    old["samples"][k],
                    dict(listing=k, group="pilot", decisions=old["decisions"][k]),
                )
                for k in seq
            }
            return b.digest([by_key[k] for k in keys])

        self.assertEqual(packets(keys), packets(reversed(keys)))

    def test_compound_and_grade(self):
        c = dict(
            unit=dict(
                spec_kind="classification",
                canonical_unit=None,
                quantity_kind=None,
                unit_basis="none",
            ),
            facts=[q("1", "분류", "spec_name"), q("1", "IP65", "raw_value")],
        )
        r = dict(
            unit=dict(
                spec_kind="classification",
                verified_unit=None,
                verified_quantity=None,
                expression_preserved=True,
                unit_status="raw_only",
            )
        )
        self.assertEqual(b.specification(c, r)["product_spec"]["spec_data"], {"value": "IP65"})
        for raw in ("600bpm", "50cst", "1MPa"):
            c["facts"][1]["verbatim_excerpt"] = raw
            with self.assertRaises(ValueError):
                b.specification(c, r)
