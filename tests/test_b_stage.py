import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from b_stage_sample import csv_data, encode, package, sample, sample_profile, sha

from ingest.b_stage import ingest


def snapshot(folder):
    return {
        p.relative_to(folder): (sha(p.read_bytes()), p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file()
    }


class TestIngest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "inputs"
        self.source.mkdir()
        self.enterContext(patch.dict(os.environ, VENFIT_B_PROFILE=sample_profile(self.source)))
        self.out = Path(temp.name) / "dataset"
        self.files, self.meta, self.state, self.assignment = sample()

    def build(self):
        return package(self.source, self.files, self.meta, self.state, self.assignment)

    def reject(self, pattern=None):
        args = self.build()
        with self.assertRaisesRegex((ValueError, KeyError), pattern or ".*"):
            ingest(*args, self.out)
        self.assertFalse(self.out.exists())

    def test_offline_and_repeat(self):
        args = self.build()
        original = snapshot(self.source)
        status, stats = ingest(*args, self.out)
        self.assertEqual(status, "created")
        self.assertEqual(stats["partial"], 100)
        self.assertEqual(stats["statuses"], {"확보": 100, "보류": 100, "중복 참조": 100})
        with (self.out / "references.csv").open(encoding="utf-8-sig", newline="") as f:
            refs = list(csv.DictReader(f))
        self.assertEqual(len(refs), 300)
        for row in refs:
            if row["분류"] == "page":
                self.assertEqual(
                    (self.out / row["통합경로"]).read_bytes(), self.files[row["저장경로"]]
                )
            else:
                self.assertFalse(row["통합경로"] or row["SHA256"])
        before = snapshot(self.out)
        self.assertEqual(len(before), 105)
        self.assertEqual(ingest(*args, self.out), ("unchanged", stats))
        self.assertEqual(snapshot(self.out), before)
        self.assertEqual(snapshot(self.source), original)

    def test_cli_offline(self):
        # 감사 훅은 해제할 수 없으므로 이 명령의 프로세스에만 설치한다.
        archive, done, plan = self.build()
        script = """
import sys
def offline(event, args):
    if event.startswith(("socket.", "sqlite3.connect", "subprocess.")):
        raise AssertionError(event)
sys.addaudithook(offline)
from ingest.b_stage import main
main()
"""
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                script,
                "--archive",
                archive,
                "--done",
                done,
                "--assignment",
                plan,
                "--output",
                self.out,
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        self.assertEqual(json.loads(result.stdout)["result"], "created")
        self.assertNotIn("example.invalid", result.stdout + result.stderr)

    def assert_cli_failure(self, inputs, hint):
        before = snapshot(self.out) if self.out.exists() else None
        archive, done, plan = inputs
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "ingest.b_stage",
                "--archive",
                archive,
                "--done",
                done,
                "--assignment",
                plan,
                "--output",
                self.out,
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn(hint, result.stderr)
        for secret in (str(self.source), "example.invalid", "private-value", "Traceback"):
            self.assertNotIn(secret, result.stderr)
        self.assertEqual(snapshot(self.out) if self.out.exists() else None, before)

    def test_cli_profile_guidance(self):
        args = self.build()
        path = Path(os.environ["VENFIT_B_PROFILE"])
        profile = json.loads(path.read_bytes())
        path.unlink()
        self.assert_cli_failure(args, "설정 파일을 찾을 수 없습니다")
        for data, hint in (
            (b'{"private-value":', "설정 JSON"),
            (b"{}", "필수 설정 항목"),
            (encode({**profile, "source": "../private-value"}), "설정 source"),
            (encode({**profile, "host": "example.invalid.invalid"}), "설정 host"),
            (encode({**profile, "id_path": ["private-value"]}), "id_path"),
            (encode({**profile, "script_id": ""}), "script_id"),
            (encode({**profile, "document_suffix": ""}), "document_suffix"),
        ):
            with self.subTest(hint=hint):
                path.write_bytes(data)
                self.assert_cli_failure(args, hint)

    def test_cli_input_guidance(self):
        args = self.build()
        archive, done, plan = args
        self.out.mkdir()
        self.assert_cli_failure(args, "새 출력 경로")
        self.out.rmdir()
        plan.write_bytes(b"\xffprivate-value")
        self.assert_cli_failure(args, "UTF-8")
        archive.write_bytes(archive.read_bytes()[:20])
        self.assert_cli_failure(args, "ZIP 해시")
        done.write_bytes(
            encode(dict(json.loads(done.read_bytes()), zip_hash=sha(archive.read_bytes())))
        )
        self.assert_cli_failure(args, "ZIP을 읽을 수 없습니다")
        # JSON 판독기의 중첩 한도는 운영체제의 스택 크기에 따라 달라진다.
        done.write_bytes(b"[" * 100_000 + b"]" * 100_000)
        self.assert_cli_failure(args, "중첩")
        self.files["references.csv"] = self.files["references.csv"].replace(b",,,,1,", b",,,,,", 1)
        self.assert_cli_failure(self.build(), "상위순번")
        self.files["gaps.csv"] = b"x" * (32 * 1024**2)
        self.assert_cli_failure(self.build(), "32 MiB")

    def test_private_profile_required(self):
        args = self.build()
        with patch.dict(os.environ):
            del os.environ["VENFIT_B_PROFILE"]
            with self.assertRaises(KeyError):
                ingest(*args, self.out)
        self.assertFalse(self.out.exists())

    def test_profile_checks_assignment_and_payload(self):
        path = Path(os.environ["VENFIT_B_PROFILE"])
        profile = json.loads(path.read_bytes())
        for key, value, error in (
            ("source", "../other", "설정"),
            ("source", "other", "ZIP 경로"),
            ("host", "other.invalid", "배정"),
            ("script_id", "wrong", "HTML"),
            ("id_path", [], "설정"),
            ("document_suffix", "", "설정"),
        ):
            with self.subTest(key=key):
                path.write_bytes(encode({**profile, key: value}))
                self.reject(error)

    def test_profile_in_worktree_rejected(self):
        (self.source / ".git").touch()
        self.reject("저장소 내부 설정")

    def test_other_profile(self):
        path = Path(os.environ["VENFIT_B_PROFILE"])
        profile = json.loads(path.read_bytes())
        profile["source"] = "shop_alt"
        path.write_bytes(encode(profile))
        self.files = {
            name.replace("shop_test", "shop_alt"): data.replace(b"shop_test", b"shop_alt")
            for name, data in self.files.items()
        }
        self.assignment = self.assignment.replace(b"shop_test", b"shop_alt")
        self.state = {key.replace("shop_test", "shop_alt"): v for key, v in self.state.items()}
        self.meta["keys"] = list(self.state)
        rows = list(csv.reader(self.files["progress.csv"].decode("utf-8-sig").splitlines()))
        self.meta["roster_sha256"] = sha(encode([row[:7] for row in rows[1:]]))
        self.assertEqual(ingest(*self.build(), self.out)[0], "created")
        with (self.out / "products.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual({r["쇼핑몰"] for r in csv.DictReader(stream)}, {"shop_alt"})

    def test_missing_done(self):
        args = self.build()
        args[1].unlink()
        with self.assertRaises(FileNotFoundError):
            ingest(*args, self.out)
        self.assertFalse(self.out.exists())

    def test_changed_zip(self):
        args = self.build()
        args[0].write_bytes(args[0].read_bytes() + b"!")
        with self.assertRaisesRegex(ValueError, "ZIP 해시"):
            ingest(*args, self.out)

    def test_inner_hash_after_repacking(self):
        archive, done, plan = self.build()
        with zipfile.ZipFile(archive) as z:
            files = {k: z.read(k) for k in z.namelist()}
        files[next(k for k in files if k.startswith("objects/"))] += b"!"
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
        done.write_bytes(
            encode(dict(json.loads(done.read_bytes()), zip_hash=sha(archive.read_bytes())))
        )
        with self.assertRaisesRegex(ValueError, "내부 해시"):
            ingest(archive, done, plan, self.out)
        self.assertFalse(self.out.exists())

    def test_tampered_object(self):
        self.files[next(iter(self.files))] += b"!"
        self.reject("경로")

    def test_report_missing(self):
        del self.files["reports/shop_test/1.json"]
        self.reject("누락")

    def test_assignment_mismatch(self):
        self.assignment = self.assignment.replace(b"shop_test:1,", b"shop_test:999,")
        self.reject("배정")

    def test_html_id_even_with_fresh_hashes(self):
        path = next(iter(self.files))
        # 2~100은 이미 있는 페이지여서 ZIP 객체 중복으로 먼저 차단된다.
        raw = self.files.pop(path).replace(b'"id":1', b'"id":0')
        old, new = Path(path).name, sha(raw)
        for name in ("reports/shop_test/1.json", "references.csv", "scope.csv"):
            self.files[name] = self.files[name].replace(
                path.encode(), f"objects/{new[:2]}/{new}".encode()
            )
            self.files[name] = self.files[name].replace(old.encode(), new.encode())
        self.files[f"objects/{new[:2]}/{new}"] = raw
        self.reject("HTML 상품")

    def test_page_cannot_reference_itself(self):
        name = "reports/shop_test/1.json"
        report = json.loads(self.files[name])
        page = report["records"][0]
        page.update(parent_seq=1, parent=page["sha256"])
        self.files[name] = encode(report)
        rows = list(csv.reader(self.files["references.csv"].decode("utf-8-sig").splitlines()))
        rows[1][8:10] = [1, page["sha256"]]
        self.files["references.csv"] = csv_data(rows)
        self.reject("본문 참조")

    def test_missing_image_urls(self):
        name = "reports/shop_test/1.json"
        report = json.loads(self.files[name])
        url = report["records"][1]["url"]
        for image in report["records"][1:]:
            del image["url"]
        self.files[name] = encode(report)
        self.files["references.csv"] = self.files["references.csv"].replace(url.encode(), b"")
        self.reject("URL")

    def test_broken_parent(self):
        name = "reports/shop_test/1.json"
        self.files[name] = self.files[name].replace(b'"parent_seq":1', b'"parent_seq":2')
        self.files["references.csv"] = self.files["references.csv"].replace(b",,,1,", b",,,2,", 1)
        self.reject("상위 참조")

    def test_bad_duplicate(self):
        name = "reports/shop_test/1.json"
        self.files[name] = self.files[name].replace(b'"same_as":2', b'"same_as":1')
        self.reject("중복 참조")

    def test_missing_reference(self):
        self.files["references.csv"] = self.files["references.csv"].rsplit(b"\r\n", 2)[0]
        self.reject()

    def test_escape(self):
        self.files["../outside"] = self.files.pop("reports/shop_test/1.json")
        self.reject("경로")
        self.assertFalse((self.source.parent / "outside").exists())

    def test_duplicate_name(self):
        archive, done, plan = self.build()
        with warnings.catch_warnings(), zipfile.ZipFile(archive, "a") as z:
            warnings.simplefilter("ignore", UserWarning)
            z.writestr("scope.csv", self.files["scope.csv"])
        done.write_bytes(
            encode(dict(json.loads(done.read_bytes()), zip_hash=sha(archive.read_bytes())))
        )
        with self.assertRaisesRegex(ValueError, "중복"):
            ingest(archive, done, plan, self.out)

    def test_conflicting_batch(self):
        ingest(*self.build(), self.out)
        before = snapshot(self.out)
        self.files["gaps.csv"] += b"another\r\n"
        with self.assertRaisesRegex(ValueError, "충돌"):
            ingest(*self.build(), self.out)
        self.assertEqual(snapshot(self.out), before)

    def test_modified_output(self):
        args = self.build()
        ingest(*args, self.out)
        obj = next(self.out.rglob("*.html"))
        obj.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "손상"):
            ingest(*args, self.out)
        self.assertEqual(obj.read_bytes(), b"changed")

    def test_interrupted_write(self):
        args = self.build()
        with (
            patch("ingest.b_stage.verify_tree", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            ingest(*args, self.out)
        self.assertEqual(list(self.out.parent.iterdir()), [self.source])
        self.assertEqual(ingest(*args, self.out)[0], "created")

    def test_changed_input_during_export(self):
        args = self.build()
        with (
            patch("ingest.b_stage.verify_tree", side_effect=lambda *_: args[1].write_bytes(b"{}")),
            self.assertRaisesRegex(ValueError, "입력 변경"),
        ):
            ingest(*args, self.out)
        self.assertFalse(self.out.exists())

    def test_protected_directory(self):
        args = self.build()
        for path in (self.source / "data", Path(__file__).parent / "data"):
            with self.assertRaisesRegex(ValueError, "출력 금지"):
                ingest(*args, path)

    def test_mixed_case_source_directories(self):
        raw = self.source / "RAW_DATA"
        self.source = raw / "B" / "RESULTS_AC35"
        self.source.mkdir(parents=True)
        args = self.build()
        for path in (raw / "out", raw.parent / "integrated_data" / "out"):
            with self.assertRaisesRegex(ValueError, "출력 금지"):
                ingest(*args, path)
            self.assertFalse(path.exists())

    def test_other_worktree(self):
        repo = self.out.parent / "other"
        repo.mkdir()
        (repo / ".git").touch()
        with self.assertRaisesRegex(ValueError, "저장소 내부"):
            ingest(*self.build(), repo / "sub" / "output")
