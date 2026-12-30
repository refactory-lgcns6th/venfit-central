"""One local pass through pre-3.3 reports. Never edit a signed pilot archive."""

import csv
import io
import json
from pathlib import Path
from urllib.parse import urlsplit

from engine import OriginHold, digest, load, now, replayable_failure, save, write
from resources32 import check_report, filehash, view

GOOD = ("확보", "화면 틀")


def successful(r):
    return {
        (x["method"], x["url"], x["body"], x["sha256"])
        for x in r["records"]
        if x.get("status") in GOOD
    }


def validate(r, folder):
    rows = r["records"]
    if not rows or rows[0].get("url") != r["root"] or rows[0].get("kind") != "page":
        raise ValueError("기존 상세 원문 식별 실패")
    for i, x in enumerate(rows, 1):
        if x.get("seq") != i or x.get("root") != r["root"]:
            raise ValueError("원문 순번 또는 상품 주소 불일치")
        if i > 1:
            parent = x.get("parent_seq", 0)
            if (
                not 0 < parent < i
                or not x.get("parent")
                or rows[parent - 1].get("sha256") != x["parent"]
            ):
                raise ValueError("상위 자료 연결 불일치")
        if x.get("status") == "중복 참조":
            j = x.get("same_as", 0)
            if not 0 < j < i or any(
                rows[j - 1].get(k) != x.get(k) for k in ("url", "method", "body", "sha256")
            ):
                raise ValueError("중복 참조 연결 불일치")
        if x.get("status") in GOOD:
            h = x["sha256"]
            if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
                raise ValueError("원문 식별값 형식")
            if (folder / "objects" / h[:2] / h).stat().st_size != x.get("bytes"):
                raise ValueError("원문 길이 불일치")


def archives(folder):
    base = folder.parent.parent
    return [
        z
        for sub in ("results_v33", "results_v32", "results_v31", "results")
        for z in sorted((base / sub).glob("Venfit_" + folder.name + "_*.zip"))
    ]


def index(key):
    site, pid = key.split(":")
    return Path("repair33") / site / (pid + ".json")


def receipt(folder, key):
    row = load(folder / index(key))
    if not row:
        return None
    site, pid = key.split(":")
    path = folder / "reports" / site / (pid + ".json")
    installed = filehash(path) if path.is_file() else ""
    if row.get("intent") and installed == row["intent"]["after"]:
        # A crash after replacing the report may leave only the pending receipt.
        row.update(row.pop("intent"), deferred=False)
    if installed != row.get("after"):
        row.update(
            decision="검토 필요",
            added=0,
            new="대장 확인",
            after=installed,
            reason="저장 대장 해시 불일치",
        )
    return row


def audit_bytes(folder, keys):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "상품",
            "보완 결과",
            "추가 원문",
            "이전 상태",
            "보완 후 상태",
            "이전 대장 SHA256",
            "결과 대장 SHA256",
            "점검 시각",
            "사유",
        ]
    )
    for key in sorted(keys):
        row = receipt(folder, key)
        if not row:
            continue
        cells = [
            key,
            row["decision"],
            row["added"],
            row["old"],
            row["new"],
            row["before"],
            row["after"],
            row["at"],
            row["reason"],
        ]
        w.writerow(
            [
                "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
                for v in cells
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


def audit_csv(folder, keys):
    return view(folder / "repairs.csv", audit_bytes(folder, keys))


def pending(folder, old, raw):
    if old.get("collector_version") == "3.3":
        return False
    record = load(folder / index(old["product"]), {})
    return record.get("after") != digest(raw) or record.get("deferred", False)


def repair(folder, path, worker, net, old, raw):
    """An improved report is committed only after the original is archived."""
    key = old["product"]
    previous = digest(raw)
    row = dict(
        before=previous, after=previous, added=0, old=old["status"], new=old["status"], at=now()
    )

    def record(verdict, reason="", deferred=False):
        row.update(decision=verdict, reason=reason[:360], deferred=deferred)
        save(folder / index(key), row)
        print("기존 자료 대조", key, verdict, "추가", row["added"], reason[:120], flush=True)
        return old

    if old.get("owner") != folder.name:
        raise ValueError("이전 보고서 담당 불일치")
    lock = net.hosts.get(urlsplit(old["root"]).hostname, {})
    if lock.get("stop") or lock.get("inflight"):
        reason = lock.get("stop") or "전송 미종료"
        prior = load(folder / index(key), {})
        if (
            prior.get("after") == previous
            and prior.get("decision") == "보류"
            and prior.get("reason") == reason[:360]
        ):
            return old
        return record("보류", reason, True)
    try:
        check_report(old, folder, set(), archives(folder))
        validate(old, folder)
    except (KeyError, ValueError, TypeError, FileNotFoundError) as exc:
        return record("복구 필요", str(exc), True)
    root = old["records"][0]
    if folder.name == "B" and key.startswith("komachine:"):
        # This release resumes the unattempted detail pages. A pre-3.3
        # report is immutable, even when the CDN or the old receipt is held.
        if root.get("status") != "확보":
            return record("보류", "기존 코머신 상품 원문 확인 필요 · 자동 재요청 제외")
        return record("기존 유지", "코머신 기존 원문 무결성 검사 · 재요청·대장 변경 없음")
    if root.get("status") not in GOOD and not replayable_failure(root, net):
        return record("보류", str(root.get("reason") or "자동 재요청 근거 없음"))
    try:
        candidate = worker.collect(old["root"], stage=2, replay=old, publish=False)
        if any(candidate[k] != old[k] for k in ("owner", "product", "root")):
            raise ValueError("재분석 상품 불일치")
        validate(candidate, folder)
        before = successful(old)
        after = successful(candidate)
        if not before.issubset(after):
            return record(
                "기존 유지", "기존 정상 원문 중 재구성되지 않은 자료가 있어 변경하지 않음"
            )
        added = after - before
        if not added:
            issues = candidate.get("issues", [])
            return record("기존 유지", " | ".join(issues) or "추가로 확보한 원문 없음")
        check_report(candidate, folder, set(), [])
    except OriginHold as exc:
        return record("보류", str(exc), True)
    except (TypeError, KeyError, ValueError, IndexError, AttributeError) as exc:
        return record("검토 필요", type(exc).__name__ + " " + str(exc))
    # Keep the old report byte-for-byte, then replace this one report atomically.
    site, pid = key.split(":")
    history = folder / "history" / site / pid / (previous + ".json")
    if history.exists():
        if history.read_bytes() != raw:
            raise ValueError("이력 파일 손상 · " + key)
    else:
        write(history, raw)
    if path.read_bytes() != raw:
        raise ValueError("보완 중 원본 대장이 변경됨 · " + key)
    candidate["repair33"] = dict(previous=previous, at=now(), added=len(added))
    data = json.dumps(candidate, ensure_ascii=False, indent=2).encode()
    result = dict(
        decision="보완",
        added=len(added),
        after=digest(data),
        new=candidate["status"],
        reason="원문 추가 또는 기존 응답 재판독",
    )
    row.update(decision="반영 대기", deferred=True, reason="대장 저장 확인 필요", intent=result)
    save(folder / index(key), row)
    write(path, data)
    if filehash(path) != result["after"]:
        raise OSError("보완 대장 저장 검증 실패 · " + key)
    row.update(row.pop("intent"), deferred=False)
    save(folder / index(key), row)
    print("기존 자료 보완", key, "추가", len(added), flush=True)
    return candidate
