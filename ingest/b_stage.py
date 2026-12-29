"""쇼핑몰 B 1구간 ZIP에서 독립 L0 입력을 생성한다."""

import argparse
import csv
import io
import json
import tempfile
import zipfile
import zlib
from pathlib import Path

from lxml.etree import ParserError

from .validation import ARCHIVE, STAGE, IntakeError, check, digest, validate


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def csv_bytes(rows):
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def render(inputs):
    progress, refs, files, stats = validate(**inputs)
    products = [
        {
            "상품": x["상품"],
            "쇼핑몰": x["상품"].split(":")[0],
            "상품번호": x["상품"].split(":")[1],
            "품목군": x["품목군"],
            "담당": "B",
            "원문 수집": x["원문 수집"],
            "원문 대조": x["원문 대조"],
            "출처": ARCHIVE,
        }
        for x in progress
    ]
    objects = [
        {
            "SHA256": Path(name).stem,
            "경로": name,
            "형식": "html",
            "바이트": len(data),
            "원본형식": "",
        }
        for name, data in sorted(files.items())
    ]
    files["products.csv"] = csv_bytes(products)
    files["references.csv"] = csv_bytes(
        [{**x, "출처": ARCHIVE, "통합경로": x.get("통합경로", "")} for x in refs]
    )
    files["objects.csv"] = csv_bytes(objects)
    files["validation.json"] = json_bytes(stats)
    files["manifest.json"] = json_bytes(
        {
            "stage": STAGE,
            "version": 1,
            "inputs": {k: digest(v) for k, v in inputs.items()},
            "outputs": {k: digest(v) for k, v in files.items()},
        }
    )
    return files, stats


def verify_tree(root, files):
    check(root.is_dir() and not root.is_symlink() and not root.is_junction(), "출력 폴더 오류")
    found = set()
    for path in root.rglob("*"):
        check(not path.is_symlink() and not path.is_junction(), "출력 내부 링크 발견")
        if path.is_dir():
            continue
        name = path.relative_to(root).as_posix()
        check(
            name in files and path.is_file() and path.read_bytes() == files[name],
            "출력 손상 또는 다른 입력과 충돌",
        )
        found.add(name)
    check(found == files.keys(), "출력 파일 누락")


def ingest(archive, done, assignment, output):
    check(archive.name == ARCHIVE and done.name == "done.json", "완료된 B 1구간만 허용")
    paths = {"archive": archive, "completion": done, "assignment": assignment}
    target = output.resolve()
    protected = [
        Path(__file__).resolve().parents[1],
        assignment.resolve().parent,
        archive.resolve().parent,
        done.resolve().parent,
    ]
    for parent in archive.resolve().parents:
        if parent.name.casefold() == "results_ac35":
            protected.append(parent.parent)
        if parent.name.casefold() == "raw_data":
            protected.extend([parent, parent.parent / "integrated_data"])
    check(not any(target.is_relative_to(p) for p in protected), "입력 또는 개발 경로에 출력 금지")
    check(
        not any((p / ".git").exists() for p in (target, *target.parents)), "저장소 내부 출력 금지"
    )
    check(not output.is_symlink() and not output.is_junction(), "출력 링크 금지")
    inputs = {k: path.read_bytes() for k, path in paths.items()}
    files, stats = render(inputs)

    def unchanged():
        check(all(path.read_bytes() == inputs[k] for k, path in paths.items()), "처리 중 입력 변경")

    if target.exists():
        verify_tree(target, files)
        unchanged()
        return "unchanged", stats
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".ingest-") as work:
        stage = Path(work) / STAGE
        for name, data in files.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        verify_tree(stage, files)
        unchanged()
        check(not target.exists(), "출력 경로 충돌")
        stage.rename(target)
    return "created", stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "done", "assignment", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    try:
        status, stats = ingest(**vars(args))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        csv.Error,
        zipfile.BadZipFile,
        RuntimeError,
        ParserError,
        zlib.error,
        EOFError,
    ) as exc:
        # 원문, 로컬 경로, URL 등 입력 내용을 로그에 남기지 않는다.
        reason = str(exc) if isinstance(exc, IntakeError) else type(exc).__name__
        parser.exit(1, f"인수 실패 ({reason})\n")
    print(json.dumps({"result": status, **stats}, ensure_ascii=False))


if __name__ == "__main__":
    main()
