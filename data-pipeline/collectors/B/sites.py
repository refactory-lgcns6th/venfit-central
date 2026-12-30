"""Pure discovery. Resolve only verified mappings on the same site build."""

import json
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

import gobiz
import public11
from bs4 import BeautifulSoup

SITES = {
    "buykorea.org": ("buyKOREA", "A", 10, r"/ec/prd/selectGoodsDetail\.do", "goodsSn"),
    "www.tradekorea.com": ("tradeKorea", "A", 10, r"/product/detail/P(\d+)(?:/[^/]*)?", None),
    "www.komachine.com": (
        "komachine",
        "B",
        20,
        r"/[a-z]{2}/companies/[^/]+/products/(\d+)(?:-[^/]+)?/?",
        None,
    ),
    "www.bearingt.com": ("Daedanhae", "C", 15, r"/goods/goods_view\.php", "goodsNo"),
    "ssytms.com": (
        "SsangyongTMS",
        "C",
        10,
        r"/product/(?:[^/]+/)?(\d+)(?:/category/\d+/display/\d+)?/?",
        None,
    ),
    "www.daara.co.kr": ("daara", "D", 15, r"/sell/s_view\.php", "no"),
    "www.devicemart.co.kr": ("DeviceMart", "D", 15, r"/goods/view", "no"),
    "www.gobizkorea.com": ("GobizKOREA", "", 15, r"/products/GDS_([A-Za-z0-9_-]+)/?", None),
}
SITES["bearingt.com"] = SITES["www.bearingt.com"]

# All 16 gallery keys in the 12 rendered pages matched this build's img.src.
# Product catalog links are built separately from product.files in this build.
GALLERY_BUILD = "33d1bee38e94f96d96aadf386c680a2ed171e5af"
# B39 allows both reviewed builds only for the same bound product fields.
BODY_BUILD = "98f3981cb5039453149cf3ad40fe6d45013f9d3b"
PRODUCT_BUILDS = (GALLERY_BUILD, BODY_BUILD)
PRODUCT_PAGE = "/companies/[slug]/products/[id]"
GALLERY_KEY = r"product/(?:[A-Za-z0-9_-]+\.(?:jpg|png)|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})"
CATALOG_KEY = r"product-catalog/(?:[\w-][\w .()-]{0,220}\.(?i:pdf|dwg)|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})"


def safe(u):
    a = urlsplit(u)
    decoded = unquote(unquote(u))
    if (
        a.scheme != "https"
        or a.netloc != a.hostname
        or re.search(
            r"[\x00-\x1f\\]|(?:^|/)\.\.(?:/|$)|[?&](?:[^=&]*(?:token|signature|session|password|secret|credential|apikey|api_key)|auth|key|sid)=",
            decoded,
            re.I,
        )
    ):
        raise ValueError("HTTPS 주소·경로·인증 매개변수 확인")
    return a


def identity(u):
    a = safe(u)
    if a.hostname not in SITES:
        raise ValueError("대상 몰 아님")
    site, owner, delay, pattern, key = SITES[a.hostname]
    m = re.fullmatch(pattern, a.path)
    if not m:
        raise ValueError("상세 경로 불일치")
    if key:
        q = parse_qs(a.query, keep_blank_values=True)
        if set(q) != {key} or len(q[key]) != 1 or not re.fullmatch("[0-9]+", q[key][0]):
            raise ValueError("상품번호 쿼리 확인")
        pid = q[key][0]
    else:
        pid = m[1]
        if a.query and not (
            site == "SsangyongTMS" and set(parse_qs(a.query, keep_blank_values=True)) == {"icid"}
        ):
            raise ValueError("목록 원본 URL 필요")
    if pid == "0" or len(pid) > 80:
        raise ValueError("잘못된 번호")
    return site, pid, owner, delay


def task(kind, url, area, method="GET", body="", **extra):
    return dict(kind=kind, url=url, area=area, method=method, body=body, **extra)


def hiflux_index(element):
    """Only the cross-selling table, not the valve diagrams preceding it."""
    table = element.find_parent("table")
    if not table:
        return False
    links = table.select("a[href]")
    return len(links) >= 6 and all(
        re.fullmatch(
            r"https://hiflux\.net/bbs/board\.php\?bo_table=E_product\d+(?:&.*)?", a["href"]
        )
        for a in links
    )


def products_ld(doc):
    def walk(obj):
        if isinstance(obj, list):
            for item in obj:
                yield from walk(item)
        elif isinstance(obj, dict):
            if obj.get("@type") in ("Product", "ProductGroup"):
                yield obj
            for name in ("@graph", "hasVariant"):
                if name in obj:
                    yield from walk(obj[name])

    for s in doc.select('script[type="application/ld+json"]'):
        yield from walk(json.loads(s.string or "null"))


def js_object(literal):
    # Decode the string and then the JSON. Never evaluate JS.
    return json.loads(json.loads('"' + literal.replace("\\'", "'") + '"'))


def _unique_object(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("코머신 내장 JSON 중복 키")
    return result


def komachine_product(doc, root, pid):
    """Only trust a unique product and company bound to the requested URL."""
    scripts = doc.select("script#__NEXT_DATA__")
    if (
        len(scripts) != 1
        or not scripts[0].string
        or scripts[0].has_attr("src")
        or scripts[0].get("type", "application/json") != "application/json"
    ):
        raise ValueError("코머신 내장 JSON 식별 불가")
    app = json.loads(scripts[0].string, object_pairs_hook=_unique_object)
    try:
        pp = app["props"]["pageProps"]
        product = pp["product"]
        company = pp.get("company", {})
        firm = product["company"]
        query = app.get("query", {})
        slug = unquote(urlsplit(root).path.split("/")[3])
        if (
            str(product["id"]) != pid
            or firm["slug"] != slug
            or not isinstance(query, dict)
            or not isinstance(company, dict)
        ):
            raise ValueError("상품·업체 불일치")
        if query and (
            str(query.get("id", "")).split("-", 1)[0] != pid or query.get("slug") != slug
        ):
            raise ValueError("코머신 query 상품번호·업체 불일치")
        if company and (
            company.get("id") != firm.get("id")
            or company.get("slug") != slug
            or type(company.get("id")) is not int
            or company["id"] <= 0
        ):
            raise ValueError("코머신 회사 응답 불일치")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("코머신 상품 본문 식별 불가") from exc
    return app, product, company, query


def discover(root, job, data, config=None):
    site, pid, _, _ = identity(root)
    kind = job["kind"]
    base = root if kind == "detail" else job["url"]
    refs = []
    gaps = []

    def add(k, u, area, post=None, **extra):
        if not u or u.startswith(("#", "javascript:", "mailto:", "tel:")):
            return
        if (
            site == "komachine"
            and k in ("image", "file", "frame")
            and not u.startswith(("https://", "http://", "//"))
        ):
            refs.append(
                task(
                    "relative",
                    u,
                    area,
                    resource=k,
                    reason="코머신 본문 상대경로 · 주소 추정 제외",
                    **extra,
                )
            )
            return
        # This editor emits Windows-style root-relative paths. Accept only
        # numbered image files in the category of this exact WIKI frame.
        if site == "DeviceMart" and area.startswith("WIKI/") and k == "image":
            candidate = u.replace("\\", "/")
            match = re.fullmatch(
                r"/data/category/category_tech/([0-9]+)/image/[0-9]+\.(?:png|jpe?g|gif|webp)",
                candidate,
                re.I,
            )
            if match and parse_qs(urlsplit(base).query).get("url") == [
                f"/data/category/category_tech/{match[1]}/{match[1]}.html"
            ]:
                extra["source_path"] = u
                u = candidate
        original = u
        u = urljoin(base, u.strip()).split("#")[0]
        if original != u:
            extra["source_url"] = original
        try:
            safe(u)
        except ValueError:
            if (
                site == "daara"
                and k == "image"
                and re.fullmatch(r"\\/editor/uploaded/\d+/img/\d+\.png\\", original)
            ):
                refs.append(
                    task(
                        "invalid_image",
                        u,
                        area,
                        resource=k,
                        source_url=original,
                        reason="원문 주소 양끝 역슬래시 · 경로 추정 제외",
                    )
                )
                gaps.append(area + " 주소 검토 필요")
                return
            if u.startswith("http://"):
                try:
                    safe("https://" + u[7:])
                except ValueError:
                    pass
                else:
                    if k == "skip":
                        refs.append(task("skip", u, area, **extra))
                        return
                    refs.append(task("http_only", u, area, resource=k, **extra))
                    return
            gaps.append(area + " 주소 검토 필요")
            return
        if k == "image" and urlsplit(u).path.endswith("/") and not urlsplit(u).query:
            refs.append(task("invalid_image", u, area, resource=k, **extra))
            gaps.append(area + " 파일명 없는 디렉터리 주소")
            return
        if k == "image" and site == "DeviceMart":
            if re.fullmatch(
                r"https://www\.devicemart\.co\.kr/admin/skin/webidas/images/filetype-icons/32/file_extension_[\w-]+\.png",
                u,
            ):
                refs.append(task("skip", u, area, reason="파일 형식 아이콘 · 첨부 링크 별도 확인"))
                return
            if (
                u
                == "https://www.devicemart.co.kr/data/skin/fruit_puro_gls/images/common/noimage.gif"
            ):
                refs.append(task("skip", u, area, reason="원문에 사진 없음 표시"))
                return
        refs.append(task(k, u, area, "GET" if post is None else "POST", post or "", **extra))

    def check(ok, label):
        if not ok:
            gaps.append(label)

    def media(node, area):
        for i, e in enumerate(
            node.select(
                'img,image-node,iframe,a[href],source,video,[style*="url("],object[data],embed[src]'
            ),
            1,
        ):
            label = f"{area}/{i}"
            if e.find_parent(["noscript", "template"]):
                continue
            if site in ("buyKOREA", "tradeKorea"):
                target = e.get("href") if e.name == "a" else e.get("src")
                if (
                    target in ("http://www.asungvalve.com", "http://www.hiflux.net")
                    and e.name == "a"
                ):
                    add("skip", target, label, reason="공급사 홈페이지 · 이동 제외")
                    continue
                if target and target.startswith("https://hiflux.net/") and hiflux_index(e):
                    add("skip", target, label, reason="타 상품 안내표 · 원문만 보존")
                    continue
            if e.name == "a":
                u = e.get("href", "")
                if re.search(r"\.(?:jpe?g|gif|webp|png|bmp)(?:[?#]|$)", u, re.I):
                    add("image", u, label)
                elif (
                    e.has_attr("download")
                    or re.search(
                        r"\.(pdf|zip|docx?|xlsx?|pptx?|dwg|dxf|step|stp|hwp|csv|rar|igs|stl)(?:[?#]|$)|download|filedown",
                        u,
                        re.I,
                    )
                    or "fileLink" in e.get("class", [])
                ):
                    add("file", u, label, title=e.get_text(" ", strip=True)[:180])
                elif (
                    u
                    and not u.startswith("#")
                    and "/mypage/" not in u
                    and "/goods/catalog?" not in u
                ):
                    add("link", u, label)
                continue
            if e.name in ("video", "iframe", "embed", "object") or e.find_parent("video"):
                u = e.get("src") or e.get("data-src") or e.get("data")
                if u and u.endswith("get_html_to_string?url="):
                    continue
                if u and re.search("youtube|youtu.be|vimeo", u):
                    add("video", u, label)
                elif u and "googletagmanager" not in u:
                    add(
                        "file"
                        if ".pdf" in u.lower()
                        else "frame"
                        if e.name == "iframe"
                        else "video",
                        u,
                        label,
                    )
                continue
            for attr in (
                "ec-data-src",
                "data-src",
                "data-original",
                "xoriginal",
                "data-zoom",
                "data-lazy-src",
                "src",
                "srcset",
                "data-srcset",
                "style",
            ):
                u = e.get(attr, "")
                if not u:
                    continue
                urls = [u]
                if attr == "style":
                    urls = re.findall(r'url\([\'"]?([^\'")]+)', u)
                if "srcset" in attr:
                    parts = [s.strip().split(None, 1) for s in u.split(",") if s.strip()]
                    urls = [s[0] for s in parts]
                for ix, v in enumerate(urls):
                    if (
                        site == "tradeKorea"
                        and attr == "data-src"
                        and e.get("data-type") == "video"
                        and re.match(
                            r"https://(?:www\.)?(?:youtube(?:-nocookie)?\.com/(?:watch\?|embed/)|youtu\.be/)",
                            v,
                        )
                    ):
                        add(
                            "video",
                            v,
                            label + "/data-src",
                            reason="동영상 주소 참조 · 미리보기 사진 별도",
                        )
                        continue
                    if v.startswith("data:") or re.search(
                        r"NoImage_300\.gif|no-img\.gif|blank\.gif|loading\.gif|btn_wish_|/design/skin/admin/",
                        v,
                        re.I,
                    ):
                        continue
                    k = "image"
                    if site == "SsangyongTMS" and (
                        "ThumbImage" in e.get("class", [])
                        or re.search(r"20250726_.+/00[1-4]\.jpg", v)
                        or "-0032028229.png" in v
                    ):
                        k = "skip"
                    if site == "Daedanhae" and "/t50_" in v:
                        k = "skip"
                    if site == "DeviceMart" and area == "WIKI" and e.name == "img":
                        if (
                            attr == "srcset"
                            and v.startswith("//upload.wikimedia.org/")
                            and e.get("src", "")
                            .replace("\\", "/")
                            .startswith("/data/category/category_tech/")
                        ):
                            add(
                                "alternative",
                                v,
                                label + "/" + attr,
                                resource="image",
                                primary=e["src"].replace("\\", "/"),
                                descriptor=parts[ix][1] if len(parts[ix]) == 2 else "1x",
                                reason="WIKI 외부 고배율 대체본 · 기본 그림 별도 검사",
                            )
                            continue
                        math = (
                            e.parent.select_one("math")
                            if attr == "src"
                            and "mwe-math-fallback-image-inline" in e.get("class", [])
                            else None
                        )
                        if (
                            math
                            and v.startswith(
                                "https://wikimedia.org/api/rest_v1/media/math/render/svg/"
                            )
                            and e.get("aria-hidden") == "true"
                            and e.get("alt", "").strip()
                            and math.get("alttext")
                            in (e["alt"], r"{\displaystyle " + e["alt"] + "}")
                            and math.annotation
                            and math.annotation.get_text(strip=True) == math["alttext"]
                        ):
                            add(
                                "alternative",
                                v,
                                label + "/" + attr,
                                resource="image",
                                formula=math["alttext"],
                                reason="WIKI 외부 대체 SVG · 동일 MathML 수식 확인",
                            )
                            continue
                    attrs = dict(alt=e.get("alt"), title=e.get("title"))
                    if (
                        site == "komachine"
                        and e.name == "image-node"
                        and attr == "src"
                        and all(
                            re.fullmatch(r"[1-9]\d{0,5}", str(e.get(dim, "")))
                            for dim in ("width", "height")
                        )
                    ):
                        attrs["declared_size"] = [int(e["width"]), int(e["height"])]
                    if (
                        site == "buyKOREA"
                        and e.name == "img"
                        and attr == "src"
                        and re.fullmatch(
                            r"""this\.style\.display\s*=\s*['"]none['"]\s*;?""",
                            e.get("onerror", "").strip(),
                        )
                    ):
                        attrs["hide_on_error"] = True
                    add(k, v, label + "/" + attr, **attrs)

    def areas(css):
        for i, e in enumerate(doc.select(css)):
            media(e, f"{css}[{i + 1}]")

    if kind == "gobiz_detail":
        if site != "GobizKOREA" or base != gobiz.PRODUCT + pid:
            raise ValueError("상위 상품 불일치")
        obj = gobiz.payload(kind, data, base)
        gobiz.references(obj, config, job, add, media, check)
        return refs, gaps
    if kind == "company_json":
        if data.lstrip().startswith(b"<"):
            doc = ET.fromstring(data)
            check(
                doc.findtext("resultCd") == "0000" and doc.find("body") is not None,
                "회사 XML 응답 확인",
            )
            if "/info/data.do" in base:
                check(doc.find("body/data") is not None, "회사 기본정보 없음")
            return refs, gaps
        obj = json.loads(data)
        check(
            isinstance(obj, dict) and "body" in obj and str(obj.get("resultCd", "0000")) == "0000",
            "회사 응답 구조 확인",
        )
        return refs, gaps
    doc = BeautifulSoup(data, "html.parser", from_encoding="utf-8")
    if kind == "page":
        if (
            site == "GobizKOREA"
            and doc.select_one("#root:empty")
            and doc.select_one("script[type=module][src]")
            and pid not in str(doc)
        ):
            job["shell"] = True
            sources = gobiz.page_jobs(doc, pid, root, task)
            if sources:
                job["build"] = gobiz.BUILD
                return sources, []
            return [], ["빈 #root · 확인되지 않은 상품 또는 화면 버전"]
        canonical = doc.select_one('meta[property="og:url"],link[rel=canonical]')
        if canonical:
            u = canonical.get("content") or canonical.get("href")
            if u and identity(urljoin(root, u))[:2] != (site, pid):
                raise ValueError("상세 페이지 상품번호 불일치")
        elif pid not in str(doc):
            raise ValueError("상품번호 확인 불가")
    if kind in ("detail", "frame"):
        wiki = (
            kind == "frame"
            and site == "DeviceMart"
            and "/goods_process/get_html_to_string?" in base
        )
        media(doc, "WIKI" if wiki else kind)
        if wiki and root in public11.supplements.DEVICE:
            refs.extend(list(public11.original_diagrams(refs)))
            refs.extend(list(public11.standard_diagrams(refs, data)))
        if site == "daara" and kind == "frame":
            # The editor keeps both an escaped JS string and a visible HTML copy.
            # Compare them as data without evaluating script or guessing file names.
            memo = re.search(
                r'\blet\s+memo_\s*=\s*("(?:\\.|[^"\\])*")\s*;', data.decode(errors="replace")
            )
            editor = doc.select_one("#editor_memo")
            if memo and editor:
                try:
                    raw = BeautifulSoup(json.loads(memo[1]), "html.parser")
                    visible = [x.get("src", "") for x in editor.select("img")]
                    embedded = [x.get("src", "") for x in raw.select("img")]
                    job["editor_compare"] = dict(
                        visible=visible, embedded=embedded, equal=visible == embedded
                    )
                    if visible != embedded:
                        media(raw, "편집기 내장본")
                        gaps.append("편집기와 표시 본문 이미지 목록 차이")
                except ValueError:
                    gaps.append("편집기 내장본 판독 필요")
        check(doc.get_text(strip=True) or refs, "빈 하위 문서")
    elif kind == "zoom":
        areas("#dv-img-list2, .prdImg, .thumbnail, #imgArea")
        for e in doc.select("img.BigImage"):
            add("image", e.get("src"), "확대")
        check(refs, "확대 원본 확인 필요")
    elif site == "buyKOREA":
        if kind == "page":
            code = doc.select_one(".code-PID dd")
            if not code or code.get_text(strip=True) != pid:
                raise ValueError("화면 PID 불일치")
            init = re.search(
                r'goodsDetailTool\.init\s*\(.{0,1500}?goodsSn[\'"\s:]+(\d+)', str(doc), re.S
            )
            if init and init[1] != pid:
                raise ValueError("초기화 PID 불일치")
            seller = re.search(r"""saleEntpId['"\s:]+([\w-]+)""", data.decode(errors="ignore"))
            if seller:
                job["saleEntpId"] = seller[1]
            check(seller, "판매자 ID 확인 필요")
            check(doc.select_one("#tab-detail-product .bk-pd-wrap"), "상세 본문 없음")
            areas("#dv-img-list,.swiper-gallery-thumbs,#tab-detail-product .bk-pd-wrap")
            js = doc.select('script[src*="ctgryList_"]')
            check(js or doc.select_one(".dv-navigate-area:not(:empty)"), "분류 경로 필요")
            for e in js:
                add("category", e["src"], "분류")
            for path in [
                "companyInformation/html.do",
                "company/info/data.do",
                "company/phototwo/data.do",
                "company/infotwo/data.do",
            ]:
                shell = "html.do" in path
                add(
                    "company" if shell else "company_json",
                    path,
                    "회사/" + path,
                    "" if shell else "goodsSn=" + pid,
                )
            for e in doc.select(".dv-area-certification button[goodsinfocd]"):
                if e.get("goodssn", pid) != pid:
                    raise ValueError("인증 PID 불일치")
                add(
                    "cert",
                    "certiPopup.do?" + urlencode(dict(goodsSn=pid, goodsInfoCd=e["goodsinfocd"])),
                    "인증",
                    "",
                )
            if doc.select_one("#dv-imgZoom-view-btn"):
                add("zoom", "imgZoomPopup.do?goodsSn=" + pid, "확대", "")
            if doc.select_one(".code-PID button.btn-download"):
                add("optional", "pdf/goods/downloadPdf.do", "요약 PDF", "pdfSn=" + pid + "&pdfNm=")
        elif kind == "cert":
            media(doc, "인증")
        elif kind == "company":
            for e in doc.select("iframe[src]"):
                add("frame", e["src"], "회사")
        buttons = (
            "#dv-product-data-area [data-goodsinfocd][data-goodsinfosn]"
            if kind == "page"
            else "button[goodsinfocd][goodsinfosn],button[data-goodsinfocd][data-goodsinfosn]"
        )
        for e in doc.select(buttons):
            args = dict(
                goodsSn=pid,
                goodsInfoCd=e.get("data-goodsinfocd") or e.get("goodsinfocd"),
                goodsInfoSn=e.get("data-goodsinfosn") or e.get("goodsinfosn"),
            )
            add(
                "file",
                "goodsFileDownload.do?" + urlencode(args),
                "첨부/" + e.get_text(strip=True)[:70],
            )
        if kind == "cert":
            check(any(t["kind"] == "file" for t in refs), "인증 파일 확인 필요")
    elif site == "komachine":
        app, product, company, query = komachine_product(doc, root, pid)
        build = app.get("buildId")
        bound = (
            app.get("page") == PRODUCT_PAGE
            and set(query) == {"slug", "id"}
            and query["id"] == unquote(urlsplit(root).path.rstrip("/").split("/")[-1])
            and bool(company.get("id"))
        )
        check(bound, "회사·상품 연결 근거 미확인")
        if build not in PRODUCT_BUILDS:
            job["changed_build"] = True
            gaps.append("코머신 빌드 변경 · 자료 경로 재검토 필요")
        elif bound:
            job["product_build"] = build
        languages = product.get("i18n")
        if not isinstance(languages, list) or not all(
            isinstance(x, dict)
            and isinstance(x.get("locale"), str)
            and x["locale"]
            and isinstance(x.get("description") or "", str)
            for x in languages
        ):
            gaps.append("상품 언어별 본문 구조 확인 필요")
            languages = []
            bound = False
        job["product_data"] = dict(
            id=pid,
            company_id=company.get("id"),
            stockNo=product.get("stockNo"),
            locales=[x["locale"] for x in languages],
        )
        for lang in languages:
            try:
                media(BeautifulSoup(lang.get("description") or "", "html.parser"), lang["locale"])
            except (TypeError, ValueError):
                gaps.append("본문 자료 주소 확인 필요 " + lang["locale"])
        for field, k in [("images", "image"), ("files", "file"), ("videos", "video")]:
            entries = product.get(field)
            if not isinstance(entries, list):
                if field != "videos" or entries is not None:
                    gaps.append(field + " 구조 확인 필요")
                continue
            file_ids = (
                [entry.get("id") for entry in entries if isinstance(entry, dict)]
                if k == "file"
                else []
            )
            for i, x in enumerate(entries):
                if not isinstance(x, dict):
                    gaps.append(field + "/" + str(i) + " 항목 확인 필요")
                    continue
                u = x.get("url") or x.get("path") or x.get("src")
                if u and not isinstance(u, str):
                    gaps.append(field + "/" + str(i) + " 경로 형식 확인 필요")
                    continue
                meta = dict(
                    title=x.get("title"),
                    languages=x.get("languages"),
                    ref_id=x.get("id"),
                    width=x.get("originalWidth"),
                    height=x.get("originalHeight"),
                    main=x.get("isMain"),
                )
                reviewed = (
                    bound
                    and build in PRODUCT_BUILDS
                    and u == x.get("path")
                    and not x.get("url")
                    and not x.get("src")
                )
                if u and u.startswith(("https://", "//", "http://")):
                    try:
                        add(k, u, field + "/" + str(i), **meta)
                    except ValueError:
                        gaps.append(field + "/" + str(i) + " 주소 확인 필요")
                elif k == "image" and reviewed and u and re.fullmatch(GALLERY_KEY, u):
                    add(
                        "image",
                        "https://cdn.komachine.com/media/" + u,
                        field + "/" + str(i),
                        original_path=u,
                        gallery_build=build,
                        **meta,
                    )
                elif (
                    k == "file"
                    and reviewed
                    and u
                    and re.fullmatch(CATALOG_KEY, u)
                    and type(x.get("id")) is int
                    and x["id"] > 0
                    and file_ids.count(x["id"]) == 1
                ):
                    add(
                        "file",
                        "https://cdn.komachine.com/media/" + u,
                        field + "/" + str(i),
                        original_path=u,
                        catalog_build=build,
                        **meta,
                    )
                elif u and k == "video":
                    refs.append(task("video", u, field + "/" + str(i), **meta))
                elif u:
                    refs.append(
                        task(
                            "relative",
                            u,
                            field + "/" + str(i),
                            resource=k,
                            reason="코머신 자료 경로 미확인 · 상대경로만 보존",
                            **meta,
                        )
                    )
                elif k != "video":
                    gaps.append(field + " 경로 없음")
    elif site == "tradeKorea":
        ids = {t["value"] for t in doc.select("input[id=productno][value]") if t["value"].isdigit()}
        if ids and ids != {pid}:
            raise ValueError("tradeKorea 상품번호 불일치")
        firms = {
            t["value"] for t in doc.select("input[id=businessno][value]") if t["value"].isdigit()
        }
        if firms:
            job["businessno"] = sorted(firms)
        check(doc.select_one("#DESCRIPTION"), "DESCRIPTION 없음")
        areas("#img_popup_contents_org,#DESCRIPTION")
        # Record the control, never execute JavaScript or guess a download
        # destination from the handler. The original HTML is the evidence.
        controls = doc.select(
            "#DESCRIPTION .file_area a,#DESCRIPTION .file_area button,"
            "#DESCRIPTION .fileLink,#DESCRIPTION [download]"
        )
        for i, button in enumerate(controls, 1):
            target = (button.get("href") or "").strip()
            if (
                button.name != "a"
                or not target
                or target.lower().startswith(("#", "javascript:", "data:", "blob:"))
                or button.has_attr("onclick")
            ):
                label = f"첨부 버튼 {i} · 동작·목적지 검토 필요"
                gaps.append(label)
                refs.append(
                    task(
                        "link",
                        root,
                        f"첨부 버튼/{i}",
                        reason=label,
                        title=button.get_text(" ", strip=True)[:180],
                        dynamic_control=True,
                    )
                )
    elif site == "Daedanhae":
        check(doc.select_one("#frmView") and doc.select_one("#detail"), "옵션 또는 설명 없음")
        areas("#mainImage,#testZoom,#magnifyImage,#detail")
        source = data.decode(errors="ignore")
        for pair in re.finditer(r"""['"](setGoodsNo|setOptionFl)['"]\s*:\s*['"](\w+)""", source):
            job[pair[1]] = pair[2]
        if job.get("setGoodsNo", pid) != pid:
            raise ValueError("대단해 설정 상품번호 불일치")
        for m in re.finditer(
            r'\b(detailKeyID|magnifyKeyID)\[(\d+)\]\s*=\s*("(?:\\.|[^"\\])*")', source
        ):
            try:
                fragment = json.loads(m[3])
            except ValueError:
                gaps.append("이미지 배열 판독 필요 " + m[1] + " " + m[2])
                continue
            media(BeautifulSoup(fragment, "html.parser"), m[1] + "[" + m[2] + "]")
        for i, e in enumerate(doc.select('a[href*="gd_change_image"] img[src]'), 1):
            add("skip", e["src"], "축소/" + str(i), reason="썸네일 참조만")
    elif site == "daara":
        for css, attr in [
            ("#mainSwiperEl img[data-zoom]", "data-zoom"),
            ("a[data-fancybox=productGallery]", "data-src"),
        ]:
            for i, e in enumerate(doc.select(css), 1):
                add("image", e.get(attr), "확대/" + attr + "/" + str(i), alt=e.get("alt"))
        for e in doc.select("#mainSwiperEl [data-youtube-url]"):
            add("video", e["data-youtube-url"], "상품 영상")
        for i, e in enumerate(
            doc.select(".product-gallery .product-gallery__actions .product-card__tooltip a[href]"),
            1,
        ):
            add("file", e["href"], "상단 첨부/" + str(i), title=e.get_text(" ", strip=True))
        for e in doc.select(".product-thumb-slide img,#mainSwiperEl img"):
            add("skip", e.get("src"), "축소/표시")
        for e in doc.select("#etciframe[src]"):
            add("frame", e["src"], "상품 상세", offline=True)
        check(any(r["kind"] == "frame" for r in refs), "상세 프레임 없음")
        check(doc.select_one("#product-detail-section .seo-text-hidden"), "숨김 설명 없음")
    elif site == "SsangyongTMS":
        source = data.decode(errors="ignore")
        match = re.search(r"\biProductNo\s*=\s*(\d+)", source)
        if match and match[1] != pid:
            raise ValueError("쌍용TMS iProductNo 불일치")
        for m in re.finditer(
            r"""\b(single_option_stock_data|option_stock_data|option_value_mapper|option_data)\s*=\s*'((?:\\.|[^'\\])*)'""",
            source,
        ):
            if not m[2]:
                continue
            try:
                job[m[1]] = js_object(m[2])
            except ValueError:
                gaps.append(m[1] + " JSON 확인 필요")
        check(doc.select_one("#prdDetail"), "상품 설명 없음")
        areas(".prdImg,#prdDetailImg,#prdDetail,#CommonEvent2")
        areas("#prdInfo")
        refs[:] = [
            r
            for r in refs
            if not (r["kind"] == "link" and "/product/image_zoom2.html?" in r["url"])
        ]
        for e in doc.select('a[href*="image_zoom2.html"]'):
            if parse_qs(urlsplit(e["href"]).query).get("product_no") == [pid]:
                add("zoom", e["href"], "확대")
        check(any(r["kind"] == "zoom" for r in refs), "확대 문서 주소 확인")
    elif site == "DeviceMart":
        values = {
            e["value"]
            for e in doc.select("#select_option_lay input[name=option_select_goods_seq][value]")
            if e["value"]
        }
        if values and values != {pid}:
            raise ValueError("디바이스마트 선택 상품번호 불일치")
        areas(
            "#goods_thumbs .slides_container,#goods_description,#goods_file,#goods_wiki,#exchange_guide table.cdtl_tbl"
        )
        for e in doc.select("#goods_thumbs input.view_image[value]"):
            add("image", e["value"], "대표")
        full = {v["url"] for v in refs if v["kind"] == "image"}
        for i, e in enumerate(doc.select('#goods_thumbs img[src*="thumbView."]'), 1):
            # Never request a guessed file. Match only a second URL actually
            # present in the visible gallery or the view_image input.
            candidate = urljoin(root, e["src"]).replace("thumbView.", "view.")
            if candidate in full:
                add(
                    "skip",
                    e["src"],
                    "축소/" + str(i),
                    full_source=candidate,
                    reason="대표 사진과 연결된 60px 축소본",
                )
            else:
                add("image", e["src"], "연결 확인/축소/" + str(i))
        slot = doc.select_one("#goods_description .goods_description")
        if not slot or not slot.decode_contents().strip():
            if "/goods/view_contents" in str(doc):
                add("detail", "/goods/view_contents?no=" + pid + "&setMode=pc&zoom=1", "상세")
            else:
                gaps.append("상세 요청 확인")
    elif site == "GobizKOREA":
        areas(
            "#productDetail,.product-detail,.product-gallery,#product-details,.product-details,.product-image,.product-view,.product-specifications,.certificate"
        )
        for e in doc.find_all(
            string=re.compile(r"^\s*(Product Details|Specifications|R&D Certificate)\s*$", re.I)
        ):
            section = e.find_parent(["section", "article"])
            if section and "Related Products" not in section.get_text():
                media(section, "상품 영역")
        gaps.append("웹 상세·갤러리·인증·마지막 규격 행 실화면 대조 필요")
    if kind == "page":
        if site in ("daara", "SsangyongTMS"):
            try:
                for entry in products_ld(doc):
                    imgs = entry.get("image") or []
                    for i, v in enumerate(imgs if isinstance(imgs, list) else [imgs], 1):
                        link = v.get("url") if isinstance(v, dict) else v
                        if isinstance(link, str):
                            add("skip" if site == "daara" else "image", link, "JSON-LD/" + str(i))
            except ValueError:
                gaps.append("상품 JSON-LD 판독 필요")
        if site in ("DeviceMart", "SsangyongTMS", "GobizKOREA"):
            for e in doc.select('meta[property="og:image"]'):
                add("image", e.get("content"), "대표 메타")
        check(any(r["kind"] in ("image", "relative") for r in refs), "상품 이미지 확인 필요")
    return refs, gaps
