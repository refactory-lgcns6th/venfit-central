import io
import json
import sqlite3
import unittest
from contextlib import closing

from media_l1.phase3b_extract import (
    DB,
    RESULT,
    SCHEMA,
    cell_candidates,
    hashes,
    image_unit,
    observe,
    raster,
    resume,
    screen,
    separate_hidden,
    sparse,
)
from PIL import Image


class ExtractionTest(unittest.TestCase):
    def test_partial_checkpoint(self):
        stamp = {"version": 1}
        data = io.BytesIO()
        self.assertEqual(resume(data, stamp), {})
        data.write(b'{"sha":"abc","page":1}\n{"sha":"def')
        self.assertEqual(resume(data, stamp), {"abc": {1}})
        self.assertTrue(data.getvalue().endswith(b"1}\n"))
        with self.assertRaises(ValueError):
            resume(data, {"version": 2})

    def test_conflict_and_orphan(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA)

            def put(state):
                return observe(db, "hash", "path", 0, {}, state, {"frame_count": 1})

            self.assertEqual(put("filtered"), put("filtered"))
            with self.assertRaisesRegex(ValueError, "충돌"):
                put("image_hold")
            with self.assertRaisesRegex(ValueError, "media_observations"):
                hashes(db)
            self.assertEqual(db.execute("SELECT count(*) FROM media_observations").fetchone()[0], 1)

    def test_shared_sheet_not_automatically_excluded(self):
        img = Image.new("L", (600, 1000), 255)
        self.assertEqual(screen(img, True)[0], "tiny_or_blank")
        for x in range(50, 500, 10):
            img.paste(0, (x, 40, x + 3, 500))
        self.assertEqual(screen(img, True)[0], "detail")
        self.assertEqual(image_unit(b"", {"format": "svg"}, None)[0], "image_hold")

    def test_sparse_filter(self):
        sample = dict(filter="low_signal", stats={"bands": 0}, size=[1005, 500])
        self.assertTrue(sparse(sample))
        self.assertFalse(sparse(dict(sample, size=[600, 450])))
        self.assertTrue(sparse(dict(sample, size=[600, 450], stats={"bands": 1})))
        self.assertFalse(sparse(dict(sample, filter="banner")))

    def test_off_page_text_and_cells(self):
        data = dict(
            size=[200, 200],
            words=[["partial", [-2, 10, 10, 15]], ["hidden", [-10, 0, -1, 4]]],
            tables=[dict(cells=[[0, 1, "other item", [201, 0, 220, 10]]])],
        )
        separate_hidden(data)
        self.assertEqual(data["words"], [["partial", [-2, 10, 10, 15]]])
        self.assertEqual(data["tables"], [])
        self.assertEqual(data["outside"]["cells_0"][0][2], "other item")
        self.assertEqual(data["outside"]["words"][0][0], "hidden")

    def test_ocr_cell_scope(self):
        table = dict(cells=[[0, 0, "native", [0, 0, 10, 10]], [0, 1, "", [5, 0, 20, 10]]])
        data = dict(
            size=[20, 20],
            render_pt=[30, 20],
            tables=[table],
            ocr=[[["ambiguous", [6, 1, 8, 2]], ["12V", [12, 1, 15, 3]]]],
        )
        cell_candidates(data)
        self.assertNotIn("ocr_cells", table)
        data["render_pt"] = data["size"]
        cell_candidates(data)
        self.assertEqual(table["ocr_cells"], [[0, 1, "12V"]])
        self.assertEqual(table["cells"][0][2], "native")

    def test_overlap_and_scale(self):
        class Reader:
            calls = 0

            def read(self, tile):
                self.calls += 1
                x = 2190 if self.calls == 1 else 80
                return [[["word", [x, 20, x + 40, 40]]]]

        lines = raster(Reader(), Image.new("L", (2500, 800)), (1250, 400))
        self.assertEqual(lines, [[["word", [1095, 10, 1115, 20]]]])

    @unittest.skipUnless(DB.exists() and RESULT.exists(), "완료 DB 필요")
    def test_completed(self):
        with RESULT.open("rb") as stream:
            if stream.readline().strip() != b"{":
                self.skipTest("추출 중")
            stream.seek(0)
            final = json.load(stream)
        self.assertEqual(final["before"], final["after"])
        self.assertEqual(final["replay_changes"], 0)
        self.assertEqual(final["api_calls"], 0)
        self.assertEqual(sum(final["states"].values()), 6174)
        self.assertEqual(final["totals"]["pending_pages"], 6)
        with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            self.assertEqual(hashes(db), final["after"])
            self.assertEqual([v["rows"] for v in final["after"].values()], [6174, 24556, 26246])
            self.assertEqual(
                db.execute("""SELECT kind,count(distinct sha256),count(*) FROM media_observations
                GROUP BY kind ORDER BY kind""").fetchall(),
                [("IMG", 5263, 5263), ("PDF", 69, 911)],
            )
            self.assertEqual(
                db.execute("""SELECT count(*) FROM media_observations WHERE
                (kind='IMG' AND (page<>0 OR coordinate<>'px')) OR
                (kind='PDF' AND (page<1 OR coordinate<>'pt')) OR
                json_extract(classification,'$.survey')<>'미조사'""").fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute("""SELECT count(*) FROM media_references WHERE
                listing<>json_extract(original,'$.raw.상품') OR
                media_sha256<>json_extract(original,'$.raw.SHA256') OR
                (parent_sha256 IS NULL AND candidates<>'[]')""").fetchone()[0],
                0,
            )
            candidates = {(r["sha256"], r["page"]) for r in final["vision_candidates"]}
            for h, page, state in db.execute("""SELECT sha256,page,state FROM media_observations
                    WHERE state IN ('pdf_hold','image_hold')"""):
                self.assertIn((h, page), candidates, state)


if __name__ == "__main__":
    unittest.main()
