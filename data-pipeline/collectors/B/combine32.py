"""Local, transactional import. Complete merges require the exact 16 work areas plus 7 pilot ZIPs."""

import csv
import io
import json
import tempfile
import zipfile
from pathlib import Path

from deployment import validate
from engine import digest, identity, load, save, store, write
from resources32 import filehash


def expected(base, archives):
    data = load(base / "input/pilot.json")
    expected_files = {name: None for name in data["archives"]}
    for person, rows in validate(base / "input", load(base / "policy.json")).items():
        for num in range(1, 5):
            part = [x for x in rows if int(x["stage"]) == num]
            name = f"Venfit_{person}_{num:02}_{int(part[0]['position']):04}-{int(part[-1]['position']):04}.zip"
            expected_files[name] = {x["item_key"]: x for x in part}
    got = {p.name for p in archives}
    if got != set(expected_files) or len(archives) != len(expected_files):
        raise ValueError(
            "최종 병합은 16개 구간과 7개 실측 ZIP 필요 · 누락 "
            + str(sorted(set(expected_files) - got))
            + " · 기타 "
            + str(sorted(got - set(expected_files)))
        )
    return expected_files, data


def csvrows(raw):
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


def merge(archives, dest, base=None):
    from check_scope import write_check

    from collector import objects_for, summarize
    from collector import report_row as report_row

    archives = [Path(f) for f in archives]
    dest = Path(dest).resolve()
    if dest.exists():
        raise ValueError("새 병합 폴더를 지정하세요")
    plan, ledger = expected(base, archives) if base else ({}, {})
    pilots = ledger if base else load(Path(__file__).resolve().parent / "input/pilot.json", {})
    prior_rows = {}
    dest.parent.mkdir(exist_ok=True, parents=True)
    included = set()
    decisions = {}
    pending = {}
    known = set()
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix="vf-merge-") as tmp:
        folder = Path(tmp) / "stage"
        folder.mkdir()
        for path in archives:
            planned = plan.get(path.name)
            pilot = path.name in pilots.get("archives", {})
            if pilot and filehash(path) != pilots["archives"][path.name]:
                raise ValueError("실측 ZIP 판본 불일치 " + path.name)
            with zipfile.ZipFile(path) as z:
                if len(z.namelist()) != len(set(z.namelist())):
                    raise ValueError("중복 ZIP 항목")
                entries = {}
                bundle_keys = set()
                if planned is not None or "integrity.json" in z.namelist():
                    seal = json.loads(z.read("integrity.json"))
                    if seal.get("version") not in (
                        ("3.3",) if planned is not None else ("3.2", "3.3")
                    ) or set(seal["files"]) != set(z.namelist()) - {"integrity.json"}:
                        raise ValueError("구간 파일 목록 변경")
                    for n, h in seal["files"].items():
                        if n.startswith("objects/"):
                            if n != "objects/" + h[:2] + "/" + h:
                                raise ValueError("원문 목록 오류 " + n)
                        elif digest(z.read(n)) != h:
                            raise ValueError("구간 파일 손상 " + n)
                if "progress.csv" in z.namelist():
                    for item in csvrows(z.read("progress.csv")):
                        key = item["상품"]
                        if key in entries or key in (prior_rows if pilot else decisions):
                            raise ValueError("진행표 상품 중복 " + key)
                        if planned is not None:
                            row = planned[key]
                            if (
                                item["담당"] != row["assignee"]
                                or item["상품 URL"] != row["source_url"]
                                or item["순번"] != row["position"]
                                or item["차수"] != ("긴급" if row["wave"] == "1" else "후속")
                            ):
                                raise ValueError("진행표 배정 불일치 " + key)
                            if item["원문 대조"] == "복구 필요":
                                raise ValueError("원문 복구 후 병합 필요 " + key)
                        entries[key] = item
                    # Pilot archives have their own older progress tables. Their raw
                    # reports are authoritative, but the 3.3 schedule owns each row.
                    (prior_rows if pilot else decisions).update(entries)
                if planned is not None and set(entries) != set(planned):
                    raise ValueError("구간 진행표 누락 " + path.name)
                for name in z.namelist():
                    if not name.startswith("reports/") or not name.endswith(".json"):
                        continue
                    raw = z.read(name)
                    r = json.loads(raw)
                    site, pid, owner, _ = identity(r["root"])
                    k = site + ":" + pid
                    if (
                        k in included
                        or k != r["product"]
                        or name != "reports/" + site + "/" + pid + ".json"
                    ):
                        raise ValueError("상품 중복 또는 식별 오류 " + k)
                    if owner and r["owner"] != owner:
                        raise ValueError("담당 오류 " + k)
                    if pilot:
                        reference = pilots["reports"][k]
                        if reference["archive"] != path.name or reference[
                            "report_sha256"
                        ] != digest(raw):
                            raise ValueError("실측 대장 불일치 " + k)
                    if planned is not None and (
                        k not in planned
                        or planned[k]["source_url"] != r["root"]
                        or int(planned[k]["seconds"]) <= 0
                    ):
                        raise ValueError("배정 외 상품 " + k)
                    records = r["records"]
                    if not records or records[0]["url"] != r["root"]:
                        raise ValueError("최상위 원문 오류 " + k)
                    for i, rec in enumerate(records, 1):
                        if rec.get("seq") != i or rec.get("root") != r["root"]:
                            raise ValueError("순번 또는 원문 경로 오류 " + k)
                        if i > 1:
                            parent = rec.get("parent_seq", 0)
                            if (
                                not 0 < parent < i
                                or not rec.get("parent")
                                or records[parent - 1].get("sha256") != rec["parent"]
                            ):
                                raise ValueError("상위 원문 연결 오류 " + k)
                        if rec.get("status") == "중복 참조":
                            same = rec.get("same_as", 0)
                            if not 0 < same < i or any(
                                records[same - 1].get(a) != rec.get(a)
                                for a in ("url", "sha256", "method", "body")
                            ):
                                raise ValueError("중복 원문 연결 오류 " + k)
                    for rec in objects_for(r):
                        h = rec.get("sha256")
                        if not h:
                            if rec.get("status") in ("확보", "화면 틀"):
                                raise ValueError("원문 식별값 누락 " + k)
                            continue
                        if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
                            raise ValueError("파일 식별값 오류")
                        obj = "objects/" + h[:2] + "/" + h
                        if obj not in z.NameToInfo:
                            raise ValueError("참조 원문 누락 " + k)
                        if ("bytes" in rec or rec.get("status") in ("확보", "화면 틀")) and rec.get(
                            "bytes"
                        ) != z.getinfo(obj).file_size:
                            raise ValueError("원문 길이 불일치 " + k)
                        if h not in bundle_keys:
                            body = z.read(obj)
                            if digest(body) != h:
                                raise ValueError("원문 손상 " + k)
                            bundle_keys.add(h)
                            if h not in known:
                                store(folder, body)
                                known.add(h)
                    included.add(k)
                    pending[k] = r["status"]
                    write(folder / name, raw)
                if planned is not None:
                    for k, item in entries.items():
                        if k in ledger["reports"] or int(planned[k]["seconds"]) == 0:
                            continue
                        if k not in included and item["원문 수집"] != "요청 보류":
                            raise ValueError("보고서 누락 " + k)
                        if k in included and item["원문 수집"] != pending[k]:
                            raise ValueError("원문 판정 충돌 " + k)
        if not base:
            for key, row in prior_rows.items():
                if key in included:
                    decisions.setdefault(key, row)
        if not included:
            raise ValueError("병합할 대장 없음")
        if base and (len(decisions) != 5000 or not set(ledger["reports"]).issubset(included)):
            raise ValueError("전체 5,000건 또는 기존 실측 원문 누락")
        summarize(folder)
        checks = write_check(folder)
        by_key = {x["key"]: x for x in checks}
        if set(by_key) != included:
            raise ValueError("검사 건수 불일치")
        prior = csvrows((folder / "summary.csv").read_bytes())
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(list(prior[0]) + ["원문 대조", "구간 원문 대조", "대조 사유"])
        for item in prior:
            k = item["상품"]
            v = by_key[k]
            w.writerow(
                list(item.values())
                + [
                    v["verdict"],
                    decisions.get(k, {}).get("원문 대조", "대장만 전달"),
                    " | ".join(v["issues"] + v["errors"])[:1200],
                ]
            )
        write(folder / "summary.csv", buf.getvalue().encode("utf-8-sig"))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["상품", "담당", "차수", "원문 수집", "구간 대조", "구간 사유", "병합 대조"])
        for k, row in sorted(decisions.items()):
            w.writerow(
                [
                    k,
                    row["담당"],
                    row["차수"],
                    row["원문 수집"],
                    row["원문 대조"],
                    row["사유"],
                    by_key.get(k, {}).get("verdict", "보고서 없음"),
                ]
            )
        write(folder / "coverage.csv", buf.getvalue().encode("utf-8-sig"))
        passed = {k for k, v in by_key.items() if v["verdict"] == "자동 검사 이상 없음"}
        urgent = sum(decisions.get(k, {}).get("차수") == "긴급" for k in passed)
        save(
            folder / "merge.json",
            dict(
                mode="전체 배정 대조" if base else "부분 병합",
                assigned=len(decisions),
                reports=len(included),
                passed=len(passed),
                urgent_passed=urgent,
                urgent_shortfall=max(0, 2000 - urgent),
                shortfall=max(0, 5000 - len(passed)),
            ),
        )
        if dest.exists():
            raise ValueError("병합 폴더가 이미 사용 중입니다.")
        folder.rename(dest)
    print(
        "전체 배정 병합" if base else "부분 병합 · 전체 여부 미검증",
        dest,
        "원문 자동 통과",
        len(passed),
    )
