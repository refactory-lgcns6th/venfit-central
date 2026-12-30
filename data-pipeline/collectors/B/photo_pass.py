"""Append a new revision after the existing v3.7 and v3.9 journals."""

import json

import image37
import repair33
from engine import digest, load, now, save, write
from product_cdn import KOM
from recovery import Paused
from resources32 import check_report, filehash

GENERATIONS = (
    ("photos37", "history37"),
    ("assets39", "history39"),
    ("assets391", "history391"),
    ("assets392", "history392"),
)


def check_delta(before, after):
    # No change to the product page, identity or any previously attempted asset.
    if len(before["records"]) != len(after["records"]) or {
        k: v for k, v in before.items() if k not in ("issues", "records", "status")
    } != {k: v for k, v in after.items() if k not in ("issues", "records", "status")}:
        raise ValueError("자료 보완 중 대장 기본 정보 변경")
    for a, b in zip(before["records"], after["records"], strict=False):
        if a == b:
            continue
        if a["status"] == "중복 참조" and a.get("sha256") is None:
            original = after["records"][a["same_as"] - 1]
            if dict(a, sha256=original.get("sha256")) == b:
                continue
        kind = a["kind"] if a["kind"] != "relative" else a.get("resource")
        if (
            kind not in ("image", "file")
            or b["kind"] != kind
            or not image37._pending(a)
            or any(
                a.get(k) != b.get(k)
                for k in (
                    "seq",
                    "parent",
                    "parent_seq",
                    "area",
                    "root",
                    "ref_id",
                    "same_as",
                    "method",
                    "body",
                )
            )
            or (kind == "file" and any(a.get(k) != b.get(k) for k in ("title", "languages")))
            or (a["kind"] == "relative" and a["url"] != b.get("original_path"))
            or (a["kind"] != "relative" and a["url"] != b["url"])
            or not image37._eligible(b)
        ):
            raise ValueError("기존 상품·첨부·사진 변경 감지")
    if repair33.successful(before) - repair33.successful(after):
        raise ValueError("원문 누락")
    return len(repair33.successful(after) - repair33.successful(before))


def check_saved(folder, path, expected):
    # Legacy photo commits remain immutable. A v3.9 report may build on one of them.
    chain = [
        (folder / f / path.name, folder / b / path.name)
        for f, b in GENERATIONS
        if (folder / f / path.name).exists()
    ]
    active = filehash(path)
    if not chain:
        if active != expected:
            raise ValueError("상품 대장 변경 · " + path.name)
        return False
    for i, (receipt, backup) in enumerate(chain):
        stamp = load(receipt)
        if expected != stamp["before"] or filehash(backup) != expected:
            raise ValueError("자료 보완 전 이력 불일치 · " + path.name)
        latest = i + 1 == len(chain)
        if latest and active == expected:
            if stamp.get("committed"):
                raise ValueError("보완 대장 원복 감지 · " + path.name)
            return False
        dest = path if latest else chain[i + 1][1]
        updated = load(dest)
        if (
            filehash(dest) != stamp["after"]
            or stamp["key"] != updated["product"]
            or check_delta(load(backup), updated) != stamp["added"]
        ):
            raise ValueError("자료 보완 대장 연결 오류 · " + path.name)
        expected = stamp["after"]
        if not stamp.get("committed"):
            if not latest:
                raise ValueError("미완료 보완 이력")
            finish(folder, receipt, stamp)
    return True


def first_receipt(folder, name):
    return next((folder / f / name for f, _ in GENERATIONS if (folder / f / name).exists()), None)


def finish(folder, receipt, stamp):
    save(
        folder / repair33.index(stamp["key"]),
        dict(
            stamp,
            decision="자료 보완" if stamp["added"] else "자료 점검",
            reason="기존 원문 보존 · 공개 상품 사진 및 첨부 대조",
            deferred=False,
        ),
    )
    save(receipt, dict(stamp, committed=True))


def commit(folder, path, raw, old, candidate):
    count = check_delta(old, candidate)
    repair33.validate(candidate, folder)
    check_report(candidate, folder, set(), [])
    new = json.dumps(candidate, ensure_ascii=False, indent=2).encode()
    if raw != path.read_bytes():
        raise ValueError("다른 상품 작업 발견")
    backup = folder / "history392" / path.name
    if backup.exists() and backup.read_bytes() != raw:
        raise ValueError("기존 보완 원본 충돌")
    write(backup, raw)
    stamp = dict(
        key=old["product"],
        added=count,
        before=digest(raw),
        after=digest(new),
        old=old["status"],
        new=candidate["status"],
        at=now(),
    )
    receipt = folder / "assets392" / path.name
    save(receipt, stamp)
    write(path, new)
    if filehash(path) != stamp["after"]:
        raise OSError("자료 보완 대장 저장 오류")
    finish(folder, receipt, stamp)
    return count


def batch(folder, rows, state, net, paused, tracker):
    changed = 0
    for i, r in enumerate(rows):
        if paused():
            raise Paused()
        key = r["item_key"]
        if not int(r["seconds"]):
            continue
        path = folder / "reports" / "komachine" / (key.split(":")[1] + ".json")
        if not path.is_file():
            continue
        stamp = load(folder / "assets392" / path.name, {})
        if stamp.get("committed"):
            continue
        raw = path.read_bytes()
        report = json.loads(raw)
        if report["product"] != key or report["root"] != r["source_url"]:
            raise ValueError("자료 처리 대상 변경")
        if report["records"][0]["status"] != "확보":
            continue
        if (
            tracker
            and any(map(image37._pending, report["records"]))
            and (i % 10 == 0 or not net.hosts[KOM].get("stop"))
        ):
            tracker.show("사진·첨부 점검 · " + key + " · 구간 " + str(i + 1) + "/" + str(len(rows)))
        net.photo_root = report["root"]
        try:
            candidate = image37.repair(folder, report, net)
        finally:
            net.photo_root = None
        if candidate == report:
            continue
        added = commit(folder, path, raw, report, candidate)
        state[key] = [candidate["status"], "대조 대기", " | ".join(candidate["issues"])[:500]]
        print("사진·첨부 보완", key, added, "건 ·", net.hosts[KOM].get("stop", ""), flush=True)
        changed += 1
    return changed
