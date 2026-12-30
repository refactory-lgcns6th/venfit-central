"""Run from the handoff root with .venv/Scripts/python.exe -B -m tests.test_phase5a_pipeline."""

import gzip
import hashlib
import json
import sqlite3
import subprocess
import sys
import unittest
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from media_l1.import_existing import CLASSIFICATION, L0, LEDGERS, PHASE1, PROJECT, encode, selected
from pipeline.archive_profile import archive_only
from scripts.run_batch import rows

from scripts import run_l0_l2_packet as pipeline

SAMPLE = {
    "Daedanhae:1000008384": "HTML 규격명과 복합 표현, 미확보 매체",
    "DeviceMart:1058421": "PDF 다중 페이지와 부분 복원, 다단 본문 오연결 방지",
    "GobizKOREA:GS2025010245548": "JSON 모델 결측 보류와 기존 미조사 매체",
    "GobizKOREA:GS2025021345882": "JSON 모델값과 연결 불가 매체",
    "SsangyongTMS:5882": "이미지 범위, 게시물 간 공유 매체",
    "SsangyongTMS:5895": "이미지 겹치는 판독 차이와 불확실성",
    "SsangyongTMS:5919": "이미지 단위 환산과 적용 모델 보류",
    "daara:1003160": "HTML 모델·업체 역할, 결측 기호, 문자 미검출",
    "tradeKorea:845594": "판독 실패, 문자 미검출, 복수 참조",
}


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inputs():
    with closing(sqlite3.connect(PHASE1.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        saved = {
            k: dict(
                db.execute(
                    "SELECT listing,sha256,url,path,revision,l1 FROM versions WHERE listing=?", (k,)
                ).fetchone()
            )
            for k in SAMPLE
        }
    with gzip.open(CLASSIFICATION, "rt", encoding="utf-8-sig") as stream:
        ledger = {
            r["record"]: r
            for r in map(json.loads, stream)
            if r["kind"] == "reference" and r["product"] in SAMPLE
        }
    hashes = {r["sha256"] for r in ledger.values() if r["sha256"]}
    hashes.update(r["sha256"] for r in saved.values())
    objects = {
        r["SHA256"]: L0 / r["경로"]
        for r in rows(L0, "objects.csv", ["SHA256", "경로"])
        if r["SHA256"] in hashes
    }
    protected = [
        PHASE1,
        CLASSIFICATION,
        LEDGERS / "상품별참조.jsonl.gz",
        LEDGERS / "원문위치보완.jsonl.gz",
        LEDGERS / "03_전달파일_해시.json",
        PROJECT / "scripts/run_batch.py",
        PROJECT / "scripts/run_l0_to_l2.py",
        PROJECT / "validation/phase0-20261224/l1.json",
    ]
    protected.extend(L0 / name for name in ("products.csv", "objects.csv", "references.csv"))
    protected.extend(
        LEDGERS / "대장" / (name + ".jsonl.gz")
        for name in ("조사단위", "상품별쪽연결", "판독과영역", "표와셀", "적용범위후보")
    )
    for folder in ("parsers", "mappings", "schemas", "media_l1", "l2"):
        protected.extend(
            p for p in (PROJECT / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts
        )
    protected.extend(objects.values())
    return saved, ledger, hashes, objects, protected


def counts(items):
    return {
        origin: dict(Counter(o["l2"]["status"] for o in items if o["origin"] == origin))
        for origin in ("body", "image", "pdf")
    }


class Phase5A(unittest.TestCase):
    report = {}

    def test_reject_unsafe_pairs(self):
        cells = [[1, 1, 1, 1, [0, 0, 1, 1], "a"], [2, 2, 1, 1, [1, 0, 2, 1], "10m"]]
        table = dict(ncol=2, status="복원 성공", cells=cells, unit="px")
        path = [2, [], [1], [], [], [], [], [], []]
        self.assertIsNone(pipeline.cell_pair(table, path))
        cells[0][0] = 2
        self.assertEqual(pipeline.cell_pair(table, path), (0, 1, False))
        self.assertIsNone(pipeline.cell_pair(dict(table, unit="pt", source=["반복 정렬"]), path))
        path[3] = [1]
        self.assertIsNone(pipeline.cell_pair(table, path))

    @archive_only
    def test_pipeline(self):
        saved, ledger, hashes, objects, protected = inputs()
        before = {str(p): sha(p) for p in protected}
        self.assertEqual(hashes, objects.keys())
        for h, p in objects.items():
            self.assertEqual(before[str(p)], h)
        with TemporaryDirectory() as tmp:
            first, second, stored, error = [Path(tmp) / f"{i}.jsonl" for i in range(4)]
            args = [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "scripts/run_l0_l2_packet.py",
                "--output",
                str(first),
            ]
            for key in SAMPLE:
                args.extend(["--listing", key])
            cli = subprocess.run(args, cwd=PROJECT, capture_output=True, encoding="utf-8")
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            a = json.loads(cli.stdout)
            with (
                patch.object(pipeline, "normalize", wraps=pipeline.normalize) as norm,
                patch.object(pipeline, "parse_l1", wraps=pipeline.parse_l1) as parser,
            ):
                b = pipeline.run(list(reversed(SAMPLE)) + [next(iter(SAMPLE))], second)
                self.assertEqual(parser.call_count, len(saved))
            self.assertEqual(a, b)
            self.assertEqual(a["errors"], [])
            self.assertEqual(a["packets"], len(saved))
            self.assertEqual(sha(first), a["sha256"])
            self.assertEqual(sha(second), b["sha256"])
            self.assertEqual(first.read_bytes(), second.read_bytes())
            packets = [json.loads(line) for line in first.read_bytes().splitlines()]
            self.assertEqual([p["source"]["listing"] for p in packets], sorted(SAMPLE))
            with patch.object(pipeline, "parse_l1", side_effect=AssertionError("cache reparsed")):
                c = pipeline.run(list(SAMPLE), stored, l1_mode="stored")
            self.assertEqual(c["errors"], [])
            cache = [json.loads(line) for line in stored.read_bytes().splitlines()]
            self.assertEqual(cache, [dict(p, l1_mode="stored") for p in packets])
            bad = pipeline.run(
                ["daara:1003160", "unknown:absent"], error, classification=Path(tmp) / "missing"
            )
            self.assertEqual([e["stage"] for e in bad["errors"]], ["selection", "media"])
            fallback = json.loads(error.read_bytes())
            self.assertEqual(fallback["processing"]["media_status"], "error")
            self.assertEqual(
                fallback["observations"],
                next(
                    p["observations"][:3]
                    for p in packets
                    if p["source"]["listing"] == "daara:1003160"
                ),
            )
            self.assertEqual([o["origin"] for o in fallback["observations"]], ["body"] * 3)
        after = {str(p): sha(p) for p in protected}
        self.assertEqual(before, after)
        items = [o for p in packets for o in p["observations"]]
        self.assertEqual(norm.call_count, len(items))
        self.assertEqual(
            [call.args[0].get("raw_value") for call in norm.call_args_list].count("10m"), 1
        )
        units = {u["uid"] for p in packets for u in p["media_units"]}

        def read(name):
            return selected(LEDGERS / "대장" / (name + ".jsonl.gz"), units)

        edges = {r["uid"]: r for r in read("상품별쪽연결")}
        tables = {t["id"]: t for t in read("표와셀")}
        meta = {u["id"]: u for u in read("조사단위")}
        scopes = {r["table"]: r["value_paths"] for r in read("적용범위후보")}
        shared = defaultdict(set)
        samples = []
        seen = set()
        records = set()
        for p in packets:
            src = p["source"]
            key = src["listing"]
            version = saved[key]
            for k in ("listing", "path", "revision", "url", "sha256"):
                self.assertEqual(src[k], version[k])
            self.assertEqual(p["l1_mode"], "reparse")
            row = json.loads(version["l1"])
            self.assertEqual(p["holds"], row["holds"])
            self.assertEqual(src["documents"], row["documents"])
            evidence = {e["evidence_id"]: e for e in row["evidence"]}
            for e in p["hold_evidence"]:
                self.assertEqual(evidence[e["evidence_id"]], e)
            if row["holds"]:
                self.assertIn("existing_hold", p["l4"]["reasons"])
                self.assertTrue(p["hold_evidence"])
            links = p["media_links"]
            self.assertEqual(
                {link_row["record"] for link_row in links},
                {n for n, r in ledger.items() if r["product"] == key},
            )
            for link in links:
                n = link["record"]
                self.assertNotIn(n, records)
                records.add(n)
                for k in ("ref", "sha256", "parent_sha256", "classification", "reasons"):
                    self.assertEqual(ledger[n][k], link[k])
                if link["state"] != "linked":
                    self.assertFalse(link["uids"])
                    continue
                self.assertEqual(link["parent_sha256"], src["sha256"])
                self.assertEqual(link["candidates"], [[src["url"], src["revision"]]])
                self.assertEqual(link["parent_status"], "기록")
                for uid in link["uids"]:
                    self.assertIn(link["ref"], edges[uid]["refs"])
                    self.assertEqual(edges[uid]["hash"], link["sha256"])
                    self.assertIn(key, edges[uid]["products"])
                    shared[uid].add(key)
            local = {u["uid"]: u for u in p["media_units"]}
            self.assertEqual(len(local), len(p["media_units"]))
            self.assertEqual(local.keys(), {uid for link_row in links for uid in link_row["uids"]})
            for uid, u in local.items():
                self.assertEqual(
                    u["refs"],
                    sorted(link_row["ref"] for link_row in links if uid in link_row["uids"]),
                )
                self.assertEqual(L0 / u["path"], objects[u["hash"]])
                for k in ("risks", "state", "page", "coordinate_shift", "ocr_state"):
                    self.assertEqual(u[k], meta[uid][k])
            obs = p["observations"]
            compared = []
            for o in obs:
                identity = (key, src["revision"], o["observation_id"])
                self.assertNotIn(identity, seen)
                seen.add(identity)
                field, result = o["l1"], o["l2"]
                ref = field["source"]
                if o["origin"] == "body":
                    self.assertTrue(ref["evidence"])
                    self.assertEqual(ref["version"], src["revision"])
                    for e in ref["evidence"]:
                        self.assertEqual(e, evidence[e["evidence_id"]])
                        self.assertTrue(e["locator"]["path"])
                        self.assertIn(
                            e["document_id"], {d["document_id"] for d in src["documents"]}
                        )
                    self.assertIn(field["raw_value"], [e.get("raw_value") for e in ref["evidence"]])
                else:
                    unit = local[ref["uid"]]
                    self.assertEqual(ref["refs"], unit["refs"])
                    self.assertEqual(ref["risks"], unit["risks"])
                    if "table" in ref:
                        tid = ref["table"]
                        for k, cell in ref["cells"].items():
                            original = tables[tid]["cells"][cell["index"]]
                            self.assertEqual(cell["cell"], original)
                            self.assertEqual(field[k], original[5])
                        (path,) = ref["scope_candidates"]
                        self.assertIn(path, scopes[tid])
                        self.assertEqual(path[2], [ref["cells"]["raw_name"]["index"] + 1])
                        self.assertEqual(path[0], ref["cells"]["raw_value"]["index"] + 1)
                    else:
                        self.assertIn(result["status"], ("unreadable", "missing"))
                self.assertTrue(set(o["l4_reasons"]) <= set(p["l4"]["reasons"]))
                if o["product_spec"]:
                    self.assertEqual(
                        o["product_spec"],
                        dict(
                            spec_name=result["name"],
                            raw_value=field["raw_value"],
                            spec_type=result["spec_type"],
                            spec_data=result["spec_data"],
                        ),
                    )
                compared.append(
                    dict(
                        id=identity[-1],
                        kind=o["kind"],
                        raw_name=field.get("raw_name"),
                        raw_value=field.get("raw_value"),
                        result=result,
                        l4_reasons=o["l4_reasons"],
                    )
                )
            skipped = p["processing"]["unprocessed"]
            total_paths = sum(
                len(paths) for tid, paths in scopes.items() if tables[tid]["uid"] in local
            )
            self.assertEqual(
                total_paths,
                sum("table" in o["l1"]["source"] for o in obs)
                + sum(s["reason"] == "ambiguous_cells" for s in skipped),
            )
            samples.append(
                dict(
                    source=src,
                    selected_for=SAMPLE[key],
                    quality=counts(obs),
                    comparison=compared,
                    holds=p["holds"],
                    l4=p["l4"],
                    processing=p["processing"]["status"],
                    links=Counter(link_row["state"] for link_row in links),
                    media_units=len(local),
                    value_paths=total_paths,
                    unprocessed=Counter(s["reason"] for s in skipped),
                    errors=p["processing"]["errors"],
                    packet_sha256=pipeline.digest(encode(p).encode()),
                )
            )
        self.assertEqual(records, ledger.keys())
        self.assertTrue(any(len(keys) > 1 for keys in shared.values()))
        observed = {o["observation_id"]: o for o in items if o["origin"] != "body"}
        self.assertEqual(
            observed["U04601.T001:3"]["product_spec"],
            dict(
                spec_name="검출거리",
                raw_value="10m",
                spec_type="numeric",
                spec_data=dict(value=10000, unit="mm"),
            ),
        )
        self.assertIn("model_scope", observed["U04601.T001:3"]["l4_reasons"])
        self.assertEqual(
            observed["U04574.T001:3"]["product_spec"]["spec_data"],
            dict(min=10, max=50, unit="mm", inclusive=[None, None]),
        )
        self.assertEqual(observed["U04582.T001:5"]["l2"]["status"], "partial")
        self.assertIn("check_reading", observed["U04582.T001:5"]["l4_reasons"])
        self.assertEqual(observed["U07954.T001:3"]["l1"]["raw_value"], "+2.7V to 5.5V Power Supply")
        self.assertEqual(observed["U07954.T001:3"]["l2"]["status"], "partial")
        self.assertEqual(observed["U12013"]["l2"]["status"], "unreadable")
        self.assertEqual(len(observed["U12013"]["l1"]["source"]["refs"]), 2)
        self.assertTrue(any(o["l2"]["reason"] == "no_text" for o in items))
        self.assertTrue(any(o["l2"]["reason"] == "missing_symbol" for o in items))
        self.assertTrue(any(o["l2"].get("role") == "manufacturer" for o in items))
        self.assertTrue(any(o["l1"].get("raw_value") == "JSW & JSSV" for o in items))
        self.assertEqual(sum(bool(o["product_spec"]) for o in items), 2)
        self.report.update(
            sample=samples,
            rule_version=pipeline.VERSION,
            reparse_runs=[a, b],
            stored_run=c,
            stages=dict(
                listings=len(SAMPLE),
                versions=len(saved),
                l0_verified=parser.call_count,
                l1_parsed=parser.call_count,
                media_records=len(records),
                distinct_units=len(units),
                listing_units=sum(len(p["media_units"]) for p in packets),
                shared_units=sum(len(keys) > 1 for keys in shared.values()),
                link_states=Counter(
                    link_row["state"] for p in packets for link_row in p["media_links"]
                ),
                value_paths=sum(s["value_paths"] for s in samples),
                normalize_calls=norm.call_count,
                product_spec=sum(bool(o["product_spec"]) for o in items),
                quality=counts(items),
                unprocessed=Counter(
                    s["reason"] for p in packets for s in p["processing"]["unprocessed"]
                ),
                l4_required=sum(p["l4"]["required"] for p in packets),
                reread=len(packets),
            ),
            verification=dict(
                byte_equal=True,
                cached_equal_except_mode=True,
                duplicate_packets=0,
                duplicate_observations=0,
                redundant_conversions=0,
                missing_source_refs=0,
                negative_test=bad,
                unrelated_refs_excluded=True,
            ),
            protection=dict(
                files=len(before), selected_objects=len(objects), before=before, after=after
            ),
            example=next(p for p in packets if p["source"]["listing"] == "SsangyongTMS:5919"),
        )


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    if not result.wasSuccessful():
        raise SystemExit(1)
    if Phase5A.report:
        output = PROJECT / "validation/phase5a/phase5a_results.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(Phase5A.report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        print(encode(Phase5A.report["stages"]))
        print(encode(Phase5A.report["reparse_runs"]))
