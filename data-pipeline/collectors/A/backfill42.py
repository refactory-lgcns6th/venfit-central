"""Restore verified buyKOREA images and previously unattempted attachments."""

import json
import re
from urllib.parse import urlsplit

from deployment import CDN
from engine import (
    Collector,
    LocalInterrupt,
    OriginHold,
    _disk,
    buy_attachment,
    digest,
    get,
    inspect,
    key_for,
    now,
    response_limit,
    save,
    store,
    write,
)
from engine import load as load
from recovery import Paused
from repair33 import successful, validate
from resources32 import check_report
from sites import discover, identity


def _held(row, state):
    if (
        row.get("kind") != "image"
        or row.get("status") != "보류"
        or row.get("sha256")
        or row.get("blocked")
        or row.get("method") != "GET"
        or row.get("body") != ""
    ):
        return False
    u = urlsplit(row["url"])
    if (
        u.scheme != "https"
        or u.netloc != CDN
        or u.fragment
        or not u.path.startswith(("/images/files_new/mp/gd/", "/images/namo/"))
    ):
        return False
    key = digest(row["url"].encode())
    if key in state.get("skip", {}):
        return False
    reason = row.get("reason", "")
    if row.get("http") == 504:
        return reason == "HTTP 504" and key == state.get("migration42", {}).get("resume_hash")
    if row.get("http") is not None or row.get("previous_http") or row.get("prior_timeout"):
        return False
    return reason == "중단 잠금 " + CDN or bool(
        re.fullmatch(re.escape(CDN) + r" · HTTP 504 \d{4}-\d\d-\d\dT[0-9:.+Z-]+", reason)
    )


def _evidence(folder, doc, pending):
    # Re-extract the URL from the byte-verified, original parent.
    checked = {}
    for row in pending:
        seq = row["parent_seq"]
        parent = doc["records"][seq - 1]
        if parent.get("http") != 200 or parent.get("status") != "확보":
            continue
        if seq not in checked:
            raw = get(folder, parent["sha256"])
            refs, _ = discover(doc["root"], dict(parent), raw)
            checked[seq] = {
                (x["kind"], x["url"], x["area"])
                for x in refs
                if x["kind"] in ("image", "file") and x["method"] == "GET" and x["body"] == ""
            }
        if (row["kind"], row["url"], row["area"]) in checked[seq]:
            yield row


def _decoded(data, mime, url, kind):
    if kind == "file":
        return inspect(kind, data, mime, url)
    # The generic inspector also accepts PDF pages. Only raster dimensions
    # from image decoding qualify here, including when reusing a cache.
    attrs = inspect("image", data, mime, url)
    size = attrs.get("size")
    if (
        not isinstance(size, (tuple, list))
        or len(size) != 2
        or not all(type(n) is int and n > 0 for n in size)
    ):
        raise ValueError("검증된 이미지 크기 없음")
    return attrs


def _asset(folder, row, worker, net, doc):
    url = row["url"]
    host = urlsplit(url).hostname
    state = net.hosts[host]
    token = digest(url.encode())
    if token in getattr(net, "prior_files", {}) or token in state.get("skip", {}):
        return None
    job = {
        k: row[k]
        for k in ("method", "area", "url", "body", "kind", "root", "seq", "parent", "parent_seq")
    }
    key = key_for(job, doc["product"])
    cache = worker.cache / key[:2] / (key + ".json")
    journal = folder / "backfill42" / token[:2] / (token + ".json")
    if journal.resolve() != journal or cache.resolve() != cache:
        raise LocalInterrupt("이미지 캐시 경로 확인 필요")
    probe = dict(job)
    cached = worker.cached(probe, cache)
    if probe.get("cache_issue"):
        return None
    if cached:
        meta, data = cached
        if meta.get("http") != 200 or meta.get("key") != key or len(data) > response_limit(job):
            return None
        try:
            attrs = _decoded(data, meta["mime"], url, row["kind"])
        except Exception:
            # Never turn a malformed cache entry into a new network request.
            return None
        job.update(origin="재사용", original_origin=meta.get("origin"))
    else:
        if journal.exists():
            # A crash with an uncertain response must not generate another request.
            return None
        if state.get("stop") or state.get("inflight"):
            return None
        entry = dict(url_hash=token, product=doc["product"], at=now(), decision="전송 확인 필요")
        _disk(save, journal, entry)
        try:
            data, mime = net.fetch(job, identity(doc["root"])[3])
        except Paused:
            # _cooldown pauses before sending, or between reserved retries.
            if not state.get("inflight") and not state.get("stop"):
                _disk(lambda p: p.unlink(), journal)
            raise
        except LocalInterrupt:
            raise
        except (OriginHold, PermissionError, TimeoutError, OSError, ValueError) as err:
            _disk(
                save,
                journal,
                dict(entry, decision="보류", http=job.get("http"), reason=str(err)[:200]),
            )
            return None
        if job.get("http") != 200 or len(data) > response_limit(job):
            return None
        try:
            attrs = _decoded(data, mime, url, row["kind"])
        except PermissionError:
            net.stop(host, "차단 또는 상품 본문 확인 실패")
            _disk(save, journal, dict(entry, decision="차단 의심", http=200))
            return None
        except Exception:
            _disk(save, journal, dict(entry, decision="자료 형식 확인 필요", http=200))
            return None
        h = _disk(store, folder, data)
        meta = dict(
            key=key,
            sha256=h,
            mime=mime,
            time=now(),
            origin="신규",
            http=200,
            robots_http=job.get("robots_http"),
            access_basis=job.get("access_basis"),
        )
        _disk(save, cache, meta)
        _disk(save, journal, dict(entry, decision="확보", http=200, sha256=h))
        job.update(origin="신규")
    job.update(attrs)
    job.update(
        status="확보",
        sha256=meta["sha256"],
        bytes=len(data),
        mime=meta["mime"],
        recorded=meta["time"],
        http=200,
    )
    if row.get("http") == 504:
        job["previous_http"] = 504
    return job


def backfill(folder, item, net, paused, worker=None):
    # Only existing reports enter this function. New products follow Collector.collect.
    state = net.hosts.get(CDN, {})
    if getattr(net, "person", None) != "A":
        return None
    key = item["item_key"]
    if not re.fullmatch(r"buyKOREA:[0-9]+", key):
        return None
    pid = key.split(":")[1]
    path = folder / "reports" / "buyKOREA" / (pid + ".json")
    if path.resolve() != path or not path.is_file():
        return None
    raw = path.read_bytes()
    doc = json.loads(raw)
    if (
        doc.get("product") != key
        or doc.get("root") != item["source_url"]
        or doc.get("owner") != "A"
        or identity(doc["root"])[:2] != ("buyKOREA", pid)
    ):
        raise LocalInterrupt("이미지 보완 배정표 불일치 · " + key)
    pending = [
        row
        for row in doc["records"]
        if _held(row, state)
        or (
            buy_attachment(row)
            and row.get("status") == "보류"
            and not row.get("sha256")
            and not row.get("blocked")
            and row.get("http") is None
            and not row.get("previous_http")
            and row.get("reason") == "실측 HTTP 303 · buyKOREA 첨부 다운로드 경로 전체 제외"
        )
    ]
    if not pending:
        return None
    validate(doc, folder)
    check_report(doc, folder, set(), [])
    before = successful(doc)
    worker = worker or Collector(folder, "A", net)
    changes = 0
    for row in _evidence(folder, doc, pending):
        if paused():
            raise Paused()
        host_state = net.hosts.get(urlsplit(row["url"]).hostname)
        if not host_state or any(
            host_state.get(k)
            for k in (
                "stop",
                "inflight",
                "blocked",
                "denied",
                "type_stops",
                "observed_robots_sha256",
            )
        ):
            continue
        result = _asset(folder, row, worker, net, doc)
        if not result:
            continue
        label = "#" + str(row["seq"]) + " " + row["reason"]
        doc["issues"] = [v for v in doc["issues"] if v != label]
        row.pop("reason")
        row.update(result)
        if result.get("format") == "미검증 첨부":
            doc["issues"].append("첨부 형식 검토 #" + str(row["seq"]))
        changes += 1
    if not changes:
        return None
    for row in doc["records"]:
        if row["status"] == "중복 참조" and not row.get("sha256"):
            original = doc["records"][row["same_as"] - 1]
            if original.get("sha256"):
                row["sha256"] = original["sha256"]
    if not doc["issues"] and all(
        r.get("status") in ("확보", "중복 참조", "참조만") for r in doc["records"]
    ):
        doc["status"] = "발견 자료 확보·대조 전"
    validate(doc, folder)
    check_report(doc, folder, set(), [])
    if not before.issubset(successful(doc)):
        raise LocalInterrupt("기존 원문 누락 · " + key)
    prev = digest(raw)
    history = folder / "history" / "buyKOREA" / pid / (prev + ".json")
    if history.resolve() != history or (history.exists() and history.read_bytes() != raw):
        raise LocalInterrupt("기존 이력 경로 또는 내용 불일치 · " + key)
    if not history.exists():
        _disk(write, history, raw)
    if path.read_bytes() != raw:
        raise LocalInterrupt("이미지 보완 중 대장 변경 · " + key)
    doc["backfill42"] = dict(previous=prev, at=now(), added=changes)
    _disk(save, path, doc)
    print("buyKOREA 이미지·첨부 보완", key, changes, "건", flush=True)
    return doc
