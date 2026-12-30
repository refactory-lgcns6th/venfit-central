import errno
import hashlib
import http.client
import io
import json
import re
import socket
import ssl
import time
import zipfile
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

import certifi
import gobiz
import origin39
import public11
import pypdfium2 as pdf
import supplements
from bs4 import BeautifulSoup
from PIL import Image, ImageSequence
from product_cdn import (
    IMAGE_ROBOTS,
    KOM,
    linked_image,
    linked_pdf,
    reviewed_catalog,
    reviewed_image,
)
from protego import Protego
from sites import SITES as SITES
from sites import discover, identity, safe, task

UA = "VenfitEducation/1.0"
MAX = 24 * 1024 * 1024
CATALOG_MAX = 256 * 1024 * 1024
KOM_HOLD = "검토된 상품 사진·첨부 외 요청 제외"


def _komachine_scope(job):
    """Only an active, origin-checked postprocessing job may access the CDN."""
    host = urlsplit(job["url"]).hostname
    if host == KOM:
        if (
            job["kind"] == "robots"
            and job.get("method") == "GET"
            and not job.get("body")
            and job["url"] == "https://" + KOM + "/robots.txt"
        ):
            return
        if origin39.authorized(job) and (reviewed_image(job) or reviewed_catalog(job)):
            return
        raise PermissionError(KOM_HOLD)
    if host != "www.komachine.com":
        return
    if job.get("method") == "GET" and not job.get("body"):
        if job["kind"] == "robots" and job["url"] == "https://www.komachine.com/robots.txt":
            return
        if (
            job["kind"] == "page"
            and job.get("root") == job["url"]
            and not job.get("parent")
            and identity(job["url"])[0] == "komachine"
        ):
            return
    raise PermissionError("코머신은 상품 본문과 robots.txt만 요청")


def response_limit(job):
    if (
        job.get("kind") == "image"
        and job.get("method") == "GET"
        and job.get("build") == gobiz.BUILD
        and gobiz.CONFIG in public11.ALLOWED
        and job.get("config_sha256") == public11.ALLOWED[gobiz.CONFIG]["sha256"]
        and job["url"]
        == gobiz.HOST + "/api/site/common/images/file?path=" + job.get("original_path", "")
        and re.fullmatch(
            r"\d{4}/\d\d/\d\d/PRDIMG_GS\d+_[\w-]+\.(?:jpg|jpeg|png|gif|webp)",
            job.get("original_path", ""),
            re.I,
        )
    ):
        return 96 * 1024 * 1024
    return CATALOG_MAX if reviewed_catalog(job) else MAX


class SizeLimitExceeded(ValueError):
    """The server returned 200. A local byte limit applies to this object only."""


class LocalInterrupt(Exception):
    """No terminal product report: resume this item after the PC has recovered."""


class OriginHold(PermissionError):
    """The origin must stay paused until a separate policy review."""

    def __init__(self, host, reason="중단 잠금"):
        self.host = host
        self.reason = reason
        super().__init__(f"{host} · {reason}")


def _disk(operation, path, *args):
    # PermissionError is also the exception used by the policy layer. Convert
    # file errors at the I/O boundary before they can be treated as a denial.
    try:
        return operation(path, *args)
    except OSError as e:
        raise LocalInterrupt(f"로컬 파일 접근 실패 · {path} · {e}") from e


def _preconnect_failure(exc):
    # No HTTP response or server ban is implied by a local resolver/route
    # failure. An ambiguous disconnect *after* sending stays fail-closed.
    return isinstance(exc, (socket.gaierror, socket.herror)) or (
        isinstance(exc, OSError)
        and exc.errno
        in {
            errno.ENETDOWN,
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.EADDRNOTAVAIL,
            10049,
            10050,
            10051,
            10065,
            11001,
            11002,
            11003,
            11004,
        }
    )


EMPTY_POLICY = {"ecimg.cafe24img.com": 200, "shop-phinf.pstatic.net": 404}
SKIP = {"video", "optional", "skip", "link", "relative", "http_only", "alternative"}
HTML = {"page", "company", "frame", "detail", "zoom", "cert"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def now():
    return datetime.now(UTC).isoformat()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".partial")
    temp.write_bytes(data)
    # On Windows a concurrent read can briefly prevent replacing the target.
    # Only retry the local rename, never repeat an HTTP request here.
    for delay in (0.025, 0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            temp.replace(path)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def save(path, obj):
    write(path, json.dumps(obj, ensure_ascii=False, indent=2).encode())


def load(path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def store(root, data):
    h = digest(data)
    file = root / "objects" / h[:2] / h
    if not file.exists() or digest(file.read_bytes()) != h:
        write(file, data)
    return h


def get(root, h):
    if not re.fullmatch("[a-f0-9]{64}", h):
        raise ValueError("해시 형식")
    data = (root / "objects" / h[:2] / h).read_bytes()
    if digest(data) != h:
        raise ValueError("원본 손상")
    return data


@lru_cache(maxsize=4)
def category_index(folder, h):
    raw = get(folder, h).decode("utf-8-sig")
    # Only parse literal data, never run vendor scripts.
    entries = json.loads(raw.split("JSON.parse('", 1)[1].rsplit("')", 1)[0])
    return {
        x["ctgryCd"]: (
            x["upperCtgryCd"],
            x["engCtgryName"],
            x.get("goodsCtgryClCdGbEn", "").strip("[]"),
        )
        for x in entries
    }


def crosscheck(folder, report):
    records = report["records"]
    site = report["product"].split(":")[0]
    if records[0]["status"] != "확보":
        return
    gaps = report["issues"]
    if site == "buyKOREA":
        code = re.search(
            r"ctgryCd\s*=\s*['\"]([0-9]+)",
            get(folder, records[0]["sha256"]).decode(errors="ignore"),
        )
        if not code:
            gaps.append("분류 코드 없음")
            return
        for item in records:
            if item["kind"] != "category" or item["status"] != "확보":
                continue
            try:
                lookup = category_index(folder, item["sha256"])
                current = code[1]
                path = []
                while current in lookup and len(path) < 20:
                    parent, name, group = lookup[current]
                    path.append(name)
                    current = parent
                if path and len(current) == 2:
                    if group:
                        path.append(group)
                    report["category"] = {
                        "code": code[1],
                        "path": list(reversed(path)),
                        "source": item["sha256"],
                    }
                    return
            except (IndexError, ValueError, KeyError, TypeError):
                continue
        gaps.append("분류 경로 대조 필요")
    if site == "daara":

        def normalized(node):
            return re.sub(r"\s+", "", node.get_text(strip=True)) if node else ""

        doc = BeautifulSoup(get(folder, records[0]["sha256"]), "html.parser")
        expected = normalized(doc.select_one("#product-detail-section .seo-text-hidden"))
        for rec in records:
            if (
                rec["kind"] == "frame"
                and rec.get("area") == "상품 상세"
                and rec["status"] == "확보"
            ):
                body = BeautifulSoup(get(folder, rec["sha256"]), "html.parser")
                actual = normalized(body.body or body)
                rec["text_matches"] = bool(expected and expected in actual)
                # The HTML editor upgrades bare links in the SEO summary to https in the frame.
                if (
                    not rec["text_matches"]
                    and expected
                    and expected.replace("http://", "https://")
                    == actual.replace("http://", "https://")
                ):
                    rec["scheme_only_difference"] = True
                    continue
                phone = r"(?<!\d)(?:01[016789]|0504)-\d{3,4}-\d{4}(?!\d)"
                if (
                    not rec["text_matches"]
                    and re.search(phone, expected)
                    and re.search(r"0504-\d{3,4}-\d{4}", actual)
                    and re.sub(phone, "#", expected) == re.sub(phone, "#", actual)
                    and len(re.sub(phone, "", expected)) >= 12
                ):
                    rec["contact_only_difference"] = True
                    continue
                if not rec["text_matches"]:
                    gaps.append("프레임과 상위 상품 일치 대조 필요")


def inspect_cad_zip(data):
    """Read bounded DWG members in memory only, without extracting or executing."""
    members = []
    seen = set()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if not 0 < len(entries) <= 256 or sum(x.file_size for x in entries) > CATALOG_MAX:
            raise ValueError("도면 ZIP 크기·항목 수 확인")
        for item in entries:
            name = item.orig_filename
            # Legacy Korean Windows archives store CP949 bytes without the
            # UTF-8 flag. ZipFile decodes those bytes as CP437 by default.
            if not item.flag_bits & 0x800 and not name.isascii():
                name = name.encode("cp437").decode("cp949")
            if (
                not re.fullmatch(r"[\w()-][\w .,()-]*\.dwg", name, re.I)
                or name.casefold() in seen
                or item.flag_bits & 1
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or item.file_size < 128
                or item.file_size > MAX * 4
                or (item.external_attr >> 16) & 0o170000 == 0o120000
            ):
                raise ValueError("도면 ZIP 내부 항목 검토 필요")
            seen.add(name.casefold())
            raw = archive.read(item)  # ZipFile verifies the CRC on the complete read
            if len(raw) != item.file_size or not re.match(rb"AC10[0-9]{2}\x00", raw):
                raise ValueError("DWG 헤더·길이 불일치")
            members.append(
                dict(
                    name=name,
                    bytes=len(raw),
                    header=raw[:6].decode("ascii"),
                    sha256=digest(raw),
                    crc32=f"{item.CRC:08x}",
                )
            )
    return dict(format="ZIP", members=members)


def inspect(kind, data, mime, url):
    if not data.strip():
        raise ValueError("빈 응답")
    start = data[:1024].lstrip().lower()
    header = data[:8192].decode(errors="ignore")
    if re.search(
        r'<title[^>]*>\s*(access denied|just a moment|login|sign in|error|not found|403|404|captcha|로그인|접근[이 ]*제한|요청 차단)|type=["\']password|접근이 제한|비정상적인 접근|request blocked',
        header,
        re.I,
    ):
        raise PermissionError("로그인·차단·오류 화면")
    if kind in HTML:
        if b"<" not in data or b">" not in data or b"%pdf-" in start:
            raise ValueError("HTML 아님")
        if kind == "page" and len(data) < 120:
            raise ValueError("불완전한 상품 응답")
        return dict(format="HTML")
    if b"<html" in start or b"<!doctype html" in start:
        raise ValueError("파일 대신 HTML 응답")
    if kind in gobiz.KINDS:
        gobiz.payload(kind, data, url)
        return dict(format="JSON")
    # XMP data in a binary PNG or JPEG may refer to SVG. Only the document
    # root (or explicit SVG media type) selects the strict SVG validator.
    if kind == "image" and (
        "svg" in mime.lower()
        or (start.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<") and b"<svg" in start)
    ):
        return public11.inspect_svg(data, url)
    if url in (public11.TRADE_PDF, public11.DAARA_PDF) and b"%pdf-" not in start:
        raise ValueError("상품 PDF 대신 다른 응답")
    if kind == "company_json":
        if data.lstrip().startswith(b"<"):
            return dict(format="XML")
        json.loads(data)
        return dict(format="JSON")
    if kind == "category":
        if b"ctgryList" not in data or b"JSON.parse(" not in data:
            raise ValueError("분류 데이터 아님")
        return dict(format="JS")
    if (
        kind == "file"
        and urlsplit(url).hostname == KOM
        and urlsplit(url).path.startswith("/media/product-catalog/")
    ):
        if urlsplit(url).path.lower().endswith(".dwg") or (
            b"AC10" == data[:4]
            and re.fullmatch(
                r"/media/product-catalog/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}",
                urlsplit(url).path,
            )
        ):
            if len(data) < 128 or not re.match(rb"AC10[0-9]{2}\x00", data):
                raise ValueError("DWG 헤더·길이 불일치")
            return dict(format="DWG", header=data[:6].decode("ascii"))
        if data.startswith(b"PK\x03\x04") and not urlsplit(url).path.lower().endswith(".pdf"):
            return inspect_cad_zip(data)
        if b"%pdf-" not in start:
            raise ValueError("상품 첨부 PDF·DWG·도면 ZIP 형식 확인")
    if b"%pdf-" in start or "pdf" in mime.lower() or urlsplit(url).path.lower().endswith(".pdf"):
        with pdf.PdfDocument(data) as f:
            if not len(f):
                raise ValueError("PDF 0쪽")
            for i in range(len(f)):
                page = f[i]
                try:
                    w, h = page.get_size()
                    if not (0 < w and 0 < h):
                        raise ValueError("PDF 페이지 크기 오류")
                    if kind == "file" and urlsplit(url).hostname == KOM:
                        preview = page.render(scale=min(1, 520 / max(w, h)))
                        preview.close()
                finally:
                    page.close()
            return dict(format="PDF", pages=len(f))
    if (
        kind == "image"
        or mime.startswith("image/")
        or start.startswith((b"\xff\xd8", b"\x89png", b"gif8", b"riff"))
    ):
        with Image.open(io.BytesIO(data)) as im:
            if url in public11.STANDARD:
                spec = public11.STANDARD[url]
                if (
                    im.format not in ("PNG", "WEBP")
                    or list(im.size) != spec["size"]
                    or getattr(im, "n_frames", 1) != 1
                    or digest(im.convert("RGBA").tobytes()) != spec["pixels"]
                ):
                    raise ValueError(
                        "표준 도면과 온라인 Chrome 실측 화소 불일치 · 새 판본 대조 필요"
                    )
            for frame in ImageSequence.Iterator(im):
                frame.load()
            return dict(format=im.format, size=im.size)
    return dict(format="미검증 첨부")


def request(job, cookies=None):
    _komachine_scope(job)
    if job["method"] == "GET" and (
        (job["url"] == public11.DAARA_PDF and public11.matches(job))
        or (job["kind"] == "robots" and job["url"] == public11.DAARA_ROBOTS)
    ):
        a = urlsplit(job["url"])
        conn = http.client.HTTPConnection(a.hostname, timeout=24)
    else:
        a = safe(job["url"])
        conn = http.client.HTTPSConnection(
            a.hostname, timeout=24, context=ssl.create_default_context(cafile=certifi.where())
        )
    path = quote(a.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if a.query:
        path += "?" + quote(a.query, safe="=&%/:+,;@!$()*'[]?")
    headers = {"User-Agent": UA, "Accept-Encoding": "identity"}
    if (
        cookies is not None
        and job["kind"] == "frame"
        and a.hostname == "www.daara.co.kr"
        and a.path == "/sell/prod_view.php"
        and cookies
    ):
        headers["Cookie"] = "; ".join(cookies)
    body = None
    if job["method"] == "POST":
        body = job["body"].encode()
        headers.update(
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": job["root"],
            }
        )
    try:
        conn.request(job["method"], path, body, headers)
        r = conn.getresponse()
        if (
            cookies is not None
            and job["kind"] == "page"
            and a.hostname == "www.daara.co.kr"
            and r.status == 200
        ):
            from http.cookies import SimpleCookie

            for raw in r.headers.get_all("Set-Cookie", []):
                jar = SimpleCookie()
                jar.load(raw)
                cookies.extend(
                    k + "=" + v.coded_value
                    for k, v in jar.items()
                    if "/sell/prod_view.php".startswith(v["path"] or "/")
                )
        if r.status == 403 and a.hostname == KOM and job["kind"] in origin39.KINDS:
            # Never retry an already observed denial, even if its error body is truncated.
            try:
                body = r.read(origin39.BODY_MAX + 1)
                if not origin39.ordinary_denial(r.headers, body):
                    job["blocked"] = True
            except Exception:
                job["blocked"] = True
                body = b""
            return 403, "", body
        if r.status != 200:
            return r.status, "", b""
        if (
            a.hostname == KOM
            and job["kind"] in origin39.KINDS
            and (
                any(
                    r.getheader(k) is not None
                    for k in (
                        "Retry-After",
                        "WWW-Authenticate",
                        "Proxy-Authenticate",
                        "CF-Mitigated",
                        "X-Amzn-Waf-Action",
                        "X-Sucuri-Block",
                        "X-Block-Reason",
                        "X-WAF-Action",
                        "X-Firewall-Action",
                    )
                )
                or any(
                    r.getheader(k) == "0" for k in ("RateLimit-Remaining", "X-RateLimit-Remaining")
                )
            )
        ):
            job["blocked"] = True
            return 200, "", b""
        if r.getheader("Content-Encoding", "identity") != "identity":
            raise ValueError("압축 전송 검토")
        limit = response_limit(job)
        if int(r.getheader("Content-Length") or 0) > limit:
            raise SizeLimitExceeded(f"{limit // 1048576} MiB 초과")
        data = r.read(limit + 1)
        if len(data) > limit:
            raise SizeLimitExceeded(f"{limit // 1048576} MiB 초과")
        if r.getheader("Content-Length") and int(r.getheader("Content-Length")) != len(data):
            raise ValueError("길이 불일치")
        return r.status, r.getheader("Content-Type", ""), data
    finally:
        conn.close()


class Network:
    def __init__(self, folder, person, policy):
        self.base = folder
        self.person = person
        self.policy = policy
        self.state = folder / "hosts.json"
        self.hosts = load(self.state, {})
        self.prior_files = {}
        self.session = []

    def stop(self, host, reason):
        self.hosts.setdefault(host, {})["stop"] = reason + " " + now()
        _disk(save, self.state, self.hosts)

    def hold(self, host, reason):
        self.stop(host, reason)
        raise OriginHold(host, reason)

    def checked_robots(self, host, rule, st):
        path = self.base / "robots" / (host + ".txt")
        if not st.get("hash") or st.get("hash") != rule.get("sha256"):
            self.hold(host, "robots 해시 변경 · 재검토 필요")
        raw = _disk(Path.read_bytes, path)
        if digest(raw) != st["hash"]:
            raise LocalInterrupt(f"저장된 robots 파일 손상 · {path}")
        return raw

    def missing_resource(self, job):
        return False

    def reserve_reset(self, host, job, exc):
        return False

    def send(self, host, job, delay):
        _komachine_scope(job)
        st = self.hosts.setdefault(host, {})
        time.sleep(max(0, st.get("last", 0) + delay - time.time()))
        asset = host == KOM and job.get("kind") in origin39.KINDS
        if asset:
            origin39.require_open(st, job)
        if asset and job["kind"] == "image":
            st["photo_requests37"] = st.get("photo_requests37", 0) + 1
            st["last_product37"] = identity(job["root"])[1]
            st["last_area37"] = job.get("area", "")
            st.pop("last_http37", None)
        elif asset:
            st["file_requests39"] = st.get("file_requests39", 0) + 1
            st["last_file_product39"] = identity(job["root"])[1]
            st["last_file_area39"] = job.get("area", "")
            st.pop("last_file_http39", None)
        st.update(last=time.time(), inflight=True)
        _disk(save, self.state, self.hosts)
        try:
            status, mime, data = request(job, self.session)
            job["http"] = status
            if asset:
                st["last_http37" if job["kind"] == "image" else "last_file_http39"] = status
                origin39.response(st, job, status, data)
                if status == 200 and job.get("blocked"):
                    raise PermissionError(
                        "HTTP 200 · 자료 응답 헤더의 차단·인증·호출 제한 확인 필요"
                    )
            robots_only = (
                job["kind"] == "robots"
                and job["method"] == "GET"
                and job["url"] == "https://" + host + "/robots.txt"
                and (
                    status == 404
                    and EMPTY_POLICY.get(host) == 404
                    or status
                    == IMAGE_ROBOTS.get(host)
                    == self.policy.get(host, {}).get("reviewed_robots")
                    or status == public11.ROBOTS.get(host)
                    and self.policy.get(host, {}).get("public11")
                )
            )
            if status != 200 and not robots_only:
                raise PermissionError(
                    "HTTP " + str(status) + (" · 차단 응답 확인 필요" if job.get("blocked") else "")
                )
            return data, mime
        except Exception as e:
            if asset and isinstance(e, SizeLimitExceeded):
                # A local size cap does not erase an actual, successful HTTP response.
                job["http"] = 200
                st["last_http37" if job["kind"] == "image" else "last_file_http39"] = 200
                origin39.response(st, job, 200, b"")
            if _preconnect_failure(e):
                raise LocalInterrupt(
                    f"PC 네트워크 또는 DNS 연결 확인 · {host} · {type(e).__name__}"
                ) from e
            if isinstance(e, ConnectionResetError) and self.reserve_reset(host, job, e):
                raise LocalInterrupt(
                    f"{host} · 연결 끊김 · 다시 실행하면 장애 시점 10분 후 한 번만 재개"
                ) from e
            if not (
                isinstance(e, SizeLimitExceeded)
                and job["kind"] in ("file", "image")
                or isinstance(e, PermissionError)
                and self.missing_resource(job)
            ):
                self.stop(host, str(e) if isinstance(e, PermissionError) else type(e).__name__)
            raise
        except KeyboardInterrupt:
            self.stop(host, "요청 중 사용자 중단")
            raise
        finally:
            st.update(last=time.time(), inflight=False)
            _disk(save, self.state, self.hosts)

    def public_basis(self, job):
        if public11.matches(job):
            return "공개 상품 11건 개별 예외 · 실측 GET"

    def robots_response(self, host, probe, delay):
        # No product request took place. Keep the first pending product out
        # of the attempted-item ledger when the origin's check failed.
        try:
            return self.send(host, probe, delay)
        except (OriginHold, LocalInterrupt):
            raise
        except Exception as exc:
            state = self.hosts[host]
            if not state.get("stop"):
                self.stop(host, "robots 확인 실패 · " + type(exc).__name__)
            raise OriginHold(host, "robots 확인 실패 · " + state["stop"]) from exc

    def fetch(self, job, delay, review=False):
        _komachine_scope(job)
        approved = self.public_basis(job)
        a = (
            urlsplit(job["url"])
            if approved and job["url"] == public11.DAARA_PDF
            else safe(job["url"])
        )
        host = a.hostname
        rule = self.policy.get(host, {})
        st = self.hosts.setdefault(host, {})
        if st.get("stop") or st.get("inflight"):
            raise OriginHold(host, st.get("stop") or "이전 요청 중단 확인 필요")
        if rule.get("hold") and not rule.get("enabled"):
            raise PermissionError(rule["hold"])
        if rule.get("owner") != self.person or not rule.get("review") or not rule.get("enabled"):
            raise PermissionError("출처·담당자·기존 중단 해제 검토 필요")
        if job.get("method") == "GET" and job["kind"] in ("image", "file"):
            code = self.prior_files.get(digest(job["url"].encode()))
            if code:
                job.update(previous_http=code)
                raise PermissionError(f"실측 HTTP {code} · 동일 파일 재요청 제외")
        if not re.fullmatch(r"[a-z0-9.-]+\.(?:com|net|kr|org|co|io|cn|jp|de|tw|com\.au)", host):
            raise PermissionError("미지원 호스트")
        delay = max(delay, rule.get("delay", 0))
        if review:
            probe = task("robots", "https://" + host + "/robots.txt", "정책")
            raw, _ = self.robots_response(host, probe, delay)
            if host in IMAGE_ROBOTS and probe["http"] != rule.get("reviewed_robots"):
                self.hold(host, "CDN robots 상태 변경 · 재검토")
            if host in public11.ROBOTS and probe["http"] != public11.ROBOTS[host]:
                self.hold(host, "자료 출처 robots 상태 변경")
            empty_status = public11.ROBOTS.get(host, IMAGE_ROBOTS.get(host, EMPTY_POLICY.get(host)))
            if b"<html" in raw.lower() or (
                not raw.strip() and (raw != b"" or empty_status != probe["http"])
            ):
                self.hold(host, "robots 응답 확인 필요")
            h = digest(raw)
            if rule.get("sha256") and h != rule["sha256"]:
                # Never silently replace a reviewed policy with the new body.
                st["observed_robots_sha256"] = h
                self.hold(host, "robots 해시 변경 · 재검토 필요")
            _disk(write, self.base / "robots" / (host + ".txt"), raw)
            st.update(hash=h, checked=time.time(), robots_status=probe["http"])
            _disk(save, self.state, self.hosts)
            return h
        scoped = host in IMAGE_ROBOTS
        if approved and rule.get("public11") is True:
            if not 0 <= time.time() - st.get("checked", 0) < 86400:
                self.fetch(task("robots", "https://" + host + "/robots.txt", "정책"), delay, True)
            raw = self.checked_robots(host, rule, st)
            if st.get("robots_status") != public11.ROBOTS.get(host, 200):
                self.hold(host, "공개 자료 출처 재검토 필요")
            if (
                job["url"] == public11.DAARA_PDF
                and not 0 <= time.time() - st.get("http_checked", 0) < 86400
            ):
                body, _ = self.robots_response(
                    host, task("robots", public11.DAARA_ROBOTS, "정책"), delay
                )
                if digest(body) != digest(raw):
                    self.hold(host, "다아라 HTTP 정책 변경")
                st.update(http_checked=time.time())
                _disk(save, self.state, self.hosts)
            rules = Protego.parse(raw.decode("utf-8-sig"))
            rate = rules.request_rate(UA)
            delay = max(
                delay,
                rules.crawl_delay(UA) or 0,
                rules.crawl_delay("VenfitEducation") or 0,
                rate.seconds / rate.requests if rate else 0,
            )
            job.update(robots_http=st["robots_status"], access_basis=approved)
            return self.send(host, job, delay)
        if (
            host in public11.ROBOTS
            or job["url"] in public11.ALLOWED
            or job["url"] in public11.EXTRA
            or rule.get("public11_only")
        ):
            raise PermissionError("실측한 상품과 자료의 연결 확인 필요")
        extra = supplements.source(job)
        if host in ("hiflux.com", "hiflux.net", "upload.wikimedia.org", "wikimedia.org"):
            if not extra or rule.get("supplement") != extra:
                raise PermissionError("검토한 상품 본문의 개별 공개 자료만 허용")
        catalog = scoped and rule.get("product_catalog") is True and reviewed_catalog(job)
        if scoped and (
            rule.get("reviewed_robots") != IMAGE_ROBOTS[host]
            or not (catalog or reviewed_image(job))
        ):
            raise PermissionError("검토된 상품 이미지·첨부 경로 외 요청 보류")
        if job.get("offline") and not (
            host == "www.daara.co.kr"
            and a.path == "/sell/prod_view.php"
            and a.query == "lang=ko"
            and self.session
        ):
            raise PermissionError("상품별 브라우저 응답 필요")
        if host == "pimg2.daara.co.kr":
            image = job["kind"] == "image" and re.fullmatch(
                r"/mc2?/(?:mem|prod)_img/(?:[0-9]+/)+/?(?:thumb_blog/)?[a-z0-9_][a-z0-9_.-]*\.(?:png|jpe?g|gif|webp)",
                a.path,
                re.I,
            )
            attachment = (
                job["kind"] == "file"
                and job.get("parent_seq") == 1
                and job["area"].startswith("상단 첨부/")
                and re.fullmatch(r"/mc2/mem_img/\d+/\d+/\d{8}/\d+_\d+\.pdf", a.path, re.I)
            )
            if (
                not (image or attachment)
                or a.query
                or job["method"] != "GET"
                or not job.get("root", "").startswith("https://www.daara.co.kr/sell/s_view.php?no=")
            ):
                raise PermissionError("다아라 사진·상단 PDF 파일만 허용 · 디렉터리 제외")
        device_file = (
            host == "www.devicemart.co.kr"
            and job["method"] == "GET"
            and job["kind"] == "file"
            and job.get("parent_seq") == 1
            and "#goods_file" in job["area"]
            and a.path == "/goods/download"
            and str(job.get("title") or "").lower().endswith(".pdf")
            and re.fullmatch(r"id=\d+&rank=\d+", a.query)
            and job.get("root")
            == "https://www.devicemart.co.kr/goods/view?no=" + a.query.split("&")[0][3:]
        )
        ss_photo = (
            host == "shop-phinf.pstatic.net"
            and job["kind"] == "image"
            and job.get("root", "").startswith("https://ssytms.com/product/")
            and re.fullmatch(
                r"/[0-9]{8}_\d+/[\w.-]+/[^/]+\.(?:jpg|png|jpeg|gif|webp)", a.path, re.I
            )
        )
        wiki_image = (
            host == "www.devicemart.co.kr"
            and job.get("source_path")
            and job["kind"] == "image"
            and job["area"].startswith("WIKI/")
            and not a.query
            and re.fullmatch(
                r"/data/category/category_tech/\d+/image/\d+\.(?:png|jpe?g|gif|webp)", a.path, re.I
            )
        )
        if host == "www.tradekorea.com" and a.path == "/product/download.do":
            raise PermissionError("robots 제외 · /product/download.do")
        if host == "www.gobizkorea.com" and a.path.startswith("/api/"):
            raise PermissionError("robots 제외 · /api/ · 저장된 공개 응답 필요")
        if not (
            ss_photo
            or wiki_image
            or device_file
            or scoped
            and reviewed_image(job)
            or linked_image(job)
            or linked_pdf(job)
        ) and not any(
            a.path.startswith(x) if x.endswith("/") else a.path == x
            for x in rule.get("paths", [])
            if x.startswith("/") and x != "/"
        ):
            raise PermissionError("경로 미검토")
        path = unquote(unquote(a.path)).lower()
        if (
            host == "www.devicemart.co.kr"
            and path == "/goods_process/get_html_to_string"
            and not re.fullmatch(
                r"url=/data/category/category_tech/[\w./-]+\.html", unquote(a.query)
            )
        ):
            raise PermissionError("WIKI 경로 대조 필요")
        if re.search(
            r"/(seller|mypage|mytradekorea|admin|api|exec|member|myshop|protected|login|cart|order)(/|$)",
            path,
        ) or (host == "www.tradekorea.com" and ("download.do" in path or "/p717482/" in path)):
            raise PermissionError("제외 경로")
        if not 0 <= time.time() - st.get("checked", 0) < 86400:
            if not rule.get("auto_check") or not rule.get("sha256"):
                self.hold(host, "robots 확인 필요·만료")
            self.fetch(task("robots", "https://" + host + "/robots.txt", "정책"), delay, True)
        raw = self.checked_robots(host, rule, st)
        if scoped:
            if raw or st.get("robots_status") != IMAGE_ROBOTS[host]:
                self.hold(host, "CDN robots 상태 미검증")
            job.update(
                robots_http=st["robots_status"],
                access_basis="승인된 상품 첨부 경로" if catalog else "승인된 상품 사진 경로",
            )
        elif not raw and (
            host not in EMPTY_POLICY
            or st.get("robots_status") != EMPTY_POLICY[host]
            or job["kind"] != "image"
            or not job.get("root", "").startswith("https://ssytms.com/product/")
        ):
            raise PermissionError("미검토 CDN 경로")
        if extra:
            job.update(robots_http=st["robots_status"], access_basis="검토한 원문 링크 · " + extra)
        rules = Protego.parse(raw.decode("utf-8-sig"))
        if not rules.can_fetch(job["url"], UA) or not rules.can_fetch(
            job["url"], "VenfitEducation"
        ):
            raise PermissionError("robots 제외")
        rate = rules.request_rate(UA)
        if rate:
            delay = max(delay, rate.seconds / rate.requests)
        return self.send(
            host,
            job,
            max(delay, rules.crawl_delay(UA) or 0, rules.crawl_delay("VenfitEducation") or 0),
        )


def key_for(job, product):
    parts = [job["method"], job["url"], job["body"]]
    if job["kind"] not in ("image", "file", "category", "gobiz_config", "gobiz_payment"):
        parts.append(product)
    return digest(json.dumps(parts).encode())


_LOCAL_FAILURES = {
    "gaierror",
    "herror",
    "OSError",
    "FileNotFoundError",
    "KeyError",
    "IndexError",
    "AttributeError",
    "TypeError",
    "저장 응답 없음",
}
_DAARA_FRAME = "https://www.daara.co.kr/sell/prod_view.php?lang=ko"


def _stored_after_restart(record, net):
    # A later resource may have interrupted the repair after a successful
    # single permitted restart. Only a complete, matching HTTP 200 will do.
    try:
        site, pid, _, _ = identity(record["root"])
        key = key_for(record, site + ":" + pid)
        meta = load(net.base / "cache" / key[:2] / (key + ".json"))
        if (
            not isinstance(meta, dict)
            or meta.get("key") != key
            or meta.get("http") != 200
            or not all(isinstance(meta.get(k), str) for k in ("sha256", "mime", "time"))
        ):
            return False
        get(net.base, meta["sha256"])
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def replayable_failure(record, net=None):
    """Return a repair candidate, never permission to bypass Network.fetch.

    HTTP 200 failures may only be reinspected using their original object.
    A missing response may be requested only after a known local failure.
    """
    if record.get("status") not in ("오류", "보류", "대체본 미확보"):
        return False
    if record.get("http") == 200:
        return bool(re.fullmatch("[a-f0-9]{64}", str(record.get("sha256", ""))))
    if (
        record.get("method") != "GET"
        or record.get("http") is not None
        or record.get("sha256")
        or record.get("previous_http")
        or record.get("prior_timeout")
        or not net
    ):
        return False
    reason = record.get("reason") or ""
    if reason not in _LOCAL_FAILURES and not reason.startswith("중단 잠금 "):
        return False
    url = record["url"]
    host = urlsplit(url).hostname
    rule = net.policy.get(host, {})
    state = net.hosts.get(host, {})
    key = digest(url.encode())
    recovery = state.get("recovery") or {}
    if recovery.get("url_hash") == key:
        # A newly reserved reset has not consumed its one retry yet. The
        # campaign network removes cooldown_until before making that request.
        if recovery.get("explicit_restart") is not True or host in getattr(
            net, "restart_required", ()
        ):
            return False
        if not state.get("cooldown_until") and not _stored_after_restart(record, net):
            return False
    return bool(
        rule.get("enabled")
        and rule.get("review")
        and rule.get("owner") == net.person
        and not (
            state.get("stop")
            or state.get("inflight")
            or key in state.get("skip", {})
            or key in net.prior_files
        )
    )


def _request_id(job):
    return job["method"], job["url"], job["body"]


def _replay_index(report, product, root, person, net):
    ready, blocked, denied = {}, {}, set()
    if report is None:
        return ready, blocked, denied
    if (
        not isinstance(report, dict)
        or report.get("product") != product
        or report.get("root") != root
        or report.get("owner") != person
        or not report.get("records")
    ):
        raise ValueError("재대조 원문 상품·담당 불일치")
    for n, x in enumerate(report["records"]):
        if (
            not isinstance(x, dict)
            or x.get("root", root) != root
            or x.get("method") not in ("GET", "POST")
            or not isinstance(x.get("url"), str)
            or not isinstance(x.get("body"), str)
            or (not n and (x.get("kind") != "page" or _request_id(x) != ("GET", root, "")))
        ):
            raise ValueError("재대조 원문 요청 식별 오류")
        key = _request_id(x)
        if (
            x.get("http") in (401, 403, 429)
            or x.get("previous_http") in (401, 403, 429)
            or re.search(r"HTTP (?:401|403|429)\b|로그인·차단·오류 화면", x.get("reason") or "")
        ):
            denied.add(urlsplit(x["url"]).hostname)
        if x.get("status") == "중복 참조":
            continue
        if x["method"] == "POST" and x.get("status") not in ("확보", "화면 틀"):
            blocked["GET", x["url"], ""] = dict(
                status="보류", reason="이전 POST 실패 · GET 전환 제외"
            )
        if x.get("status") in ("확보", "화면 틀") or (
            x.get("http") == 200 and replayable_failure(x, net)
        ):
            if (
                x.get("http") not in (200, None)
                or not x.get("sha256")
                or key in ready
                and ready[key]["sha256"] != x["sha256"]
            ):
                raise ValueError("재대조 원문 응답 식별 오류")
            ready[key] = x
        elif (
            x.get("http") is not None
            or x.get("previous_http")
            or x.get("prior_timeout")
            or (x.get("status") == "주소만 발견" and x.get("reason"))
            or (
                x.get("status") in ("보류", "오류", "대체본 미확보")
                and not replayable_failure(x, net)
            )
        ):
            blocked[key] = x
    return ready, blocked, denied


def _replay_response(folder, record):
    try:
        data = get(folder, record["sha256"])
        if record.get("bytes", len(data)) != len(data):
            raise ValueError("응답 길이 불일치")
    except (OSError, ValueError, TypeError) as e:
        raise LocalInterrupt("재대조 원문 복구 필요 · " + str(record["sha256"])) from e
    meta = dict(
        record,
        time=record.get("recorded"),
        mime=record.get("mime") or "",
        origin=record.get("original_origin") or record.get("origin"),
    )
    return meta, data


def _daara_frame_matches(root, html):
    doc = BeautifulSoup(html, "html.parser")
    frames = doc.select("iframe#etciframe[src]")
    return len(frames) == 1 and urljoin(root, frames[0]["src"]) == _DAARA_FRAME


def _daara_evidence(root, html):
    page = task("page", root, "상세")
    refs, _ = discover(root, page, html)
    doc = BeautifulSoup(html, "html.parser")
    summary = doc.select_one("#product-detail-section .seo-text-hidden")
    if not summary or not summary.get_text(strip=True):
        raise ValueError("상품 요약 없음")
    content = [
        re.sub(r"\s+", "", node.get_text(strip=True))
        for node in doc.select("h1,.product-gallery,#product-detail-section")
    ]
    return content, [_request_id(x) for x in refs]


def link_wiki_images(report):
    """Give consumers a display choice without changing the source record's status or hash."""
    rows = report["records"]
    valid = {
        x["seq"]: x
        for x in rows
        if x["kind"] == "image" and x["status"] == "확보" and x.get("sha256") and x.get("size")
    }

    def raster(x):
        y = valid.get(x["same_as"]) if x.get("status") == "중복 참조" else valid.get(x["seq"])
        return y if y and y["url"] == x["url"] and y["sha256"] == x.get("sha256") else None

    bases = {
        (x["parent_seq"], x["area"], x["url"]): raster(x)
        for x in rows
        if x.get("source_path") and x["area"].startswith("WIKI/") and x["area"].endswith("/src")
    }
    standards = {}
    if report["root"] in supplements.DEVICE:
        for y in valid.values():
            rule = public11.STANDARD.get(y["url"])
            if not rule or y.get("parent") != public11.WIKI["frame"]:
                continue
            if y["area"] != rule["area"] + ("/표준 폭" if y["url"] in public11.EXTRA else ""):
                continue
            for u in rule["sources"]:
                standards[y["parent_seq"], rule["area"], rule["primary"], u] = y
    for x in rows:
        if not x.get("primary") or not x.get("descriptor") or not x["area"].endswith("/srcset"):
            continue
        x.pop("display", None)
        primary = bases.get(
            (x["parent_seq"], x["area"][:-3], urljoin(report["root"], x["primary"]))
        )
        standard = standards.get((x["parent_seq"], x["area"], x["primary"], x["url"]))
        chosen = raster(x) or standard or primary
        if chosen:
            x["display"] = dict(
                seq=chosen["seq"],
                sha256=chosen["sha256"],
                size=chosen["size"],
                role="기본 그림"
                if chosen is primary
                else "표준 폭"
                if chosen is standard
                else "고배율 원본",
            )


class Collector:
    def __init__(self, folder, person, network=None):
        self.folder = folder
        self.person = person
        self.network = network
        self.cache = folder / "cache"

    def _daara_session(self, root, first, job, delay):
        # One anonymous GET can be necessary to obtain the product-bound
        # cookie. It never replaces the originally captured page or its cache.
        host = "www.daara.co.kr"
        if (
            job["url"] != _DAARA_FRAME
            or job.get("parent_seq") != 1
            or job.get("parent") != first["sha256"]
            or digest(job["url"].encode()) in self.network.hosts.get(host, {}).get("skip", {})
        ):
            raise PermissionError("다아라 상품 프레임 재요청 제외")
        original = _replay_response(self.folder, first)[1]
        if not _daara_frame_matches(root, original):
            raise PermissionError("다아라 프레임 주소 확인 필요")
        current, mime = self.network.fetch(task("page", root, "상세", root=root, seq=1), delay)
        try:
            inspect("page", current, mime, root)
            if not _daara_frame_matches(root, current) or (
                current != original
                and _daara_evidence(root, original) != _daara_evidence(root, current)
            ):
                raise ValueError("상품 자료 변경")
        except PermissionError:
            self.network.session = []
            self.network.stop(host, "차단 또는 상품 본문 확인 실패")
            raise
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            self.network.session = []
            raise PermissionError("다아라 기존 상품과 세션 대조 필요") from exc
        if not self.network.session:
            raise PermissionError("다아라 상품 세션 없음")

    def cached(self, job, path):
        """Validate index and blob as a unit before accepting a cache hit."""
        try:
            try:
                meta = json.loads(path.read_bytes())
            except FileNotFoundError:
                return None
            if not isinstance(meta, dict) or not all(
                isinstance(meta.get(k), str) for k in ("sha256", "mime", "time")
            ):
                raise ValueError("캐시 메타데이터 불완전")
            if meta.get("key", path.stem) != path.stem:
                raise ValueError("캐시 주소 대조 실패")
            return meta, get(self.folder, meta["sha256"])
        except (ValueError, FileNotFoundError) as exc:
            # A Daara frame remains tied to the current product's anonymous
            # page session. Its stale index must not strand a restarted pair.
            paired = bool(
                job["kind"] == "frame"
                and self.network
                and self.network.session
                and job["url"] == "https://www.daara.co.kr/sell/prod_view.php?lang=ko"
                and job.get("root", "").startswith("https://www.daara.co.kr/sell/s_view.php?no=")
            )
            if (
                job["method"] != "GET"
                or not self.network
                or (job.get("offline") and not paired)
                or getattr(self.network, "media", False)
            ):
                raise LocalInterrupt(f"캐시 원문 복구 필요 · {path}") from exc
            # Only the already-reviewed normal fetch path may refill a GET.
            # It still enforces per-host holds, path rules and skip history.
            job["cache_issue"] = "저장 응답 누락 또는 손상"
            return None
        except OSError as exc:
            raise LocalInterrupt(f"로컬 캐시 읽기 실패 · {path} · {exc}") from exc

    def collect(self, root, local=None, public=None, stage=2, *, replay=None, publish=True):
        if self.network:
            self.network.session = []
        site, pid, _, delay = identity(root)
        product = site + ":" + pid
        ready, blocked, denied = _replay_index(replay, product, root, self.person, self.network)
        if replay and public is None:
            public = replay.get("public")
        report = dict(
            product=product,
            owner=self.person,
            root=root,
            started=now(),
            records=[],
            issues=[],
            public=public or [],
            collector_version="3.3",
        )
        records = report["records"]
        gaps = report["issues"]
        if site == "GobizKOREA":
            report["public_sources"] = load(
                self.folder / "public_sources.json", (replay or {}).get("public_sources", [])
            )
            files = {x["file"] for x in public or []}
            if "gobiz_product_urls.csv" not in files:
                gaps.append("사이트맵 미연결")
            if "15108091.csv" not in files:
                gaps.append("공개 상품 CSV 미연결")
            if len(report["public_sources"]) != 5:
                gaps.append("공개 CSV 4종과 사이트맵 판본 확인 필요")
        queue = [task("page", root, "상세")]
        seen = {}
        config = None
        while queue:
            job = queue.pop(0)
            job.update(seq=len(records) + 1, root=root)
            records.append(job)
            kind = job["kind"]
            asset = (
                (local or {}).get(("ASSET", job["url"], ""))
                if kind in ("relative", "image", "file", "http_only", "alternative")
                else None
            )
            if kind == "alternative":
                job["alternate"] = True
            if (
                kind == "http_only"
                and not asset
                and job["url"] in public11.ALIASES
                and root in public11.ALLOWED[public11.ALIASES[job["url"]]]["roots"]
                and job.get("resource") == "image"
                and job["area"].endswith("/src")
            ):
                if job["url"] in supplements.ESM:
                    job["browser_url"] = public11.ALIASES[job["url"]]
                if job["url"] in supplements.ALI:
                    job.update(
                        browser_url=supplements.browser_image(job),
                        browser_review="2026-12-20 온라인 Chrome 159 · 자동 HTTPS 전환 후 인증서 이름 오류 · 검증한 최종 주소 별도 사용",
                    )
                job.update(original_path=job["url"], url=public11.ALIASES[job["url"]])
            if kind == "http_only":
                observed = supplements.browser_image(job)
                if observed:
                    job.update(
                        browser_url=observed,
                        browser_review="2026-12-19 Chrome 159 · 오프라인 currentSrc 및 요청 관측",
                    )
                    if not asset and (
                        ("GET", observed, "") in (local or {}) or ("GET", observed, "") in ready
                    ):
                        job.update(original_path=job["url"], url=observed)
            if kind in ("alternative", "http_only"):
                scope = supplements.candidate(job)
                rule = (
                    self.network.policy.get(urlsplit(job["url"]).hostname, {})
                    if self.network
                    else {}
                )
                supplied_key = (job["method"], job["url"], job["body"])
                cached_key = key_for(dict(job, kind=job["resource"]), product)
                approved = public11.matches(dict(job, kind=job["resource"]))
                if (
                    approved
                    or supplied_key in (local or {})
                    or supplied_key in ready
                    or supplied_key in blocked
                    or (self.cache / cached_key[:2] / (cached_key + ".json")).is_file()
                    or (scope and rule.get("enabled") and rule.get("supplement") == scope)
                ):
                    kind = job["resource"]
                    job.update(kind=kind)
                    job.pop("reason", None)
            if (
                kind == "relative"
                and _request_id(job) in ready
                and job["resource"] in ("image", "file")
            ):
                kind = job["resource"]
                job.update(kind=kind, offline=True)
            if asset and job.get("resource", kind) in ("image", "file"):
                kind = job.get("resource", kind)
                job.update(kind=kind, supplied_file=True)
                job.pop("reason", None)
            elif kind == "relative" and job["resource"] != "video":
                matches = (
                    []
                    if site == "komachine"
                    else [
                        u
                        for m, u, b in (local or {})
                        if m == "GET"
                        and unquote(urlsplit(u).path).endswith("/" + job["url"].lstrip("/"))
                    ]
                )
                if len(matches) == 1:
                    job.update(
                        original_path=job["url"], url=matches[0], kind=job["resource"], offline=True
                    )
                    kind = job["kind"]
                else:
                    gaps.append("실제 원본 주소 대조 필요 " + job["area"])
            if kind == "invalid_image":
                job.update(
                    status="주소 확인",
                    reason=job.get("reason") or "이미지 파일명 없음 · 디렉터리 요청 제외",
                )
                continue
            if kind == "http_only":
                reason = "HTTP 원문 주소 · 자동 전송 및 HTTPS 추정 제외"
                if job.get("browser_url"):
                    policy_result = (
                        "HTTPS robots 404, HTTP robots 301"
                        if job["url"] in supplements.ESM
                        else "HTTPS 인증서 검증 실패"
                    )
                    reason = (
                        "HTTP 원문 전송 보류 · 2026-12-19 브라우저 주소 점검 · " + policy_result
                    )
                job.update(status="주소 확인", reason=public11.REJECTED.get(job["url"], reason))
                if (
                    job["url"] in supplements.ALI
                    and job.get("browser_url")
                    and job["url"] in public11.REJECTED
                ):
                    job.update(
                        browser_review="2026-12-20 온라인 Chrome 159 · 자동 HTTPS 전환 후 인증서 이름 오류",
                        reason="2026-12-20 Chrome 인증서 이름 오류 · 기존 리디렉션의 최종 주소 HTTP 404",
                    )
                if job.get("hide_on_error"):
                    job["reason"] += " · 원문에서 로드 실패 시 숨김"
                continue
            if kind in SKIP:
                job["status"] = {
                    "skip": "제외",
                    "optional": "선택 안 함",
                    "video": "참조만",
                    "relative": "주소 확인",
                    "link": "링크 검토",
                    "alternative": "대체본 미확보",
                }[kind]
                if kind == "alternative" and job["url"] in public11.REJECTED:
                    job["reason"] = public11.REJECTED[job["url"]]
                    if (
                        job.get("primary")
                        and job["url"] in supplements.THUMBS
                        and root in supplements.DEVICE
                    ):
                        job["reason"] = (
                            "2026-12-20 Chrome HTTP 400 · Wikimedia 비표준 폭 · 표시용 자료 별도 기록"
                        )
                if kind == "alternative" and scope == "wiki_formula":
                    job["reason"] += " · 기존 robots 302, 이동 미추적"
                continue
            if stage == 1 and kind in ("file", "image"):
                job["status"] = "주소만 발견"
                continue
            key = key_for(job, product)
            if key in seen:
                prior = seen[key]
                job.update(status="중복 참조", same_as=prior["seq"], sha256=prior.get("sha256"))
                continue
            seen[key] = job
            if len(seen) > 500:
                reason = "상품별 500개 초과 · 남은 참조 검토"
                if len(seen) == 501:
                    gaps.append(reason)
                job.update(status="주소만 발견", reason=reason)
                continue
            cache = self.cache / key[:2] / (key + ".json")
            request_id = _request_id(job)
            previous = ready.get(request_id)
            if not previous and request_id in blocked:
                old = blocked[request_id]
                job.update(
                    {
                        k: old[k]
                        for k in ("http", "previous_http", "prior_timeout", "reason", "status")
                        if k in old
                    }
                )
                job["replay_blocked"] = True
                if (
                    old.get("http") == 200
                    and not old.get("sha256")
                    or job.get("status") not in ("보류", "오류", "대체본 미확보", "주소만 발견")
                ):
                    job["status"] = "보류"
                if not job.get("reason"):
                    job["reason"] = "이전 응답 검토 필요 · 재요청 제외"
                gaps.append("#" + str(job["seq"]) + " " + job["reason"])
                continue
            live = False
            try:
                supplied = None if previous else asset or (local or {}).get(request_id)
                cached = (
                    _replay_response(self.folder, previous)
                    if previous
                    else None
                    if supplied
                    else self.cached(job, cache)
                )
                # A Daara detail frame uses the anonymous page session. If an
                # interrupted stage left only the page, request the pair together
                # at the next explicit run. Do not restore or persist cookies.
                if (
                    site == "daara"
                    and kind == "page"
                    and cached
                    and self.network
                    and replay is None
                    and not supplied
                    and not getattr(self.network, "media", False)
                ):
                    pair = task("frame", _DAARA_FRAME, "상품 상세")
                    pair_key = key_for(pair, product)
                    if not self.cached(
                        pair, self.cache / pair_key[:2] / (pair_key + ".json")
                    ) and _daara_frame_matches(root, cached[1]):
                        cached = None
                if supplied:
                    data, mime = supplied
                    source = "제공본"
                elif cached:
                    meta, data = cached
                    mime = meta["mime"]
                    source = "재사용"
                    job.update(original_origin=meta.get("origin"), http=meta.get("http"))
                    if meta.get("robots_http"):
                        job.update(
                            robots_http=meta["robots_http"],
                            access_basis=meta.get("access_basis", ""),
                        )
                    if previous:
                        job["replayed"] = True
                        for name in ("previous_http", "prior_timeout", "supplied_file"):
                            if name in meta:
                                job[name] = meta[name]
                elif self.network:
                    host = urlsplit(job["url"]).hostname
                    if site == "komachine" and kind != "page":
                        if kind == "image" and host == KOM:
                            raise PermissionError("상품 사진 보완 대기")
                        if kind == "file" and host == KOM:
                            raise PermissionError("상품 첨부 보완 대기")
                        raise PermissionError(
                            KOM_HOLD if host == KOM else "코머신 상품 본문 외 자료 · 요청 제외"
                        )
                    if replay is not None and job["method"] != "GET":
                        raise PermissionError("재대조 시 POST 요청 제외")
                    if host in denied:
                        raise PermissionError("기존 HTTP 거부 출처 · 재요청 제외")
                    if replay is not None:
                        state = self.network.hosts.get(host, {})
                        recovery = state.get("recovery") or {}
                        if recovery.get("url_hash") == digest(job["url"].encode()) and not (
                            recovery.get("explicit_restart") and state.get("cooldown_until")
                        ):
                            raise PermissionError("이전 재개 사용 · 재요청 제외")
                    if (
                        replay is not None
                        and site == "daara"
                        and kind == "frame"
                        and not self.network.session
                        and not getattr(self.network, "media", False)
                    ):
                        self._daara_session(root, records[0], job, delay)
                    if self.network.policy.get(host, {}).get("enabled"):
                        print("  ", product, job["seq"], kind, host, flush=True)
                    data, mime = self.network.fetch(job, delay)
                    source = "신규"
                    live = True
                else:
                    raise PermissionError("저장 응답 없음")
                limit = response_limit(job)
                if len(data) > limit:
                    raise ValueError(f"{limit // 1048576} MiB 초과")
                h = _disk(store, self.folder, data)
                job.update(
                    sha256=h,
                    bytes=len(data),
                    mime=mime,
                    origin=source,
                    recorded=meta["time"] if source == "재사용" else now(),
                )
                job.update(inspect(kind, data, mime, job["url"]))
                if (
                    kind == "image"
                    and urlsplit(job["url"]).hostname in IMAGE_ROBOTS
                    and (not job.get("size") or min(job["size"]) < 45)
                ):
                    if (
                        site == "komachine"
                        and job.get("declared_size")
                        and job["declared_size"] == list(job.get("size") or [])
                    ):
                        job["small_image_match"] = True
                    else:
                        gaps.append("작은 이미지 · 원문 크기 대조 필요 #" + str(job["seq"]))
                if (
                    kind == "image"
                    and job.get("width")
                    and job.get("height")
                    and list(job.get("size", [])) != [job["width"], job["height"]]
                ):
                    gaps.append("갤러리 원본 크기 불일치 #" + str(job["seq"]))
                if job["format"] == "미검증 첨부":
                    gaps.append("첨부 형식 검토 #" + str(job["seq"]))
                if kind == "gobiz_config":
                    config = dict(
                        sha256=h, originalUrl=gobiz.payload(kind, data, job["url"])["originalUrl"]
                    )
                if kind in HTML or kind in ("company_json", "gobiz_detail"):
                    refs, missing = discover(root, job, data, config)
                    gaps.extend(missing)
                    # A build change is a per-product review marker. It is not
                    # an HTTP denial and must never overwrite a real host hold.
                    for ref in refs:
                        ref.update(parent=h, parent_seq=job["seq"])
                        queue.append(ref)
                    queue.sort(key=lambda r: r["kind"] in ("image", "file"))
                if source != "재사용" and not asset:
                    _disk(
                        save,
                        cache,
                        dict(
                            key=key,
                            sha256=h,
                            mime=mime,
                            time=job["recorded"],
                            origin=source,
                            http=job.get("http"),
                            robots_http=job.get("robots_http"),
                            access_basis=job.get("access_basis"),
                        ),
                    )
                job["status"] = "화면 틀" if job.get("shell") else "확보"
            except LocalInterrupt:
                raise
            except Exception as e:
                if kind == "page" and isinstance(e, OriginHold):
                    raise
                if live and (
                    isinstance(e, PermissionError)
                    or kind == "page"
                    or urlsplit(job["url"]).hostname in IMAGE_ROBOTS
                ):
                    self.network.stop(
                        urlsplit(job["url"]).hostname, "차단 또는 상품 본문 확인 실패"
                    )
                reason = (
                    str(e)
                    if isinstance(e, (PermissionError, ValueError)) and len(str(e)) < 90
                    else type(e).__name__
                )
                if job.get("alternate"):
                    job.update(status="대체본 미확보", reason=reason)
                else:
                    job.update(
                        status="보류" if isinstance(e, PermissionError) else "오류", reason=reason
                    )
                    gaps.append("#" + str(job["seq"]) + " " + reason)
        if site == "DeviceMart":
            link_wiki_images(report)
        crosscheck(self.folder, report)
        report["status"] = (
            "미확보"
            if records[0]["status"] != "확보" and not public
            else "부분 확보"
            if gaps
            or any(
                r["status"] in ("주소만 발견", "링크 검토", "주소 확인", "대체본 미확보")
                for r in records
            )
            else "발견 자료 확보·대조 전"
        )
        report["finished"] = now()
        if not publish:
            return report
        file = self.folder / "reports" / site / (pid + ".json")
        if file.exists():
            old = file.read_bytes()
            _disk(write, self.folder / "history" / site / pid / (digest(old) + ".json"), old)
        _disk(save, file, report)
        return report
