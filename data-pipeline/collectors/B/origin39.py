"""B v3.9. Bind CDN requests to local product HTML and scope real object denials."""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from xml.etree import ElementTree

KOM = "cdn.komachine.com"
KINDS = ("image", "file")
BODY_MAX = 16384
PRODUCT = re.compile(r"komachine:[1-9][0-9]{0,79}")
_active = ContextVar("venfit_b39_asset", default=None)
_FIELDS = (
    "kind",
    "url",
    "root",
    "method",
    "body",
    "parent",
    "parent_seq",
    "area",
    "original_path",
    "ref_id",
    "gallery_build",
    "catalog_build",
    "source_url",
)


def seed(st, product="komachine:143125"):
    """Called once during explicit migration, before the first B39 network operation."""
    if product != "komachine:143125" or "response_window" in st or "type_stops" in st:
        raise ValueError("기존 B 403 이력을 다시 초기화할 수 없습니다.")
    st["response_window"] = {"image": [], "file": [dict(product=product, denied=True)]}
    st["type_stops"] = {}
    return st


def validate(st):
    windows, stops = st.get("response_window"), st.get("type_stops")
    if (
        not st.get("catalog_stop_history")
        or "catalog_stop" in st
        or not isinstance(windows, dict)
        or set(windows) != set(KINDS)
        or not isinstance(stops, dict)
        or set(stops) - set(KINDS)
        or any(not isinstance(v, str) or not v.strip() for v in stops.values())
    ):
        raise ValueError("기존 CDN 중단 이력과 유형별 중단 기록 확인 필요")
    for kind, window in windows.items():
        if (
            not isinstance(window, list)
            or len(window) > 10
            or any(
                not isinstance(r, dict)
                or not isinstance(r.get("product"), str)
                or not PRODUCT.fullmatch(r["product"])
                or type(r.get("denied")) is not bool
                for r in window
            )
            or len({r["product"] for r in window}) != len(window)
            or (sum(r["denied"] for r in window) >= 2 and kind not in stops)
        ):
            raise ValueError("CDN 응답 상품 이력 확인 필요 · " + kind)


def require_open(st, job):
    validate(st)
    if st.get("stop") or st.get("inflight"):
        from engine import OriginHold

        raise OriginHold(KOM, st.get("stop") or "이전 요청 중단 확인 필요")
    if job["kind"] in st["type_stops"]:
        raise PermissionError(st["type_stops"][job["kind"]])
    code = st.get("skip", {}).get(sha256(job["url"].encode()).hexdigest())
    if code:
        job["previous_http"] = code
        raise PermissionError(f"기존 HTTP {code} · 재요청 제외")


def _signature(job):
    return tuple((type(job.get(k)), job.get(k)) for k in _FIELDS)


def authorize(folder, job):
    """Re-derive the exact reference from its hash-verified original, never a company file."""
    from engine import _disk, get, load
    from product_cdn import reviewed_catalog, reviewed_image
    from sites import discover, identity, task

    try:
        if not (reviewed_catalog(job) or reviewed_image(job)):
            raise ValueError("상품 자료 경로 확인")
        root = job["root"]
        site, pid, owner, _ = identity(root)
        if (
            site != "komachine"
            or owner != "B"
            or not job["url"].startswith("https://" + KOM + "/media/")
        ):
            raise ValueError("코머신 상품 URL 확인")
        # Match the selected HTML to the product ledger when it is available.
        record = folder / "reports" / site / (pid + ".json")
        if record.exists():
            report = _disk(load, record)
            first = report["records"][0]
            if (
                report["root"] != root
                or report["product"] != site + ":" + pid
                or report["owner"] != owner
                or first["url"] != root
                or first["kind"] != "page"
                or first["seq"] != 1
                or first["http"] != 200
                or first["status"] != "확보"
                or first["sha256"] != job["parent"]
            ):
                raise ValueError("상품 대장과 부모 원문 불일치")
        raw = _disk(get, folder, job["parent"])
        page = task("page", root, "상세")
        refs, _ = discover(root, page, raw)
        if page.get("product_build") and page["product_data"]["id"] == pid:
            for ref in refs:
                if ref["kind"] != job["kind"] or ref["area"] != job["area"]:
                    continue
                ref.update(parent_seq=1, parent=job["parent"], root=root)
                if _signature(ref) == _signature(job):
                    return True
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise PermissionError("코머신 원문과 자료 연결 확인 필요") from exc
    raise PermissionError("승인된 상품 원문의 자료와 불일치")


@contextmanager
def transfer(folder, st, job):
    require_open(st, job)
    authorize(folder, job)
    job.pop("scoped_403", None)
    job.pop("blocked", None)
    job["phase37"] = "photo"
    token = _active.set((id(job), _signature(job)))
    try:
        yield
    finally:
        _active.reset(token)
        job.pop("phase37", None)


def authorized(job):
    return job.get("phase37") == "photo" and _active.get() == (id(job), _signature(job))


def ordinary_denial(headers, body):
    """A plain object denial can be scoped. Unknown or challenged responses cannot."""
    if not isinstance(body, bytes) or len(body) > BODY_MAX:
        return False
    for name, value in headers.items():
        k, v = name.lower().strip(), value.lower().strip()
        if (
            k
            in (
                "retry-after",
                "www-authenticate",
                "proxy-authenticate",
                "cf-mitigated",
                "x-amzn-waf-action",
                "x-sucuri-block",
                "location",
            )
            or re.search(
                r"(?:^|[-_])(?:block(?:ed)?|firewall|waf|ban(?:ned)?|blacklist(?:ed)?|captcha|challenge)(?:[-_]|$)",
                k,
            )
            or re.search(
                r"\b(?:block(?:ed)?|banned|blacklisted|firewall|blockedip|ip[_-]?ban|abusive)\b", v
            )
            or ("ratelimit" in k.replace("-", "") and ("remaining" not in k or v == "0"))
            or re.search(
                r"captcha|challenge|request[ _-]?blocked|rate[ _-]?limit|bot[ _-]?detect|throttl", v
            )
            or (k == "content-encoding" and v not in ("", "identity"))
            or (k == "content-length" and v != str(len(body)))
        ):
            return False
    try:
        text = body.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return False
    if re.search(
        r"captcha|challenge|rate[ _-]?limit|too many requests|block(?:ed|ing)?\b|"
        r"bot[ _-]?detect|throttl|slow[ _-]?down|cloudflare|login|sign[ _-]?in|"
        r"로그인|제한|차단|비정상|자동화|<!DOCTYPE|<!ENTITY",
        text,
        re.I,
    ):
        return False
    if not text or re.fullmatch(r"(?:403\s*)?(?:forbidden|access\s*denied|403)\.?", text, re.I):
        return True
    if not text.startswith("<"):
        return False
    try:
        xml = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return False
    return (
        xml.tag == "Error"
        and len(xml.findall("Code")) == 1
        and xml.findtext("Code") == "AccessDenied"
        and not xml.attrib
        and not (xml.text or "").strip()
        and len(xml.findall("Message")) <= 1
        and (
            xml.find("Message") is None
            or bool(
                re.fullmatch(
                    r"(?:access\s*denied|forbidden)\.?",
                    (xml.findtext("Message") or "").strip(),
                    re.I,
                )
            )
        )
        and all(not (child.tail or "").strip() and not child.attrib for child in xml)
        and all(
            x.tag in ("Code", "Message", "RequestId", "HostId", "Resource", "Key", "BucketName")
            and not len(x)
            for x in xml
        )
    )


def response(st, job, status, body):
    """Called exactly once per completed authorized asset GET, before clearing inflight."""
    from sites import identity

    kind = job["kind"]
    product = "komachine:" + identity(job["root"])[1]
    denied = status == 403 and not job.get("blocked") and ordinary_denial({}, body)
    if status == 403:
        # Preserve the original URL even if a separate explicit origin block also applies.
        st.setdefault("skip", {})[sha256(job["url"].encode()).hexdigest()] = 403
        if denied:
            job["scoped_403"] = True
        else:
            job["blocked"] = True
    window = st["response_window"][kind]
    prior = next((r for r in window if r["product"] == product), None)
    if prior is not None:
        window.remove(prior)
        denied = denied or prior["denied"]
    window.append(dict(product=product, denied=denied))
    del window[:-10]
    if sum(r["denied"] for r in window) >= 2:
        label = "상품 사진" if kind == "image" else "상품 첨부"
        st["type_stops"].setdefault(
            kind, label + " · 최근 응답 상품 10개 이내 서로 다른 상품 2개에서 HTTP 403 · 유형 중단"
        )
