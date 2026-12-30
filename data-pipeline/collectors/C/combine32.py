"""Transactional partial import for supplemental v3.5 stage archives."""

import csv
import io
import tempfile
import zipfile
from pathlib import Path

from engine import save, store, write
from resources32 import io_path
from seal35 import inspect_archive


def csvrows(raw):
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


def merge(archives, dest, base=None):
    from check_scope import write_check

    from collector import objects_for, summarize

    archives = [io_path(f) for f in archives]
    dest = io_path(Path(dest).resolve())
    if dest.exists():
        raise ValueError("새 병합 폴더를 지정하세요")
    if base is not None:
        raise ValueError("추가 수집 ZIP 전용 부분 병합만 지원합니다.")
    dest.parent.mkdir(exist_ok=True, parents=True)
    included = set()
    decisions = {}
    known = set()
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix="vf-merge-") as tmp:
        folder = Path(tmp) / "stage"
        folder.mkdir()
        for path in archives:
            with zipfile.ZipFile(path) as z:
                rows, reports = inspect_archive(z)
                if set(rows).intersection(decisions):
                    raise ValueError("진행표 상품 중복")
                if any(x["원문 대조"] == "복구 필요" for x in rows.values()):
                    raise ValueError("원문 복구 후 병합 필요")
                decisions.update(rows)
                for key, report in reports.items():
                    name = "reports/" + key.replace(":", "/") + ".json"
                    for rec in objects_for(report):
                        h = rec.get("sha256")
                        if h and h not in known:
                            if store(folder, z.read("objects/" + h[:2] + "/" + h)) != h:
                                raise ValueError("손상된 원문 " + h)
                            known.add(h)
                    write(folder / name, z.read(name))
                    included.add(key)
        if not included:
            raise ValueError("병합할 대장 없음")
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
                mode="추가 구간 부분 병합",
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
    print("추가 구간 부분 병합 · 전체 여부 미검증", dest, "원문 자동 통과", len(passed))
