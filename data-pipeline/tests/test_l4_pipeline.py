"""Run from the handoff root with python -B -m tests.test_l4_pipeline [--live]."""

import json
import sys
import unittest
from copy import deepcopy
from unittest.mock import patch

from l2.engine import pack
from l4.context import media_context, p5, prepare, read_packets, restore
from l4.pipeline import llm, phase6, preflight, verify
from media_l1.import_existing import PROJECT
from pipeline.archive_profile import archive_only

RESULT = PROJECT / "validation/l4/l4_results.json"
REPORT = {}
RUN = dict(
    stage="L4",
    manifest_uri="s3://synthetic/l4/manifest.json",
    started_at="2026-12-24T01:00:00Z",
    finished_at="2026-12-24T01:01:00Z",
)


def synthetic(
    *,
    held=False,
    conflict=False,
    other=False,
    media_model=None,
    second_item=False,
    shared_title=True,
):
    # Same daara template, explicitly synthetic registration, title and typed rows.
    from parsers.l1_parser import parse_l1

    sample = json.loads((PROJECT / "fixtures/l1/daara_sample.json").read_bytes())
    sample["documents"][0]["data"] = sample["documents"][0]["data"].replace("AX / BX", "TV500")
    row = parse_l1(PROJECT / "mappings/daara.yaml", **sample)
    row["relations"][1].update(status="held", hold_id="brand-review")
    row["holds"].append(
        dict(
            hold_id="brand-review",
            target_ref="r1",
            scope="brand_raw",
            evidence_refs=["e5", "e6"],
            conflict_refs=[],
            reason="key_conflict",
        )
    )
    v = dict(
        listing=sample["listing_id"],
        url="https://example.org/701",
        path="fixtures/l1/daara_sample.json",
    )
    v.update(revision="a" * 64, sha256="b" * 64)
    row["evidence"][9]["raw_value"] = "TV500"
    row["listing_items"] = [
        dict(
            source_item_key="TV500",
            listing_id=v["listing"],
            registration_refs=["e4"],
            listing_item_id="synthetic",
        )
    ]
    if held:
        row["relations"][0].update(status="held", hold_id="h0")
        row["holds"].append(
            dict(
                hold_id="h0",
                target_ref="r0",
                scope="model_raw",
                evidence_refs=["e4"],
                conflict_refs=["e9" if shared_title else "e3"],
                reason="key_conflict",
            )
        )
    if second_item:
        row["evidence"].append(
            dict(
                row["evidence"][4],
                evidence_id="alt",
                raw_value="ALT",
                locator=dict(kind="dom", path="/tr[20]/td", parent_ref="/tr[20]"),
            )
        )
        row["listing_items"].append(
            dict(
                source_item_key="ALT",
                listing_id=v["listing"],
                registration_refs=["alt"],
                listing_item_id="synthetic-alt",
            )
        )
    pairs = [
        ("길이", "10m"),
        ("범위", "10~50mm"),
        ("최소", ">3V"),
        ("공차", "10±2mm"),
        ("치수", "10x20mm"),
        ("재질", "금속"),
    ]
    if conflict:
        pairs.append(("길이", "11m"))
    for i, (name, value) in enumerate(pairs):
        cid = "s" + str(i)
        for role, raw in (
            ("spec_name", name),
            ("value", value),
            ("applies", "OTHER" if other and not i else "TV500"),
        ):
            row["evidence"].append(
                dict(
                    row["evidence"][4],
                    evidence_id=cid + role,
                    rule_id=role,
                    raw_value=raw,
                    locator=dict(kind="json", path="/" + cid + "/" + role, parent_ref="/" + cid),
                )
            )
        row["spec_context"].append(
            dict(
                context_id=cid,
                kind="spec",
                scope_ref=v["listing"],
                label_refs=[cid + "spec_name"],
                value_refs=[cid + "value"],
                model_cell_refs=[cid + "applies"],
            )
        )
    packet = p5.assemble(v, row, "stored", [], None, None)
    # Explicit text fixture exercises Phase 5's separate text branch.
    field = p5.body_field(row, row["spec_context"][5], version=v["revision"])
    field["kind"] = "text"
    i = next(i for i, o in enumerate(packet["observations"]) if o["observation_id"] == "body:s5")
    packet["observations"][i] = p5.observation("body:s5", "body", field)
    if not media_model:
        return prepare(packet, row)
    row["evidence"].append(
        dict(
            row["evidence"][4],
            evidence_id="img",
            rule_id="image_url",
            raw_value="memory:image",
            locator=dict(kind="json", path="/img", parent_ref="/"),
        )
    )
    cells = [
        [i // 2 + 1, i % 2 + 1, 1, 1, [i, i, i + 1, i + 1], text, []]
        for i, text in enumerate(["Model", "검출거리", media_model, "10m"])
    ]
    table = dict(
        id="T", frame=1, cells=cells, model_headers=[1], model_rows=[3], status="복원 성공"
    )
    unit = dict(
        id="U1",
        state="완료",
        risks=[],
        page=None,
        hash="c" * 64,
        kind="IMG",
        path="memory:image",
        coordinate="px",
    )
    obs = dict(unit=unit, tables=[dict(table=table, scope={})])
    sample = dict(
        observations={"U1": obs},
        snapshot="mock",
        version="mock",
        edges={"U1": dict(refs=["F"])},
        classes={"U1": dict(classification="재사용 가능")},
    )
    packet.update(
        media_units=[dict(uid="U1", refs=["F"], hash=unit["hash"], page=None)],
        media_snapshot=dict(snapshot="mock", analysis_version="mock"),
    )
    packet["observations"].append(
        p5.observation("T:3", "image", p5.media_field(sample, "U1", "T", label=1, value=3))
    )
    from l2.engine import Engine

    candidate = dict(
        listing=v["listing"],
        url=v["url"],
        document_revision=v["revision"],
        sha256=v["sha256"],
        input_revision=Engine(row, v["revision"]).scope.revision,
    )
    link = dict(
        listing=v["listing"],
        observation=obs,
        parent_sha256=v["sha256"],
        sha256=unit["hash"],
        ref="F",
        analysis_version="mock",
        snapshot="mock",
        url="memory:image",
        frames="[1]",
        candidates=[candidate],
    )
    return prepare(packet, row, [link])


def output(c, result):
    return phase6(
        c,
        result,
        RUN,
        "synthetic-v1",
        {"b" * 64: dict(s3_uri="s3://synthetic/l4/page", captured_at="2026-12-23T02:00:00Z")},
    )


def change(c, oid=None, **changes):
    response = json.loads(llm.mock(c.prompt))
    d = next(r for r in response["decisions"] if r["observation_id"] == oid)
    d.update(changes)
    return verify(c, lambda _: pack(response))


def decision(result, oid=None):
    return next(r for r in result["decisions"] if r["observation_id"] == oid)


class Checks(unittest.TestCase):
    def test_positive_and_contract(self):
        c = synthetic()
        r = verify(c)
        a = output(c, r)
        self.assertEqual(r["counts"], {"confirmed": 8, "held": 1})
        self.assertEqual(pack(r), pack(verify(c)))
        self.assertEqual(pack(a), pack(output(c, verify(c))))
        self.assertIsNone(phase6(c, r))
        item = a["items"][0]
        self.assertEqual(len(item["suppliers"]), 1)
        self.assertEqual(
            {s["product_spec"]["spec_type"] for s in item["specs"]},
            set("numeric range bound tolerance dimension text".split()),
        )
        ok = preflight([a])
        self.assertTrue(ok["validated"])
        self.assertEqual(
            preflight([a], dict(manifest_uri=RUN["manifest_uri"], input_sha256=ok["input_sha256"])),
            ok,
        )
        for bad in ("decision", "observation_id", "evidence_ref", "unresolved", "manifest"):
            b = deepcopy(a)
            manifest = None
            if bad == "manifest":
                manifest = dict(manifest_uri=RUN["manifest_uri"], input_sha256="0" * 64)
            elif bad == "unresolved":
                b["validation"]["unresolved_holds"] = ["h"]
            else:
                b["items"][0]["specs"][0][bad] = "held"
            with self.assertRaisesRegex(ValueError, "Phase 6 rejected"):
                preflight([b], manifest)
        REPORT["synthetic"] = dict(
            status="synthetic_only",
            changes="title, registration, typed rows, hashes, run, S3, capture, graph",
            result=r,
            example=a,
            repeat_identical=True,
        )
        REPORT["phase6"] = dict(ok, negative_checks=5, sql_executed=False)

    def test_bad_proposals(self):
        c = synthetic()
        for field, value, reason in [
            ("role", "compatible", "non_product_role"),
            ("role", "component", "non_product_role"),
            ("configuration", "option", "option_unverified"),
            ("model_ref", "OTHER", "wrong_model"),
            ("evidence_ids", ["nonexistent"], "foreign_evidence"),
            ("evidence_ids", [], "missing_evidence"),
            ("conflict_ids", ["e9"], "conflicting_evidence"),
        ]:
            r = change(c, **{field: value})
            self.assertIn(reason, decision(r)["reasons"])
            self.assertIsNone(output(c, r))
        self.assertEqual(change(c, "body:s0", raw_value="20m")["error"], "schema")
        self.assertEqual(change(c, candidate_id="other_listing")["error"], "target_mismatch")
        self.assertEqual(verify(c, lambda _: "{")["error"], "invalid_json")
        self.assertEqual(verify(c, lambda _: '{"decisions":[]}')["error"], "target_mismatch")
        self.assertEqual(verify(c, lambda _: "null")["error"], "schema")
        self.assertIn(
            "dependency_mismatch",
            decision(change(c, "body:s0", dependency_ids=[]), "body:s0")["reasons"],
        )
        self.assertIn(
            "application_scope", decision(change(c, "body:s0", applies_to=[]), "body:s0")["reasons"]
        )

    def test_guardrails(self):
        c = synthetic(held=True)
        held = verify(c)
        self.assertIn("inherited_hold", decision(held)["reasons"])
        self.assertIsNone(output(c, held))
        shared = synthetic(held=True, second_item=True)
        self.assertIsNone(output(shared, verify(shared)))
        independent = synthetic(held=True, second_item=True, shared_title=False)
        survivor = output(independent, verify(independent))
        self.assertEqual([i["raw_model_name"] for i in survivor["items"]], ["ALT"])
        self.assertEqual(survivor["items"][0]["specs"], [])
        REPORT["partial_output"] = dict(
            synthetic=True, shared_title_blocked=True, independent_model="ALT"
        )
        c = synthetic(other=True)
        excluded = verify(c)
        self.assertEqual(decision(excluded, "body:s0")["status"], "excluded")
        self.assertEqual(len(output(c, excluded)["items"][0]["specs"]), 5)
        c = synthetic(conflict=True)
        conflict = verify(c)
        for oid in ("body:s0", "body:s6"):
            self.assertIn("conflicting_evidence", decision(conflict, oid)["reasons"])
        partial = output(c, conflict)
        self.assertEqual(len(partial["items"][0]["specs"]), 5)
        self.assertTrue(preflight([partial])["validated"])
        c = synthetic()
        obs = next(o for o in c.packet["observations"] if o["observation_id"] == "body:s0")
        obs["product_spec"]["spec_data"]["value"] = 999
        mismatch = verify(c)
        self.assertIn("normalization_mismatch", decision(mismatch, "body:s0")["reasons"])
        self.assertEqual(len(output(c, mismatch)["items"][0]["specs"]), 5)
        REPORT["guard_examples"] = {
            k: decision(r, oid)
            for k, r, oid in [
                ("protected", held, None),
                ("excluded", excluded, "body:s0"),
                ("conflict", conflict, "body:s0"),
                ("normalization", mismatch, "body:s0"),
            ]
        }

    def test_media_assignment(self):
        match = decision(verify(synthetic(media_model="TV500")), "T:3")
        wrong = decision(verify(synthetic(media_model="OTHER")), "T:3")
        self.assertEqual(match["status"], "confirmed")
        self.assertEqual(wrong["status"], "held")
        self.assertIn("ambiguous_model", wrong["guard"]["reasons"])
        REPORT["synthetic_media"] = dict(matching_row=match, same_value_other_model=wrong)

    @patch.object(llm, "LISTINGS", [*llm.LISTINGS[:2], "daara:701"])
    def test_limits_and_errors(self):
        c = synthetic()
        with self.assertRaisesRegex(ValueError, "input_limit"):
            llm.request_body({"text": "x" * 12001})
        with (
            patch.object(llm, "credentials", return_value="dummy"),
            patch.object(llm, "send", return_value=("TimeoutError", {})) as send,
        ):
            client = llm.Smoke()
            for k in llm.LISTINGS:
                prompt = {"source": {"listing": k}}
                with self.assertRaises(ValueError):
                    client(prompt)
            self.assertEqual(send.call_count, 5)
            self.assertEqual([x["listing"] for x in client.calls].count(llm.LISTINGS[0]), 2)
            self.assertEqual(verify(c, client)["error"], "listing_limit")
            self.assertEqual(verify(c, llm.Smoke())["error"], "api_failure")
        self.assertLessEqual(5 * llm.price(12000, 3000), 0.02)

    @archive_only
    def test_real_mock(self):
        cases = list(restore(llm.LISTINGS))
        self.assertEqual(len(cases), 3)
        a, b, d = cases
        for c in cases:
            r = verify(c)
            self.assertEqual(r["counts"], {"held": len(c.prompt["tasks"])})
            self.assertTrue(all(r["normalization"].values()))
            self.assertEqual(pack(r), pack(verify(c)))
            self.assertIsNone(phase6(c, r))
            llm.request_body(c.prompt)
            self.assertEqual(next(read_packets([pack(c.packet)])), c.packet)
        self.assertEqual(
            a.prompt["observations"]["U04601.T001:3"]["normalized"]["spec_data"],
            {"value": 10000, "unit": "mm"},
        )
        self.assertEqual(
            b.prompt["observations"]["U04574.T001:3"]["normalized"]["spec_data"],
            dict(min=10, max=50, unit="mm", inclusive=[None, None]),
        )
        self.assertIn("item_identity_uncertain", decision(verify(d))["reasons"])
        self.assertIn("supplier_scope", decision(verify(d), "body:ce5")["reasons"])
        self.assertEqual(d.prompt["observations"]["body:ce7"]["normalized"]["role"], "manufacturer")
        for c in (a, b):
            self.assertIn(
                "no_sale_candidate",
                decision(change(c, status="propose", role="product"))["reasons"],
            )
        self.assertIn(
            "foreign_evidence",
            decision(change(b, "U04574.T001:3", evidence_ids=["U04601.T001:3"]), "U04574.T001:3")[
                "reasons"
            ],
        )
        shared = next(
            link_row for link_row in a.links if link_row["observation"]["unit"]["id"] == "U04054"
        )
        self.assertFalse(media_context(b.packet, b.engine, [shared], (), [])[0])
        edge = deepcopy(b.links[0])
        edge["candidates"][0]["document_revision"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "media scope"):
            media_context(b.packet, b.engine, [edge], (), [])
        REPORT["samples"] = [
            dict(
                input=c.prompt,
                mock=verify(c),
                production_output=False,
                packet_sha256=p5.digest(pack(c.packet).encode()),
                selected_sources={
                    o["observation_id"]: o["l1"]["source"]
                    for o in c.packet["observations"]
                    if o["observation_id"] in c.prompt["observations"] and o["origin"] != "body"
                },
            )
            for c in cases
        ]
        Checks.cases = cases


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Checks)
    tests = unittest.TextTestRunner(verbosity=2).run(suite)
    if not tests.wasSuccessful():
        sys.exit(1)
    REPORT["tests"] = dict(
        passed=tests.testsRun, groups=unittest.defaultTestLoader.getTestCaseNames(Checks)
    )
    RESULT.parent.mkdir(parents=True, exist_ok=True)
    if "--live" in sys.argv and "--replay" in sys.argv:
        sys.exit("Conflicting modes")
    if "--live" in sys.argv:
        if RESULT.exists() and json.loads(RESULT.read_bytes()).get("live", {}).get("calls"):
            sys.exit("Live run already recorded")
        live = llm.Smoke()
        REPORT["live"] = dict(model=llm.MODEL, calls=live.calls)
        for c, entry in zip(Checks.cases, REPORT["samples"], strict=True):
            entry["live"] = verify(c, live)
            REPORT["live"]["usd_known"] = round(sum(x.get("usd", 0) for x in live.calls), 9)
            RESULT.write_text(json.dumps(REPORT, ensure_ascii=False, indent=2), encoding="utf-8")
            if live.calls and live.calls[-1]["status"] in (
                "http_401",
                "http_403",
                "http_404",
                "SSLCertVerificationError",
            ):
                break
        print(pack(REPORT["live"]))
    elif "--replay" in sys.argv:
        prior = json.loads(RESULT.read_bytes())
        REPORT["live"] = prior["live"]
        for c, entry, saved in zip(Checks.cases, REPORT["samples"], prior["samples"], strict=True):
            if pack(saved["input"]) != pack(c.prompt):
                sys.exit("source changed")
            response = pack(dict(decisions=[r["proposal"] for r in saved["live"]["decisions"]]))
            entry["live"] = verify(c, lambda _, response=response: response)
            if entry["live"]["counts"] != saved["live"]["counts"]:
                sys.exit("status changed")
        REPORT["live"]["replayed_offline"] = True
        REPORT["live"]["totals"] = {
            k: sum(x[k] for x in REPORT["live"]["calls"]) for k in ("input_tokens", "output_tokens")
        }
        RESULT.write_text(json.dumps(REPORT, ensure_ascii=False, indent=2), encoding="utf-8")
    elif not RESULT.exists():
        RESULT.write_text(json.dumps(REPORT, ensure_ascii=False, indent=2), encoding="utf-8")
