import json
import sqlite3
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pipeline import run_continuous as p
from pipeline.archive_profile import archive_only


class EntityIntegration(unittest.TestCase):
    def options(self, *flags):
        with patch("sys.argv", ["pipeline", "--pilot20", *flags]):
            return p.options()

    def test_opt_in(self):
        self.assertFalse(self.options().resolve_entities)
        self.assertFalse(self.options().offline_verify)
        self.assertTrue(self.options("--resolve-entities").offline_verify)
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            self.options("--vendor-alias-file", "unused.json")

    def test_reviewed_aliases_and_registration_conflict(self):
        with TemporaryDirectory() as folder:
            file = Path(folder) / "aliases.json"
            file.write_text('{"미쓰도요": "Mitutoyo Inc."}', encoding="utf8")
            args = self.options("--resolve-entities", "--vendor-alias-file", str(file))
        vendors = [
            dict(id=i, name=n, reg=None)
            for i, n in enumerate(("㈜미쓰도요", "MITUTOYO", "미쓰도요"), 1)
        ]
        items = [dict(id=i, model="AB-123", config=None, roles=[("brand", i)]) for i in (1, 2)]
        p.er.resolve(vendors, items, self.options("--resolve-entities").aliases)
        self.assertEqual([v["master"] for v in vendors], [1, 2, 1])
        self.assertEqual([i["master"] for i in items], [1, 2])
        p.er.resolve(vendors, items, args.aliases)
        self.assertEqual([v["master"] for v in vendors], [1, 1, 1])
        self.assertEqual([i["master"] for i in items], [1, 1])
        vendors[0]["reg"], vendors[1]["reg"] = "111", "222"
        review = p.er.resolve(vendors, items, args.aliases)
        self.assertEqual(review["vendor"][0]["reason"], "registration_conflict")
        self.assertEqual([v["master"] for v in vendors], [1, 2, 3])
        self.assertEqual([i["master"] for i in items], [1, 2])

    def test_unsafe_aliases(self):
        with TemporaryDirectory() as folder:
            file = Path(folder) / "aliases.json"
            for data in (
                "[]",
                '{"미쓰도요": 1}',
                '{"삼성":"Mitutoyo"}',
                '{"Mitutoyo":"motor"}',
                '{"Venfit":"Other","Ven-fit":"Third"}',
                '{"Venfit":"Other","Venfit":"Third"}',
                '{"Venfit":"Other","Other":"Third"}',
                '{"Venfit":"Other","Other":"Venfit"}',
            ):
                with self.subTest(data=data), self.assertRaises(ValueError):
                    file.write_text(data, encoding="utf8")
                    self.options("--resolve-entities", "--vendor-alias-file", str(file))

    def test_empty_vendors(self):
        self.assertEqual(p.er.summarize([])["after"], 0)

    def test_phase6_to_separate_er_output(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(p, "ROOT", Path(folder)),
            patch.object(p, "continuous", return_value={}),
            patch.object(p, "protected", return_value={}),
            patch.object(p, "packets", return_value=[{}]),
            patch.object(p, "database") as load,
            patch.object(p.er, "build") as build,
        ):
            flags = ["pipeline", "--input", "input.jsonl", "--escalation-model", "gpt-6.1-test"]
            load.return_value = {"dump_sha256": "abc"}
            build.return_value = {"vendor": {"after": 1}, "product": {"after": 1}}
            with patch("sys.argv", flags):
                p.main()
            build.assert_not_called()
            with patch("sys.argv", flags + ["--resolve-entities"]):
                p.main()
            seed = load.call_args.args[1]
            build.assert_called_once_with(
                seed,
                p.ROOT / "outputs/continuous_er" / p.er.SQL.name,
                aliases=None,
                env=p.node_env(),
                expected_sha256="abc",
            )
            self.assertTrue((p.ROOT / "validation/continuous_er/results.json").is_file())
            load.side_effect = ValueError("failed import")
            with (
                patch("sys.argv", flags + ["--resolve-entities"]),
                self.assertRaisesRegex(ValueError, "failed import"),
            ):
                p.main()
            build.assert_called_once()


class Continuous(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(
            offline_verify=False,
            escalation_model="gpt-6.1-test",
            cross_check=True,
            pilot20=False,
            rates=[1000, 5000, 50],
            max_calls=4,
            max_usd=Decimal(2),
        )
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        with patch.object(p, "protected", return_value={}):
            self.ledger = p.Ledger(self.db, self.args)
        self.req = dict(
            input="sample", max_output_tokens=100, text={"format": {"schema": p.batch.EXTRACT}}
        )
        self.frame = dict(
            listing="mall:1",
            id=7,
            flags=dict(drawing=False, shared=False),
            anchors=[["0", "AA", "product", None]],
        )
        self.c = dict(
            id="a",
            row="Length",
            column="AA",
            parent="0",
            model="AA",
            spec_name="Length",
            raw_value="25",
            raw_unit="mm",
            component="",
            condition="",
            quantity="length",
        )
        self.r = dict(self.c, scope="product", verdict="confirm", reason="table")
        self.cell = dict(
            candidate=self.c, prior_review=self.r, index=0, first="h", baseline="confirmed"
        )

    @archive_only
    def test_structured_prompt_and_missing_stock_hold(self):
        h = "a" * 64
        s = dict(
            source=dict(
                mall="komachine",
                listing_id="7",
                listing="komachine:7",
                sha256=h,
                url="https://example.org/7",
                revision=h,
            ),
            restored=True,
            block=None,
            capture={h: "date"},
            protected_roles=[],
            sources={
                str(i): dict(kind="stock_entry", text=f"AX-{i}", locator=dict(path=str(i)))
                for i in range(1, 19)
            },
        )
        self.ledger.request = Mock(return_value=([], "mock"))
        result = p.body(self.ledger, s)
        self.assertEqual(result["holds"]["missing_models"], 18)
        wire = self.ledger.request.call_args.args[0]
        self.assertNotIn(p.v.LEGACY_LIMIT, wire["instructions"])
        self.assertIn("AX-18", wire["input"])
        self.assertEqual(p.batch.contract(legacy=True), p.v.read(p.batch.MAN)["contract"])

    @archive_only
    def test_replay_actual_truncated_responses(self):
        key = "komachine:139014"
        sample = p.batch.fetch(p.batch.INPUT, p.references()[key])
        responses = {}
        with (p.m.BASE / "requests.jsonl").open(encoding="utf8") as stream:
            for record in map(json.loads, stream):
                attempt = record["attempt"]
                if record.get("listing") == key:
                    responses[attempt] = None
                elif attempt in responses and "rows" in record:
                    responses[attempt] = record["rows"]
        self.ledger.request = Mock(side_effect=[(rows, "cached") for rows in responses.values()])
        with patch.object(p, "complete_company", return_value={}):
            result = p.body(self.ledger, sample)
        items = result["row"]["items"]
        self.assertEqual(
            [i["raw_model_name"] for i in items],
            [sample["sources"][str(j)]["text"] for j in range(1, 19)],
        )
        self.assertEqual([len(i["specs"]) for i in items], [15] * 18)
        self.assertNotIn("missing_models", result["holds"])

    def test_routes(self):
        for reason in (
            "source_blocked",
            "non_spec",
            "drawing",
            "existing_duplicate",
            "review_reject",
            "component",
            "http_429",
            "unknown",
        ):
            self.assertFalse(p.route(reason, True))
        for reason in (
            "review_hold",
            "model_scope",
            "reread_mismatch",
            "invalid_json",
            "output_limit",
        ):
            self.assertTrue(p.route(reason))
        self.assertFalse(p.route("confirmed"))
        self.assertTrue(p.route("confirmed", True))

    @patch.object(p, "reread", side_effect=AssertionError)
    def test_hard_exclusions_before_recovery(self, reread):
        self.cell["baseline"] = "review_hold"
        for name, prior, reason in [
            ("용도", [], "non_spec"),
            ("Length", [("0", dict(spec_name="Length"))], "existing_duplicate"),
            ("Drawing", [], "drawing"),
        ]:
            self.c["spec_name"] = name
            d = p.check_cell(self.ledger, self.frame, prior, self.cell)
            self.assertEqual(d["reason"], reason)
        reread.assert_not_called()

    def test_source_blocked(self):
        with self.assertRaisesRegex(ValueError, "source_blocked"):
            p.body(self.ledger, dict(block=True, restored=True))

    def test_cross_hold_and_unit(self):
        with patch.object(p, "reread", return_value=({"a": dict(self.r, condition="±3mm")}, "h")):
            d = p.check_cell(self.ledger, self.frame, [], self.cell)
            self.assertEqual(d["reason"], "reread_mismatch")
        self.c.update(raw_value="928", raw_unit="cc", quantity="volume", spec_name="Oil Capacity")
        reason, norm = p.gate(self.frame, self.c, dict(self.r, **self.c))
        self.assertEqual(reason, "confirmed")
        self.assertEqual(norm["product_spec"]["spec_data"], dict(value=0.928, unit="L"))

    def test_model_not_rescued_by_matching_number(self):
        self.frame["anchors"].append(["1", "BB", "product", None])
        self.c["column"] = "BB"
        self.assertEqual(p.gate(self.frame, self.c, self.r)[0], "model_scope")

    def test_tolerance_and_bilingual(self):
        def decision(label, index):
            c = dict(self.c, spec_name=label)
            _, norm = p.gate(self.frame, c, dict(self.r, **c))
            return dict(
                candidate=c,
                normalization=norm,
                review=self.r,
                status="confirmed",
                frame="x",
                index=index,
            )

        a, b = decision("길이", 0), decision("길이(Length)", 1)
        p.vision.refine([a, b])
        self.assertEqual(b["reason"], "bilingual_duplicate")
        b["candidate"].update(column="LIMIT", raw_value="±3mm")
        p.vision.refine([a, b])
        self.assertEqual(a["reason"], "missing_condition")

    def test_checkpoint_resume_and_identity(self):
        calls = Mock(return_value={"ok": True})
        for key, image in [
            (("a", "h", "u"), "i"),
            (("a", "h", "u"), "i"),
            (("a", "h", "v"), "i"),
            (("a", "h", "u"), "j"),
        ]:
            self.ledger.checkpoint(key, image, calls)
        self.assertEqual(calls.call_count, 3)
        self.args.offline_verify = True
        with self.assertRaisesRegex(ValueError, "missing checkpoint"):
            self.ledger.checkpoint(("b", "h", "u"), "i", calls)

    def test_limit_before_credentials_even_on_resume(self):
        with patch.object(p.v.llm, "credentials", side_effect=AssertionError):
            for calls, usd in [(0, 2), (1, 0)]:
                self.args.max_calls, self.args.max_usd = calls, Decimal(usd)
                with self.assertRaisesRegex(ValueError, "budget_limit"):
                    p.Ledger(self.db, self.args).request(self.req, "test")

    def test_output_limit_json_recovery_and_offline(self):
        def send(wire, key):
            req = json.loads(wire)
            self.assertIs(req["store"], False)
            res = dict(
                model=req["model"], status="completed", usage=dict(input_tokens=20, output_tokens=7)
            )
            if req["model"] == p.m.MODEL and req["input"] == "limit":
                res.update(status="incomplete", incomplete_details=dict(reason="max_output_tokens"))
            else:
                text = "{" if req["model"] == p.m.MODEL else '{"candidates":[]}'
                res.update(output=[dict(content=[dict(type="output_text", text=text)])])
            return "received", res

        with (
            patch.object(p.v.llm, "credentials", return_value="fake"),
            patch.object(p.v.llm, "send", send),
        ):
            for value in ("limit", "json"):
                self.ledger.request(dict(self.req, input=value), "test")
        self.assertEqual(self.ledger.total, 4)
        self.args.offline_verify = True
        with patch.object(p.v.llm, "credentials", side_effect=AssertionError):
            replay = p.Ledger(self.db, self.args)
            for value in ("limit", "json"):
                self.assertEqual(replay.request(dict(self.req, input=value), "test")[0], [])
            self.assertEqual(replay.new, 0)

    @archive_only
    def test_real_body_contract_and_absent_quote(self):
        with p.batch.INPUT.open(encoding="utf8") as stream:
            s = json.loads(next(stream))
        s["sources"]["1"]["text"] = "XYZ-100"
        quote = dict(loc="1", verbatim_excerpt="XYZ-100")
        c = dict(
            id="x",
            kind="sale",
            parent=None,
            role="product",
            configuration="base",
            facts=[dict(quote, field="model")],
            evidence=[dict(quote, use="support")],
            status="propose",
            reason="ok",
            uncertainties=[],
            unit=None,
        )
        r = dict(
            id="x", verdict="confirm", reason="ok", citations=c["evidence"], issues=[], unit=None
        )
        ledger = Mock(config=self.ledger.config)
        ledger.request.side_effect = [
            ([c], "a"),
            ([dict(r, verdict="hold")], "b"),
            ([r], "c"),
            ([c], "d"),
        ]
        row = p.body(ledger, s)["row"]
        self.assertEqual(row["items"][0]["raw_model_name"], "XYZ-100")
        self.assertTrue(ledger.request.call_args.args[-1])
        s["sources"]["1"]["text"] = "XYZ-200"
        self.assertIsNone(p.body(ledger, s)["row"])

    @archive_only
    def test_local_image_filter(self):
        row = dict(source=dict(listing="mall:1", sha256="a", url="url", revision="r"), items=[])
        obs = dict(
            kind="IMG",
            id=1,
            uid="1",
            path="p",
            sha256="s",
            flags=dict(drawing=False),
            observation=dict(
                frame_count=1, frames=[dict(frame=1, size=[4, 4], table_candidate=True)]
            ),
        )
        group = dict(
            version=dict(document_revision="r"),
            observations=[
                dict(obs, flags=dict(drawing=True)),
                dict(obs, observation=dict(frame_count=1, frames=[dict(table_candidate=False)])),
                obs,
                obs,
            ],
        )
        with patch.object(p.m.bridge, "load_media", return_value=[group]):
            self.assertEqual(len(list(p.frames(row))), 1)
            group["version"]["document_revision"] = "other"
            self.assertEqual(list(p.frames(row)), [])

    @archive_only
    def test_fresh_version_through_media_and_resume(self):
        import io

        with p.batch.INPUT.open(encoding="utf8") as stream:
            s = json.loads(next(stream))
        s["sources"]["1"]["text"] = "AA"
        s["source"]["sha256"] = "a" * 64
        s["capture"].update({"a" * 64: p.v.now(), "b" * 64: p.v.now()})
        quote = dict(loc="1", verbatim_excerpt="AA")
        sale = dict(
            id="x",
            kind="sale",
            parent=None,
            role="product",
            configuration="base",
            facts=[dict(quote, field="model")],
            evidence=[dict(quote, use="support")],
            status="propose",
            reason="ok",
            uncertainties=[],
            unit=None,
        )
        review = dict(
            id="x", verdict="confirm", reason="ok", citations=sale["evidence"], issues=[], unit=None
        )
        source = Mock()
        source.open.side_effect = lambda **kwargs: io.StringIO(p.pack(s))
        f = dict(self.frame, uid="obs", sha256="b" * 64, frame=1, listing=s["source"]["listing"])
        self.ledger.finished = p.v.now()
        req = Mock(side_effect=[([sale], "a"), ([review], "b"), ([self.c], "c")])
        self.ledger.request = req
        with (
            patch.object(p, "frames", return_value=[f]),
            patch.object(p.vision, "request", return_value={}),
            patch.object(p, "reread", side_effect=[({"a": self.r}, "d"), ({"a": self.r}, "e")]),
        ):
            for _ in range(2):
                out = p.continuous(self.ledger, source)
                rows = p.packets(out, self.ledger, "continuous")
                (spec,) = rows[0]["items"][0]["specs"]
                self.assertEqual(spec["product_spec"]["spec_data"], dict(unit="mm", value=25))
                self.assertTrue(p.v.prior.old.preflight(rows)["input_sha256"])
        self.assertEqual(req.call_count, 3)
