"""Run directly for the read-only regression suite and Phase 4 JSON export."""

import json
import sqlite3
import sys
import unittest
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path

from pipeline.archive_profile import archive_only

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.attribution import assign, body_row, media_links, media_row
from l2.attribution.assign import RULES
from l2.engine import Engine, Spec, _body, pack
from media_l1.import_existing import L0, PROJECT, read_sample, store_sample
from test_l2_engine import A, B, hold, sale, sample
from test_l2_sales_context import batch, pump
from test_phase2_sales_context import original_case, read_indexes
from test_phase3_media import protected_hashes

REPORT = dict(rules=RULES, contract="v0.2", storage=":memory:", A={}, B={}, C={}, synthetic={})
# Selected legacy cell numbers (not verdicts), checked against the original table locations.
A_ROWS = {
    "100535": [("F12470", "U00002.T001", "e7", dict(value=4))],
    "102192": [("F11749", "U00008.T001", "e8", dict(name=3, value=4))] * 2,
    "102833": [("F12482", "U00010.T003", "e7", dict(name=1, value=2))],
    "50523": [("F13482", "U02613.T001", "e6", dict(model=6, name=3, value=8))],
    "129469": [
        (
            f"F{12655 + i}",
            f"U00{357 + i}.T001",
            "e12",
            dict(model=8, name=7, value=10) if i == 1 else dict(model=10, name=9, value=12),
        )
        for i in range(6)
    ],
    "140812": [("F12399", "U02332.T001", "e6", dict(model=6, name=3, value=7))],
}
C_ROWS = {
    "U13415": ("P111", [9, 11, 12, 17, 19, 20]),
    "U05508": ("P007", [5, 6, 13, 14, 73, 77, 78]),
    "U07826": ("N012", [3, 4, 5, 16, 19]),
    "U03478": ("P027", [6, 8, 9]),
}


def compact(d):
    record = {
        k: getattr(d, k)
        for k in (
            "decision_id",
            "listing_item_id",
            "decision_type",
            "status",
            "reason_code",
            "reason_codes",
        )
    }
    record.update(
        candidate_ref=d.candidate_ref.key if d.candidate_ref else None,
        decision_result=json.loads(d.decision_result),
        evidence_refs=[r.key for r in d.evidence_refs],
        conflict_refs=[r.key for r in d.conflict_refs],
        inherited_hold_refs=[r.key for r in d.inherited_hold_refs],
        dependency_refs=[[r.kind, r.key] for r in d.dependency_refs],
    )
    return record


def trace(e, ix, key):
    docs = [
        dict(sha256=r["SHA256"], path=ix["files"][r["SHA256"]]["경로"], url=r["URL"])
        for r in ix["short"][key]
        if r["분류"] == "page"
    ]
    return dict(
        input_ref={k: v for k, v in asdict(e.scope).items() if k != "locations"},
        documents=docs,
        locations={
            k: [r.location.document_id, json.loads(r.location.locator)] for k, r in e.refs.items()
        },
        holds=e.holds,
    )


def link_key(link):
    return {k: v for k, v in link.items() if k not in ("observation", "candidates")}


@archive_only
class Originals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.before = protected_hashes()
        cls.ix = read_indexes()
        cls.p2 = json.loads((PROJECT / "validation/phase2/phase2_results.json").read_bytes())
        cls.p3 = json.loads((PROJECT / "validation/phase3/phase3_results.json").read_bytes())
        units = {t.split(".")[0] for rows in A_ROWS.values() for _, t, _, _ in rows}
        cls.media = read_sample(units | cls.p3["units"].keys() | C_ROWS.keys())
        cls.db = sqlite3.connect(":memory:")
        cls.addClassCleanup(cls.db.close)
        store_sample(cls.db, cls.media)
        for obs in cls.media["observations"].values():
            u = obs["unit"]
            if sha256((L0 / u["path"]).read_bytes()).hexdigest() != u["hash"]:
                raise AssertionError(u["id"])
        REPORT.update(analysis_version=cls.media["version"], snapshot=cls.media["snapshot"])

    @classmethod
    def tearDownClass(cls):
        if cls.before != protected_hashes():
            raise AssertionError("protected files changed")
        REPORT["protected_sha256"] = cls.before

    def test_a_transferred(self):
        self.assertEqual(set(self.p2["phase4"]["listings"]), {"komachine:" + k for k in A_ROWS})
        for listing, selected in A_ROWS.items():
            key = "komachine:" + listing
            e, out = original_case(key, self.ix)
            frozen = pack(asdict(out))
            old = self.p2["validation"]["before"][key]
            self.assertEqual(e.scope.revision, old["revision"])
            self.assertCountEqual(e.holds, old["holds"])
            links = {link["ref"]: link for link in media_links(self.db, key)}
            entry = trace(e, self.ix, key)
            self.assertEqual([d["sha256"] for d in entry["documents"]], old["l0_sha256"])
            entry.update(
                cases=[],
                link_states=Counter(
                    "상위 미기록"
                    if not link_row["parent_sha256"]
                    else "후보 " + str(len(link_row["candidates"]))
                    for link_row in links.values()
                ),
            )
            REPORT["A"][key] = entry
            for parent, prior, selection in zip(
                out.decisions, old["decisions"], selected, strict=True
            ):
                ref, tid, eid, cells = selection
                self.assertEqual(
                    (
                        parent.decision_id,
                        parent.status,
                        parent.listing_item_id,
                        list(parent.reason_codes),
                        json.loads(parent.decision_result)["code"],
                    ),
                    (
                        prior["decision_id"],
                        prior["status"],
                        prior["item"],
                        prior["reasons"],
                        prior["code"],
                    ),
                )
                self.assertIn(e.refs[prior["ref"]], parent.target_refs)
                self.assertEqual(parent.status, "held")
                link = links[ref]
                self.assertIn(link["parent_sha256"], old["l0_sha256"])
                rows = [media_row(link, e.refs[eid], tid, **cells)]
                (d,) = assign(e, parent, rows)
                self.assertEqual((d,), assign(e, parent, rows))
                self.assertEqual(
                    (d.status, d.listing_item_id, d.candidate_ref),
                    ("held", None, parent.candidate_ref),
                )
                self.assertEqual(
                    d.reason_code,
                    "inherited_hold"
                    if listing in ("100535", "102833")
                    else "dependency_unconfirmed",
                )
                self.assertCountEqual([r.key for r in d.inherited_hold_refs], old["holds"])
                self.assertIn("dependency_unconfirmed", d.reason_codes)
                self.assertIn(parent.decision_id, [r.key for r in d.dependency_refs])
                result = json.loads(d.decision_result)
                loc = result["media"]
                self.assertEqual(len(loc["positions"]), 1)
                self.assertIn(
                    {k: loc["document"][k] for k in ("sha256", "url", "path")}, entry["documents"]
                )
                self.assertEqual(loc["table"], tid)
                self.assertEqual(
                    loc["sha256"], self.media["observations"][tid.split(".")[0]]["unit"]["hash"]
                )
                self.assertEqual(len(loc["cells"]["value"]["box"]), 4)
                self.assertFalse(d.pre_quote_recommendation_allowed)
                entry["cases"].append(
                    dict(
                        previous=compact(parent),
                        media_connected=True,
                        analysis="기존 분석 연결",
                        decision=compact(d),
                    )
                )
            self.assertEqual(frozen, pack(asdict(out)))
        self.assertEqual(sum(len(x["cases"]) for x in REPORT["A"].values()), 12)

    def test_b_phase3_edges(self):
        owners = {r["listing"] for r in self.p3["references"].values()}
        edges = defaultdict(list)
        sales = {}
        for key in sorted(owners):
            e, out = original_case(key, self.ix)
            self.assertFalse(any(d.status == "confirmed" for d in out.decisions))
            sales[key] = dict(
                revision=e.scope.revision, decisions=[compact(d) for d in out.decisions]
            )
            for link in media_links(self.db, key):
                uid = link["observation"]["unit"]["id"]
                if uid not in self.p3["units"]:
                    continue
                self.assertEqual(self.p3["references"][link["ref"]]["listing"], key)
                edges[uid].append(
                    dict(
                        ref=link["ref"],
                        listing=key,
                        parent=link["parent_sha256"],
                        candidates=link["candidates"],
                    )
                )
        REPORT["B_sales"] = sales
        for uid, prior in self.p3["units"].items():
            obs = self.media["observations"][uid]
            u = obs["unit"]
            self.assertCountEqual([x["ref"] for x in edges[uid]], prior["refs"])
            self.assertEqual((u["hash"], u["coordinate_shift"]), (prior["sha256"], prior["offset"]))
            issue = {
                "U10519": "문자 미검출",
                "U12013": "판독 실패",
                "U05140": "공유 이미지·상위 판본 없음",
                "U05367": "일부 상위 해시 추정",
            }.get(uid, "확정 판매 품목 없음")
            position = next(
                (
                    dict(
                        table=t["table"]["id"],
                        frame=t["table"]["frame"],
                        cell=i,
                        row=c[0],
                        column=c[1],
                        box=c[4],
                    )
                    for t in obs["tables"]
                    if t["table"]["status"] in ("복원 성공", "부분 복원")
                    for i, c in enumerate(t["table"]["cells"], 1)
                    if c[5] and c[4]
                ),
                None,
            )
            REPORT["B"][uid] = dict(
                sha256=u["hash"],
                path=u["path"],
                kind=u["kind"],
                page=u["page"],
                frames=prior["frames"],
                coordinate=u["coordinate"],
                offset=u["coordinate_shift"],
                position=position,
                state=u["state"],
                risks=u["risks"],
                refs=edges[uid],
                link_review="held",
                issue=issue,
                new_decisions=[],
            )
        self.assertEqual(len({x["listing"] for x in edges["U05140"]}), 2)
        self.assertTrue(all(not x["candidates"] for x in edges["U05140"]))
        self.assertEqual(sum(not x["parent"] and not x["candidates"] for x in edges["U05367"]), 8)
        self.assertEqual(
            [REPORT["B"][u]["page"] for u in ("U07953", "U07954", "U09386")], [1, 2, 2]
        )
        self.assertEqual(REPORT["B"]["U12013"]["state"], "실패")
        self.assertIn("문자 미검출", REPORT["B"]["U10519"]["risks"])
        self.assertEqual(sum(map(len, edges.values())), 27)

    def test_c_body(self):
        key = "komachine:101884"
        engine, out = original_case(key, self.ix)
        (parent,) = out.decisions
        self.assertEqual(parent.listing_item_id, self.p2["baseline"]["new_items"][key]["id"])
        rows = [body_row(engine.refs["e6"], "/div/table[1]", i) for i in (2, 5)]
        decisions = assign(engine, parent, rows)
        self.assertEqual(decisions, assign(engine, parent, rows))
        self.assertNotEqual(decisions[0].decision_id, decisions[1].decision_id)
        for d, value in zip(decisions, ["0.5cc~10.0cc", "≤±0.05(2.2cp, 23℃)"], strict=True):
            self.assertEqual((d.status, d.listing_item_id), ("confirmed", parent.listing_item_id))
            result = json.loads(d.decision_result)
            self.assertEqual(result["raw"]["value"], value)
            (node,) = (
                _body(engine.raw(engine.refs["e6"])).getroottree().xpath(result["body"]["cells"][1])
            )
            self.assertEqual(node.text_content(), value)
        REPORT["C"][key] = dict(
            **trace(engine, self.ix, key),
            previous=compact(parent),
            decisions=list(map(compact, decisions)),
        )

    def test_c_original_cells(self):
        for uid, (label, ids) in C_ROWS.items():
            obs = self.media["observations"][uid]
            self.assertEqual(obs["unit"]["ocr"], label)
            table = obs["tables"][0]["table"]
            cells = table["cells"]
            (key,) = self.media["edges"][uid]["products"]
            e, out = original_case(key, self.ix)
            links = [
                link_row
                for link_row in media_links(self.db, key)
                if link_row["observation"]["unit"]["id"] == uid
            ]
            self.assertTrue(links)
            self.assertFalse(any(d.status == "confirmed" for d in out.decisions))
            if label == "P111":
                self.assertEqual(
                    [(cells[i - 1][0], cells[i - 1][5]) for i in ids],
                    [
                        (3, "FT-M-HUF-7.5T"),
                        (3, "7.5m3/h"),
                        (3, "50A"),
                        (5, "FT-M-VUF-7.5T"),
                        (5, "7.5 m3/h"),
                        (5, "40A"),
                    ],
                )
                reason = "같은 유량의 두 모델, 포트 행 구별"
            elif label == "P007":
                self.assertEqual(
                    [(cells[i - 1][1], cells[i - 1][5]) for i in [13, 77, 14, 78]],
                    [(6, "A"), (6, "283"), (7, "Kg"), (7, "3900")],
                )
                reason = "전류와 중량 열 구별"
            elif label == "N012":
                self.assertEqual(
                    [cells[i - 1][5] for i in ids[:3]], ["LM258", "LM358, LM358E", "LM358A"]
                )
                reason = "LM2904D로 다른 모델 열·시험 조건 전용 금지"
            else:
                self.assertIn("저신뢰 문자", obs["unit"]["risks"])
                self.assertEqual(table["status"], "부분 복원")
                reason = "저신뢰·표 복원 미완, 전류 확정 금지"
            REPORT["C"][label] = dict(
                uid=uid,
                table=table["id"],
                frame=table["frame"],
                refs=list(map(link_key, links)),
                revision=e.scope.revision,
                previous=list(map(compact, out.decisions)),
                cells={str(i): cells[i - 1][:6] for i in ids},
                observation_only=True,
                reason=reason,
                risks=obs["unit"]["risks"],
                new_decisions=[],
            )


def fixture(fields=(), *, held=False, two=False, merged=False):
    row = sample(dict(A, media_url="memory:image", option="X"), B)
    if held:
        hold(row, "1.code", "1.owner")
    e = Engine(row, "synthetic")
    parents = e.run([sale(e), sale(e, 2)]).decisions
    columns = ["Model", "Pressure"] + [k for k, v in fields]
    values = ["A", "10"] + [v for k, v in fields]
    cells = [
        [r, c, 1, 1, [c, r, c + 1, r + 1], s, []]
        for r, items in enumerate((columns, values), 1)
        for c, s in enumerate(items, 1)
    ]
    if two:
        cells.append([3, 1, 1, 1, [1, 3, 2, 4], "B", []])
        if merged:
            cells[3][2] = 2
            cells[3][4][3] = 4
        else:
            cells.append([3, 2, 1, 1, [2, 3, 3, 4], "10", []])
    t = dict(
        id="T",
        frame=1,
        cells=cells,
        model_headers=[1],
        model_rows=[3, 5] if two else [len(columns) + 1],
        status="복원 성공",
    )
    link = dict(
        snapshot="sample",
        ref="F1",
        listing="test:7",
        parent_sha256="parent",
        url="memory:image",
        candidates=[
            dict(
                listing="test:7",
                sha256="parent",
                input_revision=e.scope.revision,
                path="memory:page",
                url="memory:page",
                document_revision="doc1",
            )
        ],
        sha256="image",
        path="memory:image",
        kind="IMG",
        page=None,
        frames="[1]",
        analysis_version="v1",
        coordinate="px",
        offset=None,
        observation=dict(unit=dict(state="완료", risks=[]), tables=[dict(table=t, scope={})]),
    )
    n = len(columns)
    request = media_row(
        link,
        e.refs["1.media_url"],
        "T",
        name=2,
        model=n + 1,
        value=n + 2,
        **{k.lower(): n + i for i, (k, v) in enumerate(fields, 3) if k != "Option"},
    )
    if ("Option", "X") in fields:
        request = replace(
            request, option=e.refs["1.option"], cells=request.cells | {"option": n + 3}
        )
    return e, parents, request


class Counterexamples(unittest.TestCase):
    def check(self, label, e, parent, request, expected, reason):
        (d,) = assign(e, parent, [request])
        self.assertEqual((d.status, d.reason_code), (expected, reason), label)
        self.assertEqual((d,), assign(e, parent, [request]))
        self.assertTrue(all(e.refs[r.key] == r for r in d.evidence_refs))
        self.assertEqual(d.listing_item_id, parent.listing_item_id)
        self.assertFalse(d.pre_quote_recommendation_allowed)
        REPORT["synthetic"][label] = compact(d)
        return d

    def test_equal_and_shared(self):
        e, (a, b), r = fixture(two=True)
        d = self.check("model A", e, a, r, "confirmed", "spec_assignment_confirmed")
        self.assertIn(e.refs["1.media_url"], d.evidence_refs)
        self.assertIn(e.refs["1.code"], d.evidence_refs)
        self.check(
            "wrong row",
            e,
            a,
            replace(r, cells=r.cells | {"value": 6}),
            "held",
            "row_assignment_uncertain",
        )
        self.check(
            "catalog only",
            e,
            a,
            replace(r, cells=r.cells | {"model": 5, "value": 6}),
            "held",
            "ambiguous_model",
        )
        e, (a, b), r = fixture(two=True, merged=True)
        for i, p in [(3, a), (5, b)]:
            self.check(
                "shared " + str(i),
                e,
                p,
                replace(r, cells=r.cells | {"model": i}),
                "confirmed",
                "shared_spec_confirmed",
            )
        self.assertNotEqual(a.listing_item_id, b.listing_item_id)

    def test_roles_and_holds(self):
        for role, reason in [
            ("Component only", "component_only"),
            ("Compatible device only", "compatibility_target"),
            ("Reference only", "reference_model"),
        ]:
            e, (a, _), r = fixture([("Role", role)])
            r.link["observation"]["tables"][0]["table"]["cells"][3][5] = "C"
            self.check(role, e, a, r, "excluded", reason)
        e, (a, b), r = fixture([("Role", "Component only")], held=True)
        d = self.check("protected exclusion", e, a, r, "held", "inherited_hold")
        self.assertEqual([h.key for h in d.inherited_hold_refs], ["h1"])
        self.assertIn("dependency_unconfirmed", d.reason_codes)
        self.assertTrue(d.conflict_refs)
        self.assertEqual(b.status, "confirmed")

    def test_scope(self):
        e, (a, _), r = fixture(
            [("Option", "X"), ("Unit", "bar"), ("Condition", "20°C"), ("Note", "A only")]
        )
        self.check("registered option", e, a, r, "confirmed", "spec_assignment_confirmed")
        self.check(
            "unregistered option", e, a, replace(r, option=None), "held", "registration_unconfirmed"
        )
        self.check(
            "omitted note",
            e,
            a,
            replace(r, cells={k: v for k, v in r.cells.items() if k != "note"}),
            "held",
            "ambiguous_scope",
        )
        r.link["observation"]["tables"][0]["table"]["cells"][-1][0] = 3
        self.check("note on another row", e, a, r, "held", "ambiguous_scope")

    def test_uncertain_header_and_role_conflict(self):
        e, (a, _), r = fixture(two=True)
        r.link["observation"]["tables"][0]["table"]["header_path"] = {"2": [1]}
        self.check("wrong header", e, a, r, "held", "row_assignment_uncertain")
        e, (a, _), r = fixture([("Role", "Component only")])
        self.check("conflicting role", e, a, r, "held", "conflicting_evidence")
        e, (a, _), r = fixture([("Role", "Product")])
        r.link["observation"]["tables"][0]["table"]["cells"][3][5] = "B"
        self.check("conflicting model", e, a, r, "held", "conflicting_evidence")

    def test_structured_body(self):
        e = Engine(
            sample(
                A,
                dict(spec_name="Pressure", applies=["A", "B"], value=0, unit="bar"),
                dict(spec_name="Pressure", applies="B", value=0),
            ),
            "sample",
        )
        bound = sale(e)
        (parent,) = e.run([bound]).decisions
        for i, status, reason in [
            (2, "confirmed", "shared_spec_confirmed"),
            (3, "excluded", "not_applicable_to_item"),
        ]:
            spec = Spec(bound, e.refs[f"{i}.value"], e.refs[f"{i}.applies"])
            d = self.check(f"Spec {i}", e, parent, spec, status, reason)
            self.assertEqual(json.loads(d.decision_result)["raw"]["value"], 0)
            self.assertEqual(reason, e.run([bound], [spec]).decisions[-1].reason_code)

    def test_reference_checks(self):
        e, (a, b), r = fixture()
        self.check("no L1 link", e, a, replace(r, source=None), "held", "missing_evidence")
        self.check(
            "shared other listing",
            e,
            a,
            replace(r, link=r.link | {"listing": "test:9"}),
            "held",
            "listing_mismatch",
        )
        self.check(
            "unrecorded parent",
            e,
            a,
            replace(r, link=r.link | {"parent_sha256": None}),
            "held",
            "ambiguous_scope",
        )
        (v,) = r.link["candidates"]
        for k, versions in [
            ("multiple versions", [v, v | {"url": "other"}]),
            ("old version", [v | {"input_revision": "old"}]),
        ]:
            self.check(
                k,
                e,
                a,
                replace(r, link=r.link | {"candidates": versions}),
                "held",
                "ambiguous_scope",
            )
        (d,) = assign(e, a, [r])
        (changed,) = assign(e, a, [replace(r, link=r.link | {"analysis_version": "v2"})])
        self.assertNotEqual(d.decision_id, changed.decision_id)
        r.link["observation"]["tables"][0]["table"]["low"] = [4]
        self.check("low confidence", e, a, r, "held", "missing_evidence")

    def test_conflict_local(self):
        row = pump()
        row["evidence"][-1]["raw_value"] = (
            row["evidence"][-1]["raw_value"].split("<table>")[0]
            + "<table><tr><td>Process</td><td>Description</td></tr>"
            "<tr><td>Pressure</td><td>11</td></tr><tr><td>Volume</td><td>2</td></tr></table>"
            '<img src="memory:image">'
        )
        e, sales = batch(row)
        (a,) = e.run(sales).decisions
        self.assertEqual(a.status, "confirmed")
        ref = e.refs["1.description_html"]
        _, _, r = fixture()
        r.link["listing"] = e.scope.listing_id
        r.link["candidates"][0].update(listing=e.scope.listing_id, input_revision=e.scope.revision)
        r.link["observation"]["tables"][0]["table"]["cells"][2][5] = "TP-34A"
        r = replace(r, source=ref)
        rows = [body_row(ref, "/div/table", i) for i in [2, 3]] + [r]
        ds = assign(e, a, rows)
        self.assertEqual([d.status for d in ds], ["held", "confirmed", "held"])
        for d in (ds[0], ds[2]):
            self.assertEqual(d.reason_code, "conflicting_evidence")
            self.assertIn(ref, d.conflict_refs)
            self.assertEqual(len(json.loads(d.decision_result)["conflict_locations"]), 2)
        self.assertEqual(ds, assign(e, a, rows))
        REPORT["synthetic"]["conflict"] = list(map(compact, ds))
        r.link["observation"]["tables"][0]["table"]["cells"][3][5] = "11"
        self.assertEqual([d.status for d in assign(e, a, rows)], ["confirmed"] * 3)
        self.check("HTML + media", e, a, r, "confirmed", "spec_assignment_confirmed")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.discover(str(PROJECT / "tests"))
    run = unittest.TextTestRunner(verbosity=1).run(suite)
    if not run.wasSuccessful() or run.skipped:
        raise SystemExit(1)
    data = sys.modules["test_phase4_attribution"].REPORT
    data["regression"] = dict(passed=run.testsRun, skipped=0, failures=0)
    data["summary"] = dict(
        A=Counter(c["decision"]["status"] for a in data["A"].values() for c in a["cases"]),
        B=dict(
            observations=len(data["B"]),
            listings=len(data["B_sales"]),
            edges=sum(len(s["refs"]) for s in data["B"].values()),
            new_decisions=0,
        ),
        C_body=Counter(d["status"] for d in data["C"]["komachine:101884"]["decisions"]),
        C_observation_only=sorted(
            v["uid"] for v in data["C"].values() if v.get("observation_only")
        ),
        synthetic=Counter(
            d["status"]
            for v in data["synthetic"].values()
            for d in (v if isinstance(v, list) else [v])
        ),
    )
    transferred = [c["decision"] for a in data["A"].values() for c in a["cases"]]
    probes = transferred + [
        d for v in data["synthetic"].values() for d in (v if isinstance(v, list) else [v])
    ]
    data["checks"] = dict(
        inherited_hold_bypasses=sum(
            bool(d["inherited_hold_refs"]) and d["status"] != "held" for d in probes
        ),
        transferred_confirmed_media=sum(d["status"] == "confirmed" for d in transferred),
        real_confirmed_body_reverse_lookup=data["summary"]["C_body"]["confirmed"],
        asserted=[
            "unchanged sale records before and after attribution",
            "Phase 2 identity and status",
            "no cross-model or cross-listing assignment in tested counterexamples",
            "same decisions on repeated input",
            "protected SHA256 unchanged",
        ],
    )
    dest = PROJECT / "validation/phase4/phase4_results.json"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
