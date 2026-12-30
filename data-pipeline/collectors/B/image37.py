"""B only. Recover approved images and product files without replaying the page."""

import json
import re
from copy import deepcopy
from html import unescape
from urllib.parse import urlsplit

import format_review
from engine import (
    LocalInterrupt,
    OriginHold,
    SizeLimitExceeded,
    _disk,
    digest,
    get,
    inspect,
    load,
    now,
    response_limit,
    save,
    store,
)
from product_cdn import KOM, reviewed_catalog, reviewed_image
from recovery import Paused
from repair33 import validate
from sites import discover, identity, task

WAITING = {
    "상품 첨부 보완 대기",
    "상품 카탈로그 403 중단 유지",
    "중단 잠금 cdn.komachine.com",
    "상품 사진 보완 대기",
    "코머신 CDN 실제 HTTP 403 중단 유지 · 자료 요청 제외",
}
SIGNALS = (
    "http",
    "previous_http",
    "prior_timeout",
    "robots_http",
    "access_basis",
    "scoped_403",
    "blocked",
)
SUCCESS = ("sha256", "bytes", "mime", "format", "size", "pages", "header", "members", "recorded")
BLOCK = (401, 429)


def _key(url):
    return digest(url.encode("utf8"))


def _is_file(url):
    return urlsplit(url).hostname == KOM and urlsplit(url).path.startswith(
        "/media/product-catalog/"
    )


def _eligible(ref):
    return reviewed_catalog(ref) if ref["kind"] == "file" else reviewed_image(ref)


def _receipt(folder, url):
    key = _key(url)
    return (
        folder / ("file_cache39" if _is_file(url) else "image_cache37") / key[:2] / (key + ".json")
    )


def _signature(data):
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf8"))


def _write(path, url, result):
    data = dict(url=url, result=result)
    _disk(save, path, dict(data, sha256=_signature(data)))


def _check_bytes(folder, url, record):
    raw = _disk(get, folder, record["sha256"])
    kind = "file" if _is_file(url) else "image"
    info = inspect(kind, raw, record["mime"], url)
    if (
        record["http"] != 200
        or record["bytes"] != len(raw)
        or json.loads(json.dumps(info)) != {k: record.get(k) for k in info}
        or (kind == "file" and info["format"] not in ("PDF", "ZIP", "DWG"))
    ):
        raise ValueError("기존 상품 자료 정보 불일치")


def _read(folder, path, url):
    data = _disk(load, path)
    if data is None and not path.exists():
        return None
    if (
        not isinstance(data, dict)
        or data.pop("sha256", None) != _signature(data)
        or data.get("url") != url
        or not isinstance(data.get("result"), dict)
    ):
        raise ValueError("상품 자료 전송 기록 손상 · " + path.stem)
    result = data["result"]
    if result.get("status") == "확보":
        _check_bytes(folder, url, result)
        result.update(
            origin="재사용",
            original_origin="실측"
            if result.get("sample_provenance")
            else result.get("origin", "신규"),
        )
    return result


def _check_root(report):
    site, pid, owner, _ = identity(report["root"])
    if (
        site != "komachine"
        or owner != "B"
        or report["owner"] != owner
        or report["product"] != site + ":" + pid
    ):
        raise ValueError("코머신 B 배정 확인 필요")


def seed(folder, report):
    """Register previously verified originals before any image pass, including shared photos."""
    _check_root(report)
    first = report["records"][0]
    for x in report["records"]:
        if x.get("kind") not in ("image", "file") or x.get("status") != "확보":
            continue
        url = x["url"]
        if (
            urlsplit(url).hostname != KOM
            or x["root"] != report["root"]
            or x.get("parent") != first.get("sha256")
            or not _eligible(x)
        ):
            continue
        path = _receipt(folder, url)
        found = _read(folder, path, url)
        if found:
            if found.get("sha256") != x["sha256"]:
                raise ValueError("동일 주소 자료의 저장 판본 충돌")
            continue
        _check_bytes(folder, url, x)
        result = {k: x[k] for k in SUCCESS + SIGNALS if k in x}
        _write(path, url, dict(result, status="확보", origin="신규"))


def _stop(net, reason):
    if not net.hosts.get(KOM, {}).get("stop"):
        net.stop(KOM, reason)


# Classify only a *failed* inspection. Never accept a file by its magic bytes.
_DENIAL = re.compile(
    r"captcha|challenge|cf[-_]chl|turnstile|just a moment|verif(?:y|ying|ication)[\s_-]*(?:you|that|your|required)|"
    r"check(?:ing)? your browser|access[\s_-]*(?:denied|restricted)|forbidden|unauthori[sz]ed|"
    r"log[\s_-]*in|sign[\s_-]*in|authenticat|password|request[\s_-]*block|blocked|banned|"
    r"rate[\s_-]*limit|too many requests|slow down|bot[\s_-]*(?:detect|check)|"
    r'(?:^\s*|>\s*|(?:http(?:/\d(?:\.\d)?)?|status|code|error)["\s:=_-]+["\s]*)(?:401|403|429)\b|'
    r"로그인|비밀번호|차단|캡차|비정상적인 접근|접근(?:이)?\s*(?:제한|거부)|인증(?:이)?\s*필요",
    re.I,
)


def _file_signature(data):
    # Identifiable but unsupported or corrupt. Neither MIME nor the product
    # title alone identifies a file (denials can also carry these labels).
    for prefix, tag in (
        (b"ISO-10303-21;", "STEP"),
        (b"%PDF-", "PDF"),
        (b"PK\x03\x04", "ZIP"),
        (b"\x89PNG\r\n\x1a\n", "PNG"),
        (b"\xff\xd8\xff", "JPEG"),
        (b"GIF87a", "GIF"),
        (b"GIF89a", "GIF"),
        (b"II*\0", "TIFF"),
        (b"MM\0*", "TIFF"),
    ):
        if data.startswith(prefix):
            return tag
    if re.match(rb"AC10[0-9]{2}", data):
        return "DWG"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "WEBP"
    if re.match(rb"0\s+SECTION\s+2\s+", data, re.I):
        return "DXF"
    if re.match(rb"[^\r\n]{72}S *1 *[\r\n]", data):
        return "IGES"
    return ""


def _inspection_failure(net, job, data, mime, exc):
    kind = job["kind"]
    valid = job.get("http") == 200 and isinstance(data, bytes)
    head = data[:65536].removeprefix(b"\xef\xbb\xbf").lstrip() if valid else b""
    text = unescape(head.replace(b"\0", b"").decode("utf8", "ignore"))
    fmt = _file_signature(head)
    markup = re.search(
        r"<(?:!doctype html|html\b|head\b|body\b|form\b|script\b|title\b)", text, re.I
    )
    # CAD coordinates, part names and free-text annotations are not HTTP
    # error codes. Only read known binary/CAD bytes as a denial message if
    # there is markup or a stand-alone denial line, not embedded labels.
    # The shared HTML inspector also calls generic 404/error titles a
    # PermissionError. Only a plain error title, never a denial signal, can
    # narrow that specific exception to the affected media type.
    plain_error = str(exc) == "로그인·차단·오류 화면" and re.search(
        r"<title\b[^>]*>\s*(?:404(?:\s*[-:–]?\s*not found)?|not found|error)\s*</title>", text, re.I
    )
    denial = (
        not valid
        or job.get("blocked")
        or (isinstance(exc, PermissionError) and not plain_error)
        or ((not fmt or markup) and _DENIAL.search(text))
        or (
            fmt
            and re.search(
                r"(?im)^[ \t]*(?:access\s*denied|forbidden|captcha|request blocked)[ \t.]*\r?$",
                text,
            )
        )
    )
    # Keep diagnostic metadata for rejected bytes separate from successful
    # object fields, so no broken or challenged response enters the archive.
    evidence = dict(
        error=type(exc).__name__, signature=fmt, content_type=str(mime or "").split(";", 1)[0][:100]
    )
    if valid:
        evidence.update(length=len(data), digest=digest(data))
    result = dict(status="보류", recorded=now(), inspection=evidence)
    if denial:
        reason = "자료 차단·인증 또는 응답 확인 필요 · " + type(exc).__name__
        result.update(blocked=True)
        evidence["scope"] = "origin"
        _stop(net, reason)
    elif fmt and not markup:
        reason = "미지원 또는 손상된 자료 · " + fmt + " · 개별 주소 보류"
        evidence["scope"] = "url"
    elif (
        kind == "file"
        and _is_file(job["url"])
        and type(exc) is ValueError
        and head
        and not markup
        and not head.startswith((b"<", b"{", b"["))
        and not re.search(r"html|xml|json", evidence["content_type"], re.I)
    ):
        # A non-empty attachment in an unrecognised format is a per-URL
        # rejection. Keep the receipt, never store or execute the payload.
        reason = "상품 첨부 · 응답 형식 불명 · 개별 주소 보류 · ValueError"
        evidence["scope"] = "url"
    else:
        label = "상품 사진" if kind == "image" else "상품 첨부"
        reason = label + " · 응답 형식 불명 · 유형 중단 · " + type(exc).__name__
        evidence["scope"] = "type"
        net.hosts.setdefault(KOM, {}).setdefault("type_stops", {}).setdefault(kind, reason)
        if getattr(net, "state", None) is not None:
            _disk(save, net.state, net.hosts)
    result["reason"] = reason
    return result


def _download(folder, job, net):
    url = job["url"]
    state = net.hosts.get(KOM, {})
    path = _receipt(folder, url)
    found = _read(folder, path, url)
    if url == format_review.URL and state.get("format_review391") == format_review.REVIEW:
        # Never retry or relabel the original response. A second reference is just a hold.
        format_review.check_receipt(folder)
        if not found or not format_review.held(found):
            raise ValueError("보류 자료 이력 불일치")
        return dict(
            status="보류", previous_http=200, reason="기존 첨부 형식 확인 필요 · 재요청 제외"
        )
    if found and found.get("status") != "재개 대기":
        if found["status"] == "전송 확인 필요":
            _stop(net, "이전 자료 응답 확인 필요")
            return None
        if (
            found.get("http") in BLOCK
            or found.get("blocked")
            or found.get("http") == 403
            and state.get("skip", {}).get(_key(url)) != 403
        ):
            _stop(net, found["reason"])
        if found["status"] != "확보" and found.get("attempted_for") != job.get("root"):
            if "http" in found:
                found["previous_http"] = found.pop("http")
            found.update(
                origin="재사용",
                reason="다른 상품의 동일 자료 응답 · 재요청 제외 · " + found["reason"],
            )
        return found
    if state.get("stop") or state.get("inflight"):
        return None
    code = state.get("skip", {}).get(_key(url)) or getattr(net, "prior_files", {}).get(_key(url))
    if code:
        result = dict(
            status="보류", previous_http=code, reason="기존 HTTP " + str(code) + " · 재요청 제외"
        )
        if code == 403 and _key(url) in state.get("denial_proof", {}):
            result["denial_proof"] = state["denial_proof"][_key(url)]
            proof = result["denial_proof"]
            if proof.get("observed_utc"):
                result["observed_failure"] = {"http": code, "recorded": proof["observed_utc"]}
        return result
    if state.get("type_stops", {}).get(job["kind"]):
        return None
    if getattr(net, "stopping", lambda: False)():
        raise Paused()
    # The normal transport retains all rate limits, policy checks and retry ownership.
    # An interrupted local write after HTTP must never turn into a second download.
    _write(path, url, dict(status="전송 확인 필요", at=now()))
    try:
        data, mime = net.fetch(job, 20)
    except (LocalInterrupt, Paused, OriginHold) as exc:
        if job.get("http") is None:
            _write(path, url, dict(status="재개 대기", at=now()))
        if isinstance(exc, OriginHold):
            return None
        raise
    except (PermissionError, OSError, SizeLimitExceeded, ValueError) as exc:
        reason = (
            str(exc)[:150] if isinstance(exc, (PermissionError, ValueError)) else type(exc).__name__
        )
        if (
            job.get("blocked")
            or job.get("http") in BLOCK
            or isinstance(exc, TimeoutError)
            or job.get("http") == 403
            and not job.get("scoped_403")
            and state.get("skip", {}).get(_key(url)) != 403
        ):
            _stop(net, reason)
        if job.get("http") == 403 and job.get("scoped_403"):
            reason = "HTTP 403 · 개별 URL 재요청 제외"
        result = dict(status="보류", reason=reason, recorded=now())
    else:
        try:
            if job.get("http") != 200 or not isinstance(data, bytes):
                raise ValueError("상품 이미지 HTTP 200 응답 확인 필요")
            if len(data) > response_limit(job):
                raise SizeLimitExceeded("상품 이미지 용량 초과")
            info = inspect(job["kind"], data, mime, url)
            if job["kind"] == "file" and info.get("format") not in ("PDF", "DWG", "ZIP"):
                raise ValueError("첨부 형식 확인 필요")
            if job["kind"] == "image" and (not info.get("format") or not info.get("size")):
                raise ValueError("사진 형식 확인 필요")
        except SizeLimitExceeded as exc:
            result = dict(status="보류", reason=str(exc), recorded=now())
        except Exception as exc:
            result = _inspection_failure(net, job, data, mime, exc)
        else:
            h = _disk(store, folder, data)
            if _disk(get, folder, h) != data:
                raise LocalInterrupt("저장된 상품 자료 해시 확인 필요")
            result = dict(
                status="확보",
                origin="신규",
                recorded=now(),
                bytes=len(data),
                mime=mime,
                sha256=h,
                **json.loads(json.dumps(info)),
            )
    if result["status"] != "확보":
        result["attempted_for"] = job.get("root")
    result.update({k: job[k] for k in SIGNALS if k in job})
    _write(path, url, result)
    if result["status"] == "확보":
        # Only first-time successful transfers reach this point. Cached and
        # pre-existing objects never contribute to the network counter.
        state = net.hosts.setdefault(KOM, {})
        counter = "photos_saved37" if job["kind"] == "image" else "files_saved39"
        state[counter] = state.get(counter, 0) + 1
        if getattr(net, "state", None) is not None:
            _disk(save, net.state, net.hosts)
    return result


def _pending(x):
    if (
        x.get("http") is not None
        or x.get("previous_http")
        or x.get("prior_timeout")
        or x.get("sha256")
        or x.get("method") != "GET"
        or x.get("body") != ""
    ):
        return False
    if x["kind"] == "relative":
        return x.get("resource") in ("image", "file") and x["status"] == "주소 확인"
    return x["kind"] in ("image", "file") and (
        x["status"] == "보류"
        and x.get("reason") in WAITING
        or x["status"] == "주소만 발견"
        and not x.get("reason")
    )


def _candidates(folder, report):
    root = report["root"]
    first = report["records"][0]
    if (
        first["status"] != "확보"
        or first.get("http") != 200
        or first["method"] != "GET"
        or first.get("body") != ""
    ):
        return
    validate(report, folder)
    html = _disk(get, folder, first["sha256"])
    page = task("page", root, "상세")
    refs, _ = discover(root, page, html)
    if not page.get("product_build"):
        return
    evidence = {}
    for ref in refs:
        if ref["kind"] not in ("image", "file") or urlsplit(ref["url"]).hostname != KOM:
            continue
        ref.update(parent_seq=1, parent=first["sha256"], root=root)
        if _eligible(ref):
            evidence[ref["area"], ref.get("original_path", ref["url"])] = ref
    for x in report["records"][1:]:
        if not _pending(x):
            continue
        ref = evidence.get((x["area"], x.get("original_path", x["url"])))
        if not ref or any(
            x.get(k) != ref.get(k) for k in ("ref_id", "source_url", "parent", "parent_seq")
        ):
            continue
        if x["kind"] == "image" and (
            x["url"] != ref["url"] or x.get("gallery_build") != ref.get("gallery_build")
        ):
            continue
        if x["kind"] == "relative" and ref.get("original_path") != x["url"]:
            continue
        target_kind = x.get("resource") if x["kind"] == "relative" else x["kind"]
        if target_kind != ref["kind"]:
            continue
        if target_kind == "file":
            if any(x.get(k) != ref.get(k) for k in ("title", "languages")):
                continue
            if x["kind"] == "file" and (
                x["url"] != ref["url"] or x.get("catalog_build") != ref.get("catalog_build")
            ):
                continue
        yield x, dict(ref, seq=x["seq"])


def repair(folder, report, net):
    """Return an independent report. The caller owns publication, history and ZIP generation."""
    _check_root(report)
    result = deepcopy(report)
    for record in result["records"]:
        if format_review.historical(net.hosts.get(KOM, {}), record):
            format_review.check_receipt(folder)
            continue
        if (
            record["kind"] in ("image", "file")
            and urlsplit(record["url"]).hostname == KOM
            and (
                record.get("http") in BLOCK
                or record.get("blocked")
                or record.get("http") == 403
                and net.hosts.get(KOM, {}).get("skip", {}).get(_key(record["url"])) != 403
            )
        ):
            _stop(net, "기존 자료 거부 응답 · " + str(record.get("http", "차단")))
            break
    if not any(map(_pending, result["records"])):
        return result
    todo = list(_candidates(folder, result))
    if not todo:
        return result
    issues = result["issues"]
    changed = False
    for x, job in sorted(todo, key=lambda pair: pair[1]["kind"] != "file"):
        response = _download(folder, job, net)
        if response is None:
            continue
        seq = str(x["seq"])
        stale = {"#" + seq + " " + x.get("reason", ""), "실제 원본 주소 대조 필요 " + x["area"]}
        issues[:] = [v for v in issues if v not in stale]
        x.pop("reason", None)
        x.pop("resource", None)
        x.update(job)
        x.update(response)
        changed = True
        if x["status"] != "확보":
            issues.append("#" + seq + " " + x["reason"])
            continue
        if job["kind"] == "file":
            continue
        if min(x["size"]) < 45:
            if x.get("declared_size") == x["size"]:
                x["small_image_match"] = True
            else:
                issues.append("작은 이미지 · 원문 크기 대조 필요 #" + seq)
        if x.get("width") and x.get("height") and x["size"] != [x["width"], x["height"]]:
            issues.append("갤러리 원본 크기 불일치 #" + seq)
    if changed:
        for x in result["records"]:
            if x["status"] == "중복 참조" and x["kind"] in ("image", "file"):
                x["sha256"] = result["records"][x["same_as"] - 1].get("sha256")
        good = ("확보", "중복 참조", "참조만", "제외", "선택 안 함")
        incomplete = any(x["status"] not in good for x in result["records"])
        result["status"] = "부분 확보" if issues or incomplete else "발견 자료 확보·대조 전"
        validate(result, folder)
    return result
