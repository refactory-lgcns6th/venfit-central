"""AC35 B 1구간 전용. seal35의 무결성·대장 검사와 신규 배정 대조 규칙을 사용한다."""

import csv
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from urllib.parse import urlsplit

from lxml import html

from .source_profile import load_profile

STAGE = "AC35_B_01_0001-0100"
ARCHIVE = f"Venfit_{STAGE}.zip"
COUNT = 100
REQUIRED = {
    "summary.csv",
    "references.csv",
    "scope.csv",
    "gaps.csv",
    "progress.csv",
    "repairs.csv",
    "integrity.json",
}
COLUMNS = ["담당", "순번", "차수", "상품", "품목군", "검수 후보", "상품 URL"]


class IntakeError(ValueError):
    """원문을 포함하지 않는 검증 오류."""


def check(ok, message):
    if not ok:
        raise IntakeError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def strict(raw):
    def pairs(items):
        result = dict(items)
        check(len(result) == len(items), "JSON 키 중복")
        return result

    return json.loads(raw, object_pairs_hook=pairs)


def table(raw):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    names = reader.fieldnames
    check(names and all(names) and len(names) == len(set(names)), "CSV 열 이름 오류")
    rows = list(reader)
    check(all(None not in x and None not in x.values() for x in rows), "CSV 열 수 오류")
    return rows


def indexed(rows, *columns):
    keys = {tuple(x[k] for k in columns): x for x in rows}
    check(len(keys) == len(rows), "대장 키 중복")
    return keys


def roster(assignment, progress, meta, done, profile):
    candidates = [x for x in table(assignment) if x["몰"] == profile.source][:COUNT]
    check(len(candidates) == len(progress) == COUNT, "배정 수량 오류")
    expected = []
    for i, x in enumerate(candidates, 1):
        key, url, group = x["상품 키"], x["원문 URL"], x["품목군"]
        check(
            re.fullmatch(rf"{profile.source}:[0-9]+", key)
            and urlsplit(url).scheme in {"http", "https"}
            and urlsplit(url).hostname == profile.host
            and url.rstrip("/").endswith("/" + key.split(":")[1]),
            "배정 상품 식별 오류. 설정 host와 배정표의 원문 주소, 상품 키를 대조하세요.",
        )
        if group.lstrip().startswith(("=", "+", "-", "@")):
            group = "'" + group
        expected.append(["B", str(i), "후속", key, group, "", url])
    check([[x[k] for k in COLUMNS] for x in progress] == expected, "배정과 진행표 불일치")
    keys = [x["상품"] for x in progress]
    check(len(set(keys)) == COUNT and len({x["상품 URL"] for x in progress}) == COUNT, "배정 중복")
    fingerprint = digest(json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode())
    check(
        type(meta["stage"]) is int
        and meta
        == {
            "owner": "B",
            "stage": 1,
            "keys": keys,
            "held": [],
            "damaged": [],
            "roster_sha256": fingerprint,
        },
        "구간 또는 배정 해시 오류",
    )
    check(
        done["damaged"] == []
        and done["state"]
        == {x["상품"]: [x["원문 수집"], x["원문 대조"], x["사유"]] for x in progress},
        "완료 기록과 진행표 불일치",
    )
    return keys


def read_archive(raw, profile):
    # 이 구간은 207개 파일, 해제 후 약 13 MB. 경로를 디스크에 직접 풀지 않는다.
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = z.namelist()
        check(
            len(names) == len(set(names)) == len(REQUIRED) + 2 * COUNT and set(names) >= REQUIRED,
            "ZIP 파일 누락·중복",
        )
        check(
            sum(i.file_size for i in z.infolist()) <= 32 * 1024**2,
            "ZIP 해제 크기 초과. 해제 후 32 MiB 이하인 1구간 완료본을 사용하세요.",
        )
        seal = strict(z.read("integrity.json"))
        check(
            seal["version"] == "3.3" and set(seal["files"]) == set(names) - {"integrity.json"},
            "ZIP 무결성 목록 오류",
        )
        files = {}
        for name, h in seal["files"].items():
            check(
                name in REQUIRED
                or re.fullmatch(rf"reports/{profile.source}/[0-9]+\.json", name)
                or (re.fullmatch("[0-9a-f]{64}", h) and name == f"objects/{h[:2]}/{h}"),
                "ZIP 경로 오류",
            )
            data = z.read(name)
            check(digest(data) == h, "ZIP 내부 해시 불일치")
            files[name] = data
    return files, seal["supplement"]


def check_report(item, report, scope, summary, refs, files, profile):
    key, url = item["상품"], item["상품 URL"]
    records = report["records"]
    check(
        report["product"] == key
        and report["owner"] == summary["담당"] == "B"
        and report["root"] == scope["URL"] == url
        and report["status"]
        == item["원문 수집"]
        == scope["수집기 판정"]
        == summary["상태"]
        == "부분 확보"
        and item["원문 대조"] == scope["대조 판정"] == "대조 필요"
        and item["규격 추출"] == "미실시",
        "상품 정보 또는 수집 상태 불일치",
    )
    check(
        records
        and str(len(records)) == summary["참조포함"]
        and str(len(report["issues"])) == summary["문제수"]
        and report["finished"] == summary["기록시점"]
        and not report["public"]
        and not report.get("public_sources"),
        "상품 집계 오류",
    )
    for i, rec in enumerate(records, 1):
        row = refs.pop((key, str(i)))
        check(rec["seq"] == i and rec["root"] == url, "참조 순서 오류")
        check(isinstance(rec.get("url"), str) and rec["url"].strip(), "참조 URL 누락")
        # 미확보 이미지의 JSON null은 CSV에서 빈 문자열이다.
        for attr, col in (
            ("kind", "분류"),
            ("status", "상태"),
            ("url", "URL"),
            ("sha256", "SHA256"),
            ("parent_seq", "상위순번"),
            ("parent", "상위 해시"),
        ):
            value = rec.get(attr)
            check(
                row[col] == ("" if value is None else str(value)),
                f"참조 대장 불일치. {col} 열을 보고서와 대조하세요.",
            )
        if i == 1:
            check(
                rec["kind"] == "page"
                and rec["status"] == "확보"
                and rec["url"] == url
                and not row["상위순번"]
                and not row["상위 해시"]
                and row["실제 형식"] == "HTML"
                and row["HTTP"] == "200"
                and row["관측 시각"]
                and row["관측 시각"] == rec["recorded"],
                "본문 참조 오류",
            )
            h = rec["sha256"]
            path = f"objects/{h[:2]}/{h}"
            check(
                scope["최초 원문 해시"] == h
                and row["저장경로"] == path
                and path in files
                and len(files[path]) == rec["bytes"] == int(row["바이트"]),
                "본문 연결 또는 길이 오류",
            )
            page = html.fromstring(files[path].decode("utf-8-sig"))
            scripts = page.xpath("//script[@id=$sid]/text()", sid=profile.script_id)
            check(
                len(scripts) == 1 and profile.product_id(strict(scripts[0])) == key.split(":")[1],
                "HTML 상품 ID 불일치. 설정 script_id와 id_path를 원문 구조와 대조하세요.",
            )
            row["통합경로"] = path + ".html"
            continue
        check(
            (rec["kind"], rec["status"])
            in {
                ("image", "보류"),
                ("image", "중복 참조"),
                ("relative", "주소 확인"),
                ("http_only", "주소 확인"),
            }
            and not row["SHA256"]
            and not row["저장경로"],
            "지원하지 않는 추가 원문",
        )
        parent = rec["parent_seq"]
        check(
            0 < parent < i and rec["parent"] and records[parent - 1]["sha256"] == rec["parent"],
            "상위 참조 오류. 참조 대장의 상위순번과 상위 해시를 보고서와 대조하세요.",
        )
        if rec["status"] == "중복 참조":
            same = rec["same_as"]
            check(
                0 < same < i
                and all(
                    records[same - 1].get(k) == rec.get(k)
                    for k in ("url", "sha256", "method", "body")
                ),
                "중복 참조 오류",
            )
    return records[0]["sha256"]


def validate(archive, completion, assignment):
    done = strict(completion)
    check(
        digest(archive) == done["zip_hash"],
        "완료 기록의 ZIP 해시 불일치. 같은 구간의 ZIP과 완료 기록을 다시 복사하세요.",
    )
    profile = load_profile()
    files, meta = read_archive(archive, profile)
    progress = table(files["progress.csv"])
    keys = roster(assignment, progress, meta, done, profile)
    scope = indexed(table(files["scope.csv"]), "상품")
    summary = indexed(table(files["summary.csv"]), "상품")
    check(set(scope) == set(summary) == {(k,) for k in keys}, "대조표 상품 불일치")
    rows = table(files["references.csv"])
    check(rows and not {"통합경로", "출처"}.intersection(rows[0]), "참조 열 오류")
    refs = indexed(rows, "상품", "순번")
    objects = {}
    for item in progress:
        key = item["상품"]
        report = strict(files["reports/" + key.replace(":", "/") + ".json"])
        h = check_report(item, report, scope[(key,)], summary[(key,)], refs, files, profile)
        path = f"objects/{h[:2]}/{h}"
        objects[path + ".html"] = files[path]
    check(not refs and len(objects) == COUNT, "미연결 참조 또는 본문 중복")
    stats = {
        "products": len(keys),
        "partial": len(keys),
        "references": len(rows),
        "objects": len(objects),
        "bytes": sum(map(len, objects.values())),
        "statuses": dict(Counter(x["상태"] for x in rows)),
    }
    return progress, rows, objects, stats
