import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from l2.normalization import normalize as l2
from l4 import units_v2, v2
from l4.phase3b_media import load_media


class Units(unittest.TestCase):
    def test_one_registry_and_parser(self):
        self.assertIs(units_v2.UNITS, l2.UNITS)
        self.assertIs(units_v2.convert, l2.convert)
        self.assertIs(v2.normalized, l2.normalize_spec)
        for unit, value in (("MW", 2500000), ("mW", 0.0025)):
            raw = "2.5 " + unit
            field = dict(raw_name="전력", raw_value=raw, unit=unit)
            spec = l2.normalize(field, quantity="power")["product_spec"]
            self.assertEqual(spec["spec_data"], dict(value=value, unit="W"))
            quoted = dict(spec_name="전력", raw_value=raw, raw_unit=unit)
            self.assertEqual(l2.convert(quoted, unit, "power")["product_spec"], spec)
        with self.assertRaisesRegex(ValueError, "unsupported_unit"):
            l2.normalize(dict(unit="mw", raw_value="1"), quantity="power")

    def test_evidence_and_grade(self):
        for raw in ("IP67", "SUS304", "방수"):
            result = v2.normalized(dict(spec_name="등급", raw_value=raw))
            self.assertEqual(result["input"]["raw_value"], raw)
            self.assertEqual(result["status"], "preserved")
        with self.assertRaisesRegex(ValueError, "unsupported_expression"):
            l2.convert(dict(spec_name="Weight", raw_value="6kg/pc", raw_unit="kg"), "kg", "mass")
        with self.assertRaisesRegex(ValueError, "unsupported_expression"):
            l2.convert(dict(spec_name="Power", raw_value="10,5 kW", raw_unit="kW"), "kW", "power")
        field = dict(raw_name="온도", raw_value="32 ± 9°F", unit="°F")
        spec = l2.normalize(field, quantity="temperature")["product_spec"]
        self.assertEqual(
            spec["spec_data"], dict(base=0, tol_value=5, unit="°C", tol_kind="absolute")
        )
        self.assertIsNone(
            l2.normalize(dict(field, uncertain=True), quantity="temperature")["product_spec"]
        )


class Media(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "media #1.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE media_references(id, snapshot, listing, parent_sha256, ref,
                    link_state, candidates, media_sha256, classification);
                CREATE TABLE media_reference_units(reference_id, observation_id);
                CREATE TABLE media_observations(id, sha256, kind, page, state, uid,
                    analysis_version, coordinate, observation, classification);
            """)
            box = [1, 2, 3, 4]
            pdf = dict(
                words=[["32", box]], tables=[dict(cells=[[0, 1, "32", box]])], ocr=[[["33", box]]]
            )
            image = dict(review=True, frames=[dict(frame=2, ocr=[[["2", box], ["kW", box]]])])
            for oid, kind, data in [(1, "PDF", pdf), (2, "IMG", image), (3, "IMG", {})]:
                db.execute(
                    "INSERT INTO media_observations VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        oid,
                        str(oid),
                        kind,
                        1,
                        "filtered" if oid == 3 else "ok",
                        str(oid),
                        "v1",
                        "pt",
                        json.dumps(data),
                        '{"product_count":2}',
                    ),
                )
            for rid, oid, url in [
                (1, 1, "a"),
                (2, 1, "a"),
                (3, 2, "b"),
                (4, 3, "b"),
                (5, 2, None),
                (6, 1, "wrong"),
                (7, 2, "multi"),
            ]:
                v = dict(listing="L", sha256="other" if url == "wrong" else "hash", url=url)
                candidates = [v, v] if url == "multi" else [v] if url else []
                db.execute(
                    "INSERT INTO media_references VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        rid,
                        "S",
                        "L",
                        "hash",
                        str(rid),
                        "단일 후보" if url else "판본 없음",
                        json.dumps(candidates),
                        str(oid),
                        json.dumps(dict(area="도면" if rid == 2 else "")),
                    ),
                )
                db.execute("INSERT INTO media_reference_units VALUES(?,?)", (rid, oid))
            db.commit()

    def test_version_and_provenance(self):
        before = sha256(self.path.read_bytes()).digest()
        first, second = load_media(self.path, listing="L", sha256="hash")
        self.assertEqual([g["version"]["url"] for g in (first, second)], ["a", "b"])
        (pdf,) = first["observations"]
        self.assertEqual([r["ref"] for r in pdf["refs"]], ["1", "2"])
        self.assertEqual(pdf["observation"]["tables"][0]["cells"][0][-1], [1, 2, 3, 4])
        self.assertTrue(pdf["flags"]["drawing"] and pdf["flags"]["shared"])
        self.assertTrue(pdf["flags"]["check_native_ocr"])
        self.assertEqual((pdf["native_text"], pdf["ocr_text"]), ("32", "33"))
        self.assertEqual(list(load_media(self.path, url="b")), [second])
        self.assertEqual(list(load_media(self.path, listing="other")), [])
        self.assertEqual(sha256(self.path.read_bytes()).digest(), before)

    def test_frames_and_missing_text(self):
        (group,) = load_media(self.path, url="b")
        image, empty = group["observations"]
        self.assertEqual(image["frame_text"], [dict(frame=2, text="2 kW")])
        self.assertTrue(image["flags"]["low_confidence"])
        self.assertFalse(empty["has_text"])
        self.assertTrue(empty["flags"]["low_confidence"])

    def test_fail_closed(self):
        missing = self.path.with_name("missing.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            list(load_media(missing))
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE media_references SET media_sha256='other' WHERE id=2")
            db.commit()
        with self.assertRaisesRegex(ValueError, "broken media link"):
            list(load_media(self.path))
