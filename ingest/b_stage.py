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

from .source_profile import ProfileError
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
    check(found == files.keys(), "출력 파일 누락. 기존 폴더를 보존하고 새 출력 경로를 지정하세요.")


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


def failure_reason(exc):
    # 입력값이 포함될 수 있는 외부 예외의 메시지는 출력하지 않는다.
    if isinstance(exc, (IntakeError, ProfileError)):
        return str(exc)
    if isinstance(exc, KeyError) and exc.args == ("VENFIT_B_PROFILE",):
        return "VENFIT_B_PROFILE에 설정 파일 경로를 지정하세요."
    if isinstance(exc, (zipfile.BadZipFile, zlib.error, EOFError)):
        return "ZIP을 읽을 수 없습니다. 원본에서 완료본을 다시 복사하세요."
    if isinstance(exc, RecursionError):
        return "JSON 중첩이 너무 깊습니다. 완료 기록과 ZIP 내부 자료의 구조를 확인하세요."
    if isinstance(exc, json.JSONDecodeError):
        return "입력 JSON 문법을 확인하세요. 완료 기록과 ZIP 내부 자료를 대조하세요."
    if isinstance(exc, UnicodeDecodeError):
        return "입력 문자를 읽을 수 없습니다. 배정표와 원문의 UTF-8 인코딩을 확인하세요."
    if isinstance(exc, csv.Error):
        return "CSV를 읽을 수 없습니다. 배정표와 ZIP 내부 대장의 열과 따옴표를 확인하세요."
    if isinstance(exc, OSError):
        return "파일 접근 실패. 입력 파일 위치와 출력 폴더의 쓰기 권한을 확인하세요."
    return "입력 형식 오류. 완료 기록과 배정표, ZIP 내부 자료의 필수 항목을 확인하세요."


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
        parser.exit(1, f"인수 실패 ({failure_reason(exc)})\n")
    print(json.dumps({"result": status, **stats}, ensure_ascii=False))


if __name__ == "__main__":
    main()
