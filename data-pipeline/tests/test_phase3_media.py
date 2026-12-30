"""Run as a module to record the approved, local Phase 3 sample."""

import csv
import gzip
import hashlib
import json
import sqlite3
import unittest
from collections import Counter
from contextlib import closing

from media_l1.import_existing import (
    L0,
    LEDGERS,
    PHASE1,
    PROJECT,
    read_sample,
    store_sample,
)
from pipeline.archive_profile import archive_only

# Expected page, survey state, token count, table count, boxed nonempty cells, references.
EXPECTED = {
    "U04582": (None, "완료", 34, 1, 34, 1),
    "U05140": (None, "부분 완료", 26, 2, 12, 2),
    "U05367": (None, "부분 완료", 13, 2, 0, 14),
    "U10519": (None, "부분 완료", 0, 0, 0, 5),
    "U12013": (None, "실패", 0, 0, 0, 2),
    "U07953": (1, "부분 완료", 441, 7, 91, 1),
    "U07954": (2, "부분 완료", 419, 3, 118, 1),
    "U09386": (2, "부분 완료", 436, 5, 92, 1),
}
PROTECTED = (
    PHASE1,
    PROJECT / "scripts/run_batch.py",
    PROJECT / "validation/baseline.json",
    PROJECT / "validation/phase0-20261224/l1.json",
    PROJECT / "validation/phase2/phase2_results.json",
)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def protected_hashes():
    return {p.relative_to(PROJECT).as_posix(): digest(p) for p in PROTECTED}


def source_rows(name):
    prefixes = tuple(b'{"uid":"' + uid.encode() + b'"' for uid in EXPECTED)
    with gzip.open(LEDGERS / "대장" / (name + ".jsonl.gz"), "rb") as stream:
        for line in stream:
            if line.startswith(prefixes):
                yield json.loads(line)


@archive_only
class Phase3Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.before = protected_hashes()
        cls.sample = read_sample(EXPECTED)
        cls.db = sqlite3.connect(":memory:")
        cls.addClassCleanup(cls.db.close)
        cls.db.row_factory = sqlite3.Row
        cls.inserted = store_sample(cls.db, cls.sample)
        cls.repeated = store_sample(cls.db, read_sample(EXPECTED))
        cls.obs = {r["uid"]: r for r in cls.db.execute("SELECT * FROM media_observations")}
        cls.refs = {r["ref"]: r for r in cls.db.execute("SELECT * FROM media_references")}
        cls.links = list(
            cls.db.execute("""
            SELECT ref,uid FROM media_reference_units e
            JOIN media_observations o ON o.id=e.observation_id
            JOIN media_references r ON r.id=e.reference_id WHERE r.media_sha256=o.sha256
            ORDER BY ref,uid""")
        )
        cls.report = dict(
            analysis_version=cls.sample["version"],
            reference_snapshot=cls.sample["snapshot"],
            storage=":memory:",
            first_inserts=cls.inserted,
            repeat_inserts=cls.repeated,
        )

    def test_observations(self):
        self.assertEqual(set(self.obs), set(EXPECTED))
        readings = {r["uid"]: r for r in source_rows("판독과영역")}
        tables = {r["id"]: r for r in source_rows("표와셀")}
        scopes = {r["table"]: r for r in source_rows("적용범위후보")}
        self.assertEqual(len(tables), 20)
        results = {}
        for uid, expected in EXPECTED.items():
            row = self.obs[uid]
            data = json.loads(row["observation"])
            reading = data["reading"]
            grade = json.loads(row["classification"])
            self.assertEqual(reading, readings[uid])
            self.assertEqual(grade, self.sample["classes"][uid])
            self.assertEqual(row["sha256"], grade["sha256"])
            self.assertEqual(row["page"], expected[0] or 0)
            self.assertEqual(row["coordinate"], "pt" if expected[0] else "px")
            self.assertEqual(row["frames"], "unknown" if uid == "U12013" else "[1]")
            shift = [0, 1] if uid in ("U07953", "U07954") else None
            self.assertEqual(data["unit"]["coordinate_shift"], shift)
            cells = 0
            for pair in data["tables"]:
                table = pair["table"]
                tid = table["id"]
                self.assertEqual(table, tables.pop(tid))
                self.assertEqual(pair["scope"], scopes.pop(tid))
                if table["status"] in ("복원 성공", "부분 복원"):
                    cells += sum(bool(c[5]) and len(c[4]) == 4 for c in table["cells"])
            refs = [ref for ref, u in self.links if u == uid]
            actual = (
                reading["page"],
                row["state"],
                len(reading["tokens"]),
                len(data["tables"]),
                cells,
                len(refs),
            )
            self.assertEqual(actual, expected, uid)
            self.assertEqual(cells, grade["evidence"]["located_cells"])
            results[uid] = dict(
                path=row["path"],
                sha256=row["sha256"],
                coordinate=row["coordinate"],
                offset=shift,
                frames=json.loads(row["frames"]) if row["frames"] != "unknown" else None,
                classification=grade["classification"],
                risks=data["unit"]["risks"],
                expected=expected,
                actual=actual,
                refs=refs,
            )
        self.assertFalse(tables or scopes)
        self.assertIn("겹치는 판독 차이", results["U04582"]["risks"])
        self.assertIn("문자 미검출", results["U10519"]["risks"])
        self.assertEqual(results["U12013"]["refs"], ["F32105", "F32106"])
        self.assertEqual(results["U12013"]["classification"], "재분석 필요")
        self.assertEqual(readings["U07954"]["tokens"][0]["b"], [63.04, 23.27, 215.79, 45.23])
        self.report.update(
            units=results,
            comparison_fields=["page", "survey", "tokens", "tables", "located_cells", "refs"],
            ledger_equality={"readings": len(readings), "tables_and_scopes": 20},
        )

    def test_references(self):
        self.assertEqual(len(self.refs), 26)
        expected = {(ref, e["uid"]) for e in source_rows("상품별쪽연결") for ref in e["refs"]}
        self.assertEqual({tuple(r) for r in self.links}, expected)
        self.assertEqual(len(self.links), 27)
        self.assertEqual(len(self.sample["supplements"]), 15)
        shared = [self.refs[r] for r in ("F00016", "F04288")]
        self.assertEqual(len({r["listing"] for r in shared}), 2)
        self.assertEqual(len({json.loads(r["original"])["raw"]["URL"] for r in shared}), 2)
        states = Counter(r["link_state"] for r in self.refs.values())
        self.assertEqual(states, {"단일 후보": 16, "상위 미기록": 8, "판본 없음": 2})
        results = {}
        with closing(sqlite3.connect(PHASE1.as_uri() + "?mode=ro", uri=True)) as versions:
            for ref, row in self.refs.items():
                item = json.loads(row["original"])
                grade = json.loads(row["classification"])
                self.assertEqual(item, self.sample["refs"][ref])
                self.assertEqual(grade, self.sample["classes"][ref])
                self.assertEqual(json.loads(row["supplement"]), self.sample["supplements"].get(ref))
                parent = item["raw"].get("상위 해시") or None
                self.assertEqual(row["parent_sha256"], parent)
                candidates = json.loads(row["candidates"])
                if not parent:
                    self.assertTrue(item["by_sequence"])
                    self.assertEqual(candidates, [])
                elif item["parent_role"] == "frame":
                    self.assertEqual(candidates, [])
                else:
                    self.assertEqual(len(candidates), 1)
                    c = candidates[0]
                    self.assertEqual((c["listing"], c["sha256"]), (item["product"], parent))
                    v = versions.execute(
                        "SELECT path,revision,l2 FROM versions WHERE listing=? AND sha256=? AND url=?",
                        (row["listing"], parent, c["url"]),
                    ).fetchone()
                    self.assertEqual(
                        (c["path"], c["document_revision"], c["input_revision"]),
                        (v[0], v[1], json.loads(v[2])["input_ref"]["revision"]),
                    )
                results[ref] = dict(
                    record=grade["record"],
                    listing=row["listing"],
                    state=row["link_state"],
                    location=grade["location"],
                    role=item["parent_role"],
                    candidates=len(candidates),
                )
        self.report.update(
            references=results,
            link_states=states,
            edges=len(self.links),
            exceptions={
                "판독 실패": ["U12013"],
                "문자 미검출": ["U10519"],
                "상위 판본 없음": [k for k, v in results.items() if v["state"] == "판본 없음"],
                "순번 추정 유지": [k for k, v in results.items() if v["state"] == "상위 미기록"],
                "복수 위치 유지": [k for k, v in results.items() if "복수" in v["location"]],
            },
        )

    def test_l0(self):
        paths = {row["sha256"]: row["path"] for row in self.obs.values()}
        self.assertEqual(len(paths), 7)
        records = {}
        for row in self.refs.values():
            raw = json.loads(row["original"])["raw"]
            records[json.loads(row["classification"])["record"]] = raw
            for c in json.loads(row["candidates"]):
                paths[c["sha256"]] = c["path"]
        self.assertEqual(len(records), 26)
        frame_hashes = {
            row["parent_sha256"] for row in self.refs.values() if row["link_state"] == "판본 없음"
        }
        with (L0 / "objects.csv").open(encoding="utf-8-sig", newline="") as stream:
            frames = {
                r["SHA256"]: r["경로"]
                for r in csv.DictReader(stream)
                if r["SHA256"] in frame_hashes
            }
        self.assertEqual(frames.keys(), frame_hashes)
        with (L0 / "references.csv").open(encoding="utf-8-sig", newline="") as stream:
            for number, source in enumerate(csv.DictReader(stream), 1):
                if number in records:
                    raw = records.pop(number)
                    for field in (
                        "상품",
                        "출처",
                        "분류",
                        "순번",
                        "상위순번",
                        "영역",
                        "URL",
                        "SHA256",
                        "상위 해시",
                    ):
                        self.assertEqual(source.get(field) or "", raw.get(field) or "")
                if not records:
                    break
        self.assertFalse(records)
        for h, path in (paths | frames).items():
            self.assertEqual(digest(L0 / path), h)
        self.report["l0"] = dict(
            reference_rows=26,
            media_hashes=7,
            version_hashes=len(paths) - 7,
            frame_hashes=len(frames),
        )

    def test_replay_and_conflict(self):
        self.assertEqual((self.inserted, self.repeated), (8 + 26 + 27, 0))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM media_reference_units").fetchone()[0], 27
        )
        with closing(sqlite3.connect(":memory:")) as isolated:
            changed = dict(self.sample, version="test-version")
            store_sample(isolated, self.sample)
            bad = dict(self.sample["classes"])
            bad["F32106"] = dict(bad["F32106"], reasons=["충돌 시험"])
            with self.assertRaisesRegex(ValueError, "충돌"):
                store_sample(isolated, dict(changed, classes=bad))
            self.assertEqual(
                isolated.execute("SELECT count(*) FROM media_observations").fetchone()[0], 8
            )
            self.assertEqual(store_sample(isolated, changed), 8 + 27)
        self.report["conflict_rolled_back"] = True

    @classmethod
    def tearDownClass(cls):
        after = protected_hashes()
        if after != cls.before:
            raise AssertionError("보호 파일 변경")
        cls.report.update(protected_sha256_before=cls.before, protected_sha256_after=after)


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    if not result.wasSuccessful():
        raise SystemExit(1)
    if result.testsRun == 4:
        output = PROJECT / "validation/phase3/phase3_results.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(
                dict(Phase3Test.report, tests_passed=result.testsRun), ensure_ascii=False, indent=2
            )
            + "\n",
            encoding="utf-8",
        )
