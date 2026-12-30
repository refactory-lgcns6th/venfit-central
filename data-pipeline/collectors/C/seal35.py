"""Supplement ZIP checks shared by the finalizer and the partial importer."""

import csv
import io
import json
from pathlib import Path

from deployment import OWNERS
from engine import digest, identity

CORE = Path(__file__).resolve().parent
PROGRESS = [
    "담당",
    "순번",
    "차수",
    "상품",
    "품목군",
    "원문 수집",
    "원문 대조",
    "규격 추출",
    "사유",
    "검수 후보",
    "상품 URL",
]
COLUMNS = ["담당", "순번", "차수", "상품", "품목군", "검수 후보", "상품 URL"]
REQUIRED = {
    "summary.csv",
    "references.csv",
    "scope.csv",
    "gaps.csv",
    "progress.csv",
    "repairs.csv",
    "integrity.json",
}


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def strict(raw):
    def pairs(items):
        data = dict(items)
        check(len(items) == len(data), "대장 또는 무결성 파일의 JSON 키 중복")
        return data

    return json.loads(raw, object_pairs_hook=pairs)


def table(raw, header=None):
    r = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    check(
        r.fieldnames
        and len(set(r.fieldnames)) == len(r.fieldnames)
        and (not header or r.fieldnames == header),
        "구간 CSV 머리글 오류",
    )
    rows = list(r)
    check(all(None not in x and None not in x.values() for x in rows), "구간 CSV 열 수 오류")
    return rows


def indexed(raw):
    rows = table(raw)
    by_key = {x["상품"]: x for x in rows}
    check(len(by_key) == len(rows), "대조표 상품 중복")
    return by_key


def roster(rows):
    return digest(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode())


def assigned(batch):
    def safe(s):
        return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s

    return [
        [
            r["assignee"],
            r["position"],
            "긴급" if r["wave"] == "1" else "후속",
            r["item_key"],
            safe(r["group"]),
            safe(r["sample"]),
            r["source_url"],
        ]
        for r in batch
    ]


def supplement(batch, stage, state):
    keys = [r["item_key"] for r in batch]
    return dict(
        owner=batch[0]["assignee"],
        stage=stage,
        keys=keys,
        held=[k for k in keys if state[k][0] == "요청 보류"],
        damaged=[k for k in keys if state[k][0] == "원문 검증 실패"],
        roster_sha256=roster(assigned(batch)),
    )


def progress(z, meta):
    owner, stage = meta["owner"], meta["stage"]
    check(
        owner in ("A", "C") and type(stage) is int and 1 <= stage <= 99,
        "추가 구간 담당 또는 차수 오류",
    )
    rows = table(z.read("progress.csv"), PROGRESS)
    keys = [r["상품"] for r in rows]
    check(
        keys and keys == meta["keys"] and len(set(keys)) == len(keys),
        "구간 진행표 누락·중복 또는 순서 오류",
    )
    check(
        [r["상품"] for r in rows if r["원문 수집"] == "요청 보류"] == meta["held"]
        and [r["상품"] for r in rows if r["원문 수집"] == "원문 검증 실패"] == meta["damaged"],
        "구간 보류 또는 복구 목록 오류",
    )
    projection = [[row[k] for k in COLUMNS] for row in rows]
    check(roster(projection) == meta["roster_sha256"], "구간 진행표와 배정 정보 불일치")
    source = CORE / "input" / (owner + ".csv")
    if source.is_file():
        # If the official assignment is present, do not rely on archive-provided row counts.
        manifest = strict((CORE / "input/manifest.json").read_bytes())
        raw = source.read_bytes()
        check(digest(raw) == manifest["files"][owner], "추가 배정표 변경")
        expected = [r for r in table(raw) if int(r["stage"]) == stage]
        check(projection == assigned(expected), "원본 배정과 구간 진행표 불일치")
    start = int(rows[0]["순번"])
    check(start > 0, "구간 시작 위치 오류")
    name = Path(z.filename).name
    if name.startswith("Venfit_"):
        label = f"Venfit_AC35_{owner}_{stage:02}_{start:04}-{start + len(rows) - 1:04}"
        check(name in (label + ".zip", label + ".part"), "추가 구간 파일명 불일치")
    for pos, row in enumerate(rows, start):
        site, pid, who, _ = identity(row["상품 URL"])
        check(
            row["순번"] == str(pos)
            and row["상품"] == site + ":" + pid
            and row["담당"] == owner == who == OWNERS.get(site)
            and row["차수"] == ("긴급" if stage < 4 else "후속")
            and row["규격 추출"] == "미실시",
            "진행표 상품 식별 또는 담당 오류",
        )
        for raw, verdict in (("요청 보류", "보류"), ("원문 검증 실패", "복구 필요")):
            check(
                (row["원문 수집"] == raw) == (row["원문 대조"] == verdict), "진행표 보류 판정 오류"
            )
    return {r["상품"]: r for r in rows}


def graph(report, item, scope, summary, z, linked):
    key = item["상품"]
    root = item["상품 URL"]
    records = report["records"]
    check(
        report["product"] == key
        and report["owner"] == item["담당"] == summary["담당"]
        and report["root"] == root == scope["URL"]
        and report["status"] == item["원문 수집"] == scope["수집기 판정"] == summary["상태"]
        and item["원문 대조"] == scope["대조 판정"],
        "대장과 진행표·대조표 불일치 " + key,
    )
    check(
        records
        and records[0]["url"] == root
        and records[0]["kind"] == "page"
        and scope["최초 원문 해시"] == (records[0].get("sha256") or "")
        and str(len(records)) == summary["참조포함"]
        and str(len(report["issues"])) == summary["문제수"]
        and report["finished"] == summary["기록시점"],
        "상품 원문 또는 집계 불일치 " + key,
    )
    check(
        not report["public"] and not report.get("public_sources"),
        "추가 구간에 미배정 외부 자료 포함",
    )
    status = (
        "미확보"
        if records[0]["status"] != "확보"
        else "부분 확보"
        if report["issues"]
        or any(
            x["status"] in ("주소만 발견", "링크 검토", "주소 확인", "대체본 미확보")
            for x in records
        )
        else "발견 자료 확보·대조 전"
    )
    check(report["status"] == status, "대장 판정과 원문 상태 불일치 " + key)
    for i, x in enumerate(records, 1):
        check(x["seq"] == i and x["root"] == root, "대장 원문 순번 또는 상세 주소 오류 " + key)
        if i > 1:
            parent = x.get("parent_seq", 0)
            check(
                0 < parent < i
                and x.get("parent")
                and records[parent - 1].get("sha256") == x["parent"],
                "상위 원문 연결 오류 " + key,
            )
        if x["status"] == "중복 참조":
            same = x.get("same_as", 0)
            check(
                0 < same < i
                and all(
                    records[same - 1].get(k) == x.get(k)
                    for k in ("url", "sha256", "method", "body")
                ),
                "중복 원문 연결 오류 " + key,
            )
        h = x.get("sha256")
        if not h:
            check(x["status"] not in ("확보", "화면 틀"), "원문 식별값 누락 " + key)
            continue
        linked.add(h)
        obj = "objects/" + h[:2] + "/" + h
        check(obj in z.NameToInfo, "참조 원문 누락 " + key)
        if "bytes" in x or x["status"] in ("확보", "화면 틀"):
            check(x.get("bytes") == z.getinfo(obj).file_size, "원문 길이 오류 " + key)


def inspect_archive(z, expected=None):
    names = z.namelist()
    check(
        REQUIRED.issubset(names) and len(names) == len(set(names)), "결과 ZIP 파일 누락 또는 중복"
    )
    seal = strict(z.read("integrity.json"))
    check(
        seal.get("version") == "3.3"
        and set(seal["files"]) == set(names) - {"integrity.json"}
        and isinstance(seal.get("supplement"), dict),
        "추가 구간 무결성 목록 오류",
    )
    objects = set()
    reports = {}
    for name, h in seal["files"].items():
        raw = z.read(name)
        check(digest(raw) == h, "결과 ZIP 해시 오류 " + name)
        if name.startswith("objects/"):
            check(name == "objects/" + h[:2] + "/" + h, "원문 저장 경로 오류")
            objects.add(h)
        elif name.startswith("reports/"):
            report = strict(raw)
            key = report["product"]
            check(
                name == "reports/" + key.replace(":", "/") + ".json" and key not in reports,
                "대장 중복 또는 식별 오류",
            )
            reports[key] = report
        else:
            check(name in REQUIRED or name == "wiki_images.html", "추가 구간에 예상 외 파일 포함")
    meta = seal["supplement"]
    items = progress(z, meta)
    scope = indexed(z.read("scope.csv"))
    summary = indexed(z.read("summary.csv"))
    active = set(items) - set(meta["held"]) - set(meta["damaged"])
    check(
        active == set(reports) == set(scope) == set(summary)
        and (expected is None or active == set(expected)),
        "구간별 배정과 실제 대장 목록 불일치",
    )
    linked = set()
    for key, r in reports.items():
        graph(r, items[key], scope[key], summary[key], z, linked)
    check(objects == linked, "결과 ZIP 연결 원문 누락 또는 미참조 원문")
    return items, reports
