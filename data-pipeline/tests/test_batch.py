import csv
import gzip
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import run_batch as batch
from scripts import run_l0_l2_packet as packet


class BatchTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "results.db"
        self.db = sqlite3.connect(self.output)
        self.addCleanup(self.db.close)
        self.refs = []
        self.files = []
        self.products = set()

    def add(self, mall="daara", suffix=""):
        sample = json.loads((batch.BASE / f"fixtures/l1/{mall}_sample.json").read_bytes())
        key = sample["listing_id"]
        data = sample["documents"][0]["data"]
        category = "page"
        if mall == "gobizkorea":
            key = key.replace(mall, "GobizKOREA")
            category = "gobiz_detail"
            data = json.dumps(data)
        if mall == "komachine":
            data = '<script id="__NEXT_DATA__">' + json.dumps(data) + "</script>"
        raw = (data + suffix).encode()
        h = batch.digest(raw)
        path = f"objects/{h[:2]}/{h}.html"
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        self.products.add(key)
        self.refs.append([key, category, h, "https://example.org/" + key, "확보"])
        self.files.append([h, path])
        return target

    def execute(self):
        for name, header, rows in [
            ("products", ["상품"], [[k] for k in self.products]),
            (
                "references",
                ["상품", "분류", "SHA256", "URL", "상태", "상위 해시", "관측 시각"],
                self.refs,
            ),
            ("objects", ["SHA256", "경로"], self.files),
        ]:
            with (self.root / (name + ".csv")).open("w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerows(
                    [header, *(r + [""] * (len(header) - len(r)) for r in rows)]
                )
        return batch.run(self.root, self.output)

    def add_detail(
        self, primary, content, *, kind="frame", status="확보", parent=None, stamp="2026-12-29"
    ):
        raw = content.encode()
        h = batch.digest(raw)
        path = f"objects/{h[:2]}/{h}.html"
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        self.files.append([h, path])
        self.refs.append(
            [
                primary[0],
                kind,
                h,
                primary[3] + "/detail",
                status,
                primary[2] if parent is None else parent,
                stamp,
            ]
        )

    def test_all_malls(self):
        for mall in [
            "daara",
            "daedanhae",
            "devicemart",
            "komachine",
            "gobizkorea",
            "ssangyongtms",
            "tradekorea",
        ]:
            self.add(mall)
        a = self.execute()
        self.assertEqual(
            (a["listings"], a["l1"], a["l2"]),
            (7, 7, 7),
            self.db.execute("SELECT listing,error FROM events WHERE error IS NOT NULL").fetchall(),
        )
        self.assertEqual(self.execute()["duplicate"], 7)

    def test_detail_mapping_and_replay_for_all_malls(self):
        for mall in [
            "daara",
            "daedanhae",
            "devicemart",
            "komachine",
            "gobizkorea",
            "ssangyongtms",
            "tradekorea",
        ]:
            self.add(mall)
        primaries = list(self.refs)
        self.assertEqual(self.execute()["l1"], 7)
        prior = {
            key: (rev, json.loads(row))
            for key, rev, row in self.db.execute("SELECT listing,revision,l1 FROM versions")
        }
        markup = '<input name="no" type="hidden" value="other"><table><tr><td rowspan="2">1</td></tr><tr><td></td></tr></table>'
        for i, ref in enumerate(primaries):
            self.add_detail(ref, markup, kind="detail" if i % 2 else "frame")
        result = self.execute()
        self.assertEqual((result["changed"], result["l2"], result["failed"]), (7, 7, 0))
        self.db.row_factory = sqlite3.Row
        manifest = batch.index(self.root, include_details=True)
        for version in self.db.execute("SELECT * FROM versions"):
            row = json.loads(version["l1"])
            rev, old = prior[version["listing"]]
            self.assertNotEqual(rev, version["revision"])
            self.assertEqual(old["listing"], row["listing"])
            self.assertEqual(row["evidence"][:-1], old["evidence"])
            self.assertEqual(row["evidence"][-1]["raw_value"], markup)
            self.assertEqual(packet.body(version, "stored", self.root, manifest), row)
            self.assertEqual(packet.body(version, "reparse", self.root, manifest), row)
        self.assertEqual(self.execute()["duplicate"], 7)

    def test_detail_changes_are_pinned_and_compatible_with_old_replay(self):
        self.add()
        (main,) = self.refs
        self.execute()
        self.db.row_factory = sqlite3.Row
        old = self.db.execute("SELECT * FROM versions").fetchone()
        self.add_detail(main, "<p>old detail</p>")
        self.add_detail(main, "<p>other parent</p>", parent="8" * 64)
        self.add_detail(main, "<p>unavailable</p>", status="보류", stamp="2026-12-31")
        self.assertEqual(self.execute()["changed"], 1)
        pinned = self.db.execute("SELECT * FROM versions").fetchone()
        self.add_detail(main, "<p>new detail</p>", stamp="2026-12-30")
        with patch.object(batch, "sales_result", side_effect=ValueError("bad L2")):
            self.assertEqual(self.execute()["failed"], 1)
            self.assertEqual(
                tuple(self.db.execute("SELECT * FROM versions").fetchone()), tuple(pinned)
            )
        self.assertEqual(self.execute()["changed"], 1)
        manifest = batch.index(self.root, include_details=True)
        for version in (old, pinned, self.db.execute("SELECT * FROM versions").fetchone()):
            replay = json.loads(version["l1"])
            self.assertEqual(packet.body(version, "reparse", self.root, manifest), replay)
            self.assertEqual(packet.body(version, "stored", self.root, manifest), replay)

    def test_mapping_refresh_is_atomic(self):
        self.add("komachine")
        self.execute()
        self.db.execute("UPDATE versions SET l1=json_set(l1,'$.source.mapping_version','old')")
        self.db.commit()
        before = self.db.execute("SELECT * FROM versions").fetchall()
        with patch.object(batch, "sales_result", side_effect=ValueError("bad L2")):
            self.assertEqual(self.execute()["failed"], 1)
        self.assertEqual(self.db.execute("SELECT * FROM versions").fetchall(), before)
        self.assertEqual(self.execute()["l2"], 1)
        self.assertEqual(self.execute()["duplicate"], 1)

    def test_company_name_l2_preserves_locale_without_affecting_sales(self):
        sample = json.loads((batch.BASE / "fixtures/l1/komachine_sample.json").read_bytes())
        mapping = batch.BASE / "mappings/komachine.yaml"
        old = json.loads(batch.sales_result(batch.parse_l1(mapping, **sample), "fixture"))
        self.assertEqual(old["company_names"], [])
        company = sample["documents"][0]["data"]["props"]["pageProps"]["product"]["company"]
        company["i18n"] = [
            dict(locale="en"),
            dict(locale="ko", name="현대산업기계(주)"),
            dict(name="Example"),
            dict(name="-"),
            dict(name=None),
        ]
        row = batch.parse_l1(mapping, **sample)
        new = json.loads(batch.sales_result(row, "fixture"))
        evidence = {e["evidence_id"]: e for e in row["evidence"]}
        ko, other = new["company_names"]
        self.assertEqual((ko["name"], ko["locale"]), ("현대산업기계(주)", "ko"))
        self.assertEqual(
            evidence[ko["name_evidence_id"]]["locator"]["parent_ref"],
            evidence[ko["locale_evidence_id"]]["locator"]["parent_ref"],
        )
        self.assertNotIn("role", ko)
        self.assertNotIn("locale", other)
        self.assertEqual(other["name"], "Example")

        # Generated IDs hash the entire L1 snapshot, including translations.
        def sale_outcomes(result):
            return [
                (d["status"], d["reason_codes"], d["decision_result"], d["evidence_refs"])
                for d in result["decisions"]
            ]

        self.assertTrue(old["decisions"])
        self.assertEqual(sale_outcomes(old), sale_outcomes(new))

    def test_invalid_input(self):
        self.add()
        self.refs[0][4] = "보류"
        self.assertEqual(self.execute()["failed"], 1)
        self.refs[0][4] = "확보"
        self.refs[0][0] = "daara:702"
        self.products = {"daara:702"}
        self.assertEqual(self.execute()["failed"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM versions").fetchone()[0], 0)

    def test_media_sidecar(self):
        self.add()
        self.execute()
        before = self.db.execute("SELECT * FROM versions").fetchall()
        ledger = self.root / "상품별참조.jsonl.gz"
        parent = self.files[0][0]
        with gzip.open(ledger, "wt", encoding="utf-8") as stream:
            for ref, key, status, sha in [
                ("a", "daara:701", "기록", parent),
                ("b", "daara:702", "기록", parent),
                ("c", "daara:701", "후보", parent),
                ("d", "daara:701", "기록", "1" * 64),
            ]:
                print(
                    json.dumps(
                        dict(
                            ref=ref,
                            product=key,
                            parent_status=status,
                            raw={"상위 해시": sha, "SHA256": "2" * 64},
                        )
                    ),
                    file=stream,
                )
        for _ in range(2):
            result = batch.run(self.root, self.output, ledger)
            self.assertEqual(
                (result["media_refs"], result["failed"], result["l1"], result["l2"]), (4, 0, 0, 0)
            )
        self.assertEqual(
            self.db.execute(
                "SELECT ref FROM media_candidates WHERE input_revision IS NOT NULL"
            ).fetchall(),
            [("a",)],
        )
        self.assertEqual(before, self.db.execute("SELECT * FROM versions").fetchall())
        ledger.write_bytes(b"broken")
        result = batch.run(self.root, self.output, ledger)
        self.assertEqual((result["failed"], result["media_refs"]), (1, 4))

    def test_incremental(self):
        target = self.add()
        self.refs.append(self.refs[0])
        a = self.execute()
        self.assertEqual((a["new"], a["duplicate"], a["l2"]), (1, 1, 1))
        self.assertGreater(a["decisions"], 0)
        self.assertEqual(self.execute()["duplicate"], 2)
        self.add(suffix="<!-- edited -->")
        b = self.execute()
        self.assertEqual((b["changed"], b["l2"]), (1, 1))
        self.assertEqual(
            self.db.execute("SELECT count(DISTINCT revision),count(*) FROM decisions").fetchone(),
            (2, 2 * a["decisions"]),
        )
        target.write_bytes(b"corrupt")
        self.assertEqual(self.execute()["failed"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM versions").fetchone()[0], 2)

    def test_resume(self):
        self.add()
        with patch.object(batch, "sales_result", side_effect=ValueError("interrupted")):
            self.assertEqual(self.execute()["failed"], 1)
        self.assertEqual(
            self.db.execute("SELECT stage FROM events WHERE error IS NOT NULL").fetchone()[0], "L2"
        )
        with patch.object(batch, "parse_l1", side_effect=AssertionError):
            result = self.execute()
        self.assertEqual((result["retry"], result["l1"], result["l2"]), (1, 0, 1))

    def test_isolation(self):
        path = self.add()
        raw = path.read_bytes()
        path.unlink()
        self.add("komachine")
        self.add("gobizkorea")
        self.products.add("buyKOREA:1")
        a = self.execute()
        self.assertEqual((a["unmapped"], a["failed"], a["l2"]), (1, 1, 2))
        path.write_bytes(raw)
        b = self.execute()
        self.assertEqual((b["failed"], b["duplicate"], b["l2"]), (0, 2, 1))

    def test_unsupported(self):
        self.add("daedanhae")
        data = "<form><dl><dt>상품코드</dt><dd>001</dd></dl></form>"
        h = batch.digest(data.encode())
        path = f"objects/{h[:2]}/{h}.html"
        (self.root / path).parent.mkdir(exist_ok=True)
        (self.root / path).write_bytes(data.encode())
        self.refs[0][2] = h
        self.files.append([h, path])
        result = self.execute()
        self.assertEqual((result["unsupported"], result["l2"], result["failed"]), (1, 1, 0))
