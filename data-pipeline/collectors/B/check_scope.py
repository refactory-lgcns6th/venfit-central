"""Read-only reconciliation independent of the fetch queue."""

import csv
import io
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import gobiz
import public11
import supplements
from bs4 import BeautifulSoup
from engine import get, inspect, load, write
from sites import BODY_BUILD, CATALOG_KEY, GALLERY_KEY, PRODUCT_BUILDS, PRODUCT_PAGE
from sites import GALLERY_BUILD as GALLERY_BUILD

fields = {
    "buyKOREA": {
        "상품 식별": ".code-PID dd",
        "상품명": ".goods-info h1.title-sub",
        "판매자": "#btn-dv-entpIdName",
        "가격·거래": ".goods-price,.dv-goodsdtl-shipping-info,.quantity-area",
        "상품 설명": "#tab-detail-product .bk-pd-wrap",
        "갤러리": "#dv-img-list img",
    },
    "tradeKorea": {
        "상품명": ".productSection_1_title",
        "분류": "ul.breadcrumb li",
        "판매 조건": ".information .group_1,.information .group_2",
        "거래 속성": "#ATTRIBUTES .tableView",
        "공급사": "#COMPANY .companyWrap,.productSection_2_left .company_name a",
        "설명": "#DESCRIPTION",
        "갤러리": "#img_popup_contents_org img",
    },
    "Daedanhae": {
        "상품명": "#frmView .item_detail_tit h3",
        "분류": ".location_select",
        "판매 정보": ".item_detail_list dl",
        "선택·기본행": "table.option_display_area,#frmView select",
        "대표": "#mainImage img",
        "확대": "#testZoom img,#magnifyImage img",
        "설명": "#detail .detail_explain_box",
        "배송": "#delivery",
        "교환": "#exchange",
    },
    "daara": {
        "분류": ".seller-info__breadcrumb-list",
        "상품명": "h1.seller-info__title",
        "가격": ".product-details__price .price-info",
        "제품정보": "table.specs__table",
        "거래": ".product-details__trade-info .trade-info__item",
        "상세 프레임": "iframe#etciframe",
        "판매사": "#company-section",
        "확대": "#mainSwiperEl img[data-zoom]",
    },
    "SsangyongTMS": {
        "분류": ".xans-product-headcategory",
        "상품명": ".infoArea .headingArea,.infoArea h1,.infoArea h2",
        "기본 정보": ".xans-product-detaildesign table",
        "가격": "#span_product_price_text,input#product_price",
        "주문 조건": ".guideArea .info,#totalProducts",
        "본문": "#prdDetail",
        "거래 안내": "#CommonEvent2",
        "배송·교환": "#prdInfo",
    },
    "DeviceMart": {
        "상품정보": "#goods_view .goods_spec_table",
        "판매가": ".sell_price",
        "수량·단가": "#select_option_lay .goods_option_table",
        "대표": "#goods_thumbs .slides_container",
        "상세 영역": "#goods_description",
        "관련자료": "#goods_file",
        "WIKI": "#goods_wiki",
        "거래 안내": "#exchange_guide table.cdtl_tbl",
    },
}
images = {
    "buyKOREA": "#dv-img-list,#tab-detail-product .bk-pd-wrap",
    "tradeKorea": "#DESCRIPTION,#img_popup_contents_org",
    "Daedanhae": "#detail,#mainImage,#testZoom,#magnifyImage",
    "daara": "#mainSwiperEl",
    "SsangyongTMS": "#prdDetail,#CommonEvent2,#prdInfo",
    "DeviceMart": "#goods_thumbs,#goods_description,#exchange_guide,#goods_file,#goods_wiki",
}


def norm(url):
    return unquote(url).split("#")[0]


def money(t):
    return re.sub(r"\s+", "", t.get_text(strip=True)) if t else ""


def daara_model_warnings(doc):
    """Compare explicit ASCO model numbers only. A name is not proof of file contents."""

    def codes(s):
        return set(re.findall(r"8553[A-Z]\d{3}(?:MO)?", re.sub(r"\s+", "", s.upper())))

    product = set()
    for tr in doc.select("table.specs__table tr"):
        if money(tr).startswith("모델명"):
            product.update(codes(money(tr)))
    if len(product) != 1:
        return []
    warnings = []
    for a in doc.select(".product-gallery__actions .product-card__tooltip a[href]"):
        names = codes(money(a))
        if names and not product.intersection(names):
            warnings.append(
                "상품 모델 "
                + next(iter(product))
                + " · 첨부 파일명 "
                + ", ".join(sorted(names))
                + " · 적용 대상 확인 필요"
            )
    return warnings


def check_diagrams(r, bodies, marks, notes, check):
    rows = r["records"]
    by_seq = {j["seq"]: j for j in rows}
    for frame in [v for v in rows if v.get("kind") == "frame" and v["seq"] in bodies]:
        if (
            r["root"] not in supplements.DEVICE
            or "/goods_process/get_html_to_string?" not in frame["url"]
        ):
            continue
        group = [v for v in rows if v.get("parent_seq") == frame["seq"]]
        pairs = [v for v in group if v.get("primary")]
        if frame.get("sha256") != public11.WIKI["frame"]:
            if pairs:
                notes.append("WIKI 새 판본 · 표준 폭 연결 재검토")
            continue
        expected = []
        for e in bodies[frame["seq"]].select("img[src][srcset]"):
            for item in e["srcset"].split(","):
                address, scale = item.strip().split()
                expected.append(
                    (urljoin(frame["url"], address), scale, e["src"].replace("\\", "/"))
                )
        check(
            "원문과 배율별 주소·기본 그림 일치",
            len(expected) == 6
            and expected == [(v["url"], v.get("descriptor"), v["primary"]) for v in pairs],
        )
        actual = {v["url"] for v in group if v["kind"] == "image" and v["status"] == "확보"}
        originals = {urljoin(frame["url"], path) for _, _, path in expected}
        marks["기본 도면 확보"] = len(actual & originals)
        check("세 기본 도면 원본", len(actual & originals) == 3)
        marks["고배율 주소 그대로 확보"] = sum(u in actual for u, _, _ in expected)
        marks["표준 폭 고유 파일"] = len(actual & set(public11.STANDARD))
        count = 0
        substituted = 0
        for x in pairs:
            d = x.get("display", {})
            f = by_seq.get(d.get("seq"))
            if (
                not f
                or f.get("status") != "확보"
                or f["kind"] != "image"
                or f.get("parent_seq") != frame["seq"]
            ):
                continue
            if f.get("sha256") != d.get("sha256") or f.get("size") != d.get("size"):
                continue
            spec = public11.STANDARD.get(f["url"])
            if (
                not spec
                or spec["area"] != x["area"]
                or spec["primary"] != x["primary"]
                or f.get("size") != spec["size"]
            ):
                continue
            if f["url"] == x["url"] and d.get("role") == "고배율 원본":
                count += 1
            elif (
                x["url"] in spec["sources"]
                and d.get("role") == "표준 폭"
                and x["url"] not in actual
            ):
                if f["url"] in public11.EXTRA and not public11.matches(f):
                    continue
                count += 1
                substituted += 1
        marks["표준 폭으로 연결한 참조"] = substituted
        marks["고배율 표시 가능"] = count
        check("배율별 표시 파일 대조", count == 6)
        notes.append(
            f"고배율 6자리 중 {count}자리 표시 가능 · 표준 폭 {substituted}자리 · 원래 주소 판정 유지"
        )


def check_public(root, r, check, marks, notes, verified):
    pid = r["product"].split(":")[1]
    catalog = {
        "15108091.csv": "상품고유번호",
        "15132499.csv": "상품번호",
        "15132513.csv": "상품번호",
        "15132523.csv": "카탈로그아이디",
        "gobiz_product_urls.csv": "product_url",
    }
    sources = {x["file"]: x for x in r.get("public_sources", [])}
    check("공개 4종과 사이트맵 목록", set(sources) == set(catalog))
    for name, col in catalog.items():
        if name not in sources:
            continue
        source = sources[name]
        h = source["sha256"]
        label = name.split(".")[0]
        try:
            data = get(root, h)
            if source["bytes"] != len(data):
                raise ValueError("길이")
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp949")
            matched = []
            index = 0
            for index, row in enumerate(csv.DictReader(io.StringIO(text)), 1):
                if row[col] == (r["root"] if col == "product_url" else pid):
                    matched.append((index, h, row))
            given = [(x["row"], x["sha256"], x["values"]) for x in r["public"] if x["file"] == name]
            check(label + " 행·판본 일치", index == source["rows"] and given == matched)
            marks[label + " 연결 행"] = len(matched)
            if name in ("15108091.csv", "gobiz_product_urls.csv"):
                check(label + " 필수 연결", len(matched))
            notes.append(
                label
                + " "
                + (", ".join(str(m[0]) for m in matched) + "행" if matched else "일치 행 없음")
            )
            verified.add(h)
        except (OSError, KeyError, ValueError, csv.Error):
            check(label + " 검사", 0)


def check_gobiz_detail(folder, r, check, marks, notes, success, scan):
    pid = r["product"].split(":")[1]

    def piece(kind):
        found = success(kind)
        if len(found) != 1:
            return {}
        return json.loads(get(folder, found[0]["sha256"]))["data"]

    data = piece("gobiz_detail")
    config = piece("gobiz_config")
    terms = piece("gobiz_payment")
    check("웹 상품 식별", data.get("gdsCd") == pid and data.get("gdsId") == "GDS_" + pid)
    check(
        "공급사 정보", bool((data.get("engEntNm") or data.get("entNm")) and data.get("coFndnDay"))
    )
    marks["공급사 주요 상품"] = int(bool(data.get("majrPrdct")))
    if data and not data.get("majrPrdct"):
        notes.append("상품 API에 공급사 주요 상품 미기재")
    check("Product Details", bool(data.get("dtlExpln")))
    check("Specifications", bool(data.get("adis") and data.get("hsCd") and data.get("engCtgryNm")))
    check(
        "Trade & Shipping", bool(data.get("prcCnds") and data.get("dfryCnd") and data.get("kywd"))
    )
    marks["판매지역"] = int(bool(data.get("ntslHopeSareaCds")))
    if data and not data.get("ntslHopeSareaCds"):
        notes.append("상품 API에 희망 판매지역 미기재")
    if pid in ("GS2025010245548", "GS2025050746525"):
        check(
            "기준 화면 공급사 주요 상품·판매지역",
            bool(data.get("majrPrdct") and data.get("ntslHopeSareaCds")),
        )
    check("결제 코드표", bool(terms))
    check("원본 이미지 설정", bool(config))
    check("웹 상품 이미지", len(success("image")))
    if not data:
        return
    body = gobiz.description(data["dtlExpln"])
    scan(body, "상세 설명")
    text = body.get_text(" ", strip=True)
    certs = [c for c in data.get("certs") or [] if c.get("fileSeCd") == "CERT"]
    marks["인증 표시 행"] = len(certs)
    specs = [
        (a.get("engNm") or a.get("adiInfoCd"), " ".join(str(a.get("adiInfoVl") or "").split()))
        for a in data.get("adis") or []
    ]
    payment = {c["cdVl"]: c.get("cdEngNm") or c.get("cdNm") for c in terms}
    codes = [v.strip() for v in (data.get("dfryCnd") or "").split(",")]
    methods = [payment.get(v) for v in codes]
    method = ", ".join(m or "미확인" for m in methods)
    check("결제 수단 코드 일치", bool(codes) and all(methods))
    prices = data.get("prcCnds") or []
    delivery = [p.get("gdsDlvryCndCd") for p in prices]
    check("가격 행별 인도 조건", bool(delivery) and all(delivery))
    notes.append(
        "결제 "
        + str(method or "미확인")
        + " · 인도 조건 "
        + ", ".join(str(x or "미확인") for x in delivery)
    )
    if pid in ("GS2025010245548", "GS2025050746525"):
        check("결제 수단 T/T", bool(method and method.split(" (")[0] == "T/T"))
        check("화면 EXW", bool(prices) and all(x == "EXW" for x in delivery))
    main = [
        data.get("engGdsNm") or data.get("gdsNm"),
        data.get("gdsCd"),
        data.get("brndNm"),
        data.get("mdlNm"),
        data.get("engCtgryNm"),
        data.get("plorNatnEngNm") or data.get("plor"),
        data.get("hsCd"),
        data.get("minPrchs") or "Negotiable",
    ]
    count = sum(bool(str(x or "").strip()) for x in main) + sum(bool(a and b) for a, b in specs)
    marks["표시 규격 행"] = count
    marks["추가 규격 행"] = len(specs)
    photos = [x.get("imgPath") for x in data.get("images") or [] if x.get("imgPath")]
    gallery = [x for x in r["records"] if x["area"].startswith("갤러리/")]
    detail = [x for x in r["records"] if x["area"].startswith("본문 사진/")]
    if pid in ("GS2025010245548", "GS2025050746525"):
        check("기준 화면 사진 3장", len(photos) == 3)
    check("갤러리 배열·순서", bool(photos) and photos == [x.get("original_path") for x in gallery])
    check(
        "본문 사진 배열·순서",
        bool(photos) and photos[:3] == [x.get("original_path") for x in detail],
    )
    if config and gallery:
        template = config["originalUrl"]

        def connected(x):
            src = quote(x["original_path"], safe="/-_.!~*'()")
            u = template.replace("{path}", src).replace("{width}", "")
            if u.startswith("//"):
                u = "https:" + u
            elif u.startswith("/"):
                u = "https://www.gobizkorea.com/api" + u
            return (
                u == x["url"]
                and x.get("sha256")
                and x.get("config_sha256") == success("gobiz_config")[0]["sha256"]
                and x.get("parent") == success("gobiz_detail")[0]["sha256"]
                and x["status"] in ("확보", "중복 참조")
            )

        check("사진 주소·응답 연결", all(connected(x) for x in gallery + detail))
    if pid == "GS2025010245548":
        check(
            "밸브 규격 8행·수량별 가격",
            count == 8
            and len(prices) == 1
            and prices[0].get("prcEnCd") == "03"
            and prices[0].get("prc") is None,
        )
        check(
            "HS Code·마지막 규격",
            str(data.get("hsCd")) == "8481201000"
            and len(specs) == 1
            and specs[-1] == ("Size(Capacity)", "Double Pilot Check Valve"),
        )
        check(
            "역류방지 밸브 설명",
            all(
                t.lower() in text.lower()
                for t in ("Crane", "Pilot Pressure", "Load Holding", "Safety and Stability")
            ),
        )
        check(
            "인증 2행·날짜",
            [
                (c.get("certNm"), c.get("certInst"), str(c.get("certYmd")).replace("-", ""))
                for c in certs
            ]
            == [
                ("ISO9001", "오라이언인증", "20231110"),
                ("ISO14001", "엠아이티인증원", "20241203"),
            ],
        )
    if pid == "GS2025050746525":
        check(
            "센서 규격 9행·단가",
            count == 9
            and len(prices) == 1
            and prices[0].get("prc") == 100
            and prices[0].get("crncyUnitCd") == "USD"
            and prices[0].get("qty") == 1,
        )
        check(
            "HS Code·마지막 규격",
            str(data.get("hsCd")) == "9025803090"
            and len(specs) == 2
            and specs[0] == ("Size(Capacity)", "90 x 50.4 x 40.5 mm")
            and specs[-1]
            == ("Package Includes", "with sensor protective cover, total length is 141.9mm"),
        )
        check(
            "통신 설명 4종·덮개",
            all(t.lower() in text.lower() for t in ("PoE", "Wi-fi", "LoRaWAN", "RS-485", "141.9")),
        )
        check("표시 인증 행 대조", not certs)
    if r.get("screen_check"):
        screen = r["screen_check"]
        check(
            "선택·확대·본문 크기 일치",
            len(screen["zoom"]) == len(photos)
            and screen["zoom"] == screen["photos"]
            and screen["zoom"] == [[x["url"], *x["size"]] for x in gallery if x.get("size")],
        )
        check(
            "화면 규격 행·상품번호",
            len(screen["spec"]) == count and "Product Code\n" + pid in screen["spec"],
        )
        check("화면 인증 행", len(screen["cert"]) == len(certs))
        check(
            "화면 결제·인도조건",
            bool(all(methods) and delivery)
            and all(
                s in screen["trade"] for s in [m.split(" (")[0] for m in methods] + delivery if s
            ),
        )
        notes.append(
            "실제 응답 오프라인 표시 대조 · 인증 행의 링크·버튼 "
            + str(sum(v[1] for v in screen["cert"]))
            + "개"
        )
    notes.append(
        "표시 규격 "
        + str(count)
        + "행 · 인증 "
        + str(len(certs))
        + "행 · 인증 파일은 별도 연결이 있는 경우만 검사"
    )


def assess(root, r, verified):
    key = r["product"]
    site, pid = key.split(":")
    records = r["records"]
    issues = []
    marks = {}
    evidence = []
    miss = []
    notes = []
    checked = set()
    urls = {norm(x["url"]) for x in records}
    urls.update(norm(x["original_path"]) for x in records if x.get("original_path"))

    def check(name, n):
        marks[name] = int(n)
        if not n:
            issues.append(name)

    def expected(url, where, parent=None):
        if not url or url.startswith(("data:", "blob:", "javascript:")):
            return
        u = urljoin(parent or r["root"], url)
        if norm(u) not in urls:
            miss.append((where, u))

    def scan(d, where, parent=None):
        for img in d.select("img,image-node"):
            if img.find_parent("noscript"):
                continue
            for a in (
                "ec-data-src",
                "data-src",
                "src",
                "xoriginal",
                "data-zoom",
                "data-original",
                "data-lazy-src",
                "data-big",
                "data-image",
                "srcset",
                "data-srcset",
            ):
                u = img.get(a)
                if not u or re.search(
                    r"NoImage_300\.gif|blank\.gif|loading\.gif|no-img\.gif|btn_wish_|/design/skin/admin/|/images/icon/icon_zoom\.gif",
                    u,
                    re.I,
                ):
                    continue
                if site == "daara" and where == "상단" and a != "data-zoom":
                    continue
                if site == "DeviceMart":
                    u = u.replace("\\", "/")
                if "srcset" in a:
                    for token in u.split(","):
                        if token.strip():
                            expected(token.split()[0], where, parent)
                else:
                    expected(u, where, parent)
        for link in d.select("a[href]"):
            if re.search(
                r"\.(?:pdf|zip|hwp|docx?|xlsx?|stp|dwg|pptx?)\b|download\.do", link["href"], re.I
            ):
                expected(link["href"], where + " 첨부", parent)

    bodies = {}
    for i, x in enumerate(records, 1):
        if x["seq"] != i:
            issues.append("순번 불일치 #" + str(i))
        if i > 1:
            parent = x.get("parent_seq", 0)
            if (
                not 0 < parent < i
                or not x.get("parent")
                or records[parent - 1].get("sha256") != x["parent"]
            ):
                issues.append("상위 원문 연결 #" + str(i))
        if x["status"] == "중복 참조":
            origin = x.get("same_as", 0)
            if not 0 < origin < i or any(
                x.get(n) != records[origin - 1].get(n) for n in ("url", "method", "body", "sha256")
            ):
                issues.append("중복 참조 연결 #" + str(i))
        if x["status"] not in ("확보", "화면 틀"):
            continue
        h = x["sha256"]
        try:
            key_fmt = (
                h,
                x["kind"],
                x.get("format"),
                x.get("bytes"),
                x["url"] if x["url"] in public11.STANDARD else "",
            )
            if key_fmt not in verified:
                data = get(root, h)
                if len(data) != x["bytes"]:
                    raise ValueError("파일 길이")
                fmt = inspect(x["kind"], data, x["mime"], x["url"])
                if fmt["format"] != x["format"]:
                    raise ValueError("형식")
                if fmt.get("size") and list(fmt["size"]) != list(x.get("size") or []):
                    raise ValueError("크기")
                if fmt.get("pages") != x.get("pages"):
                    raise ValueError("PDF 쪽수")
                if fmt.get("members") != x.get("members"):
                    raise ValueError("도면 ZIP 내부 파일")
                if fmt.get("header") != x.get("header"):
                    raise ValueError("도면 헤더")
                verified.add(key_fmt)
            if x["kind"] in ("page", "frame", "detail", "cert", "zoom"):
                bodies[x["seq"]] = BeautifulSoup(get(root, h), "html.parser", from_encoding="utf-8")
            checked.add(h)
        except Exception as e:
            issues.append("원문 재검사 실패 #" + str(x["seq"]) + " " + type(e).__name__)
    d = bodies.get(1)

    def success(t):
        return [x for x in records if x["kind"] == t and x["status"] == "확보"]

    if site == "GobizKOREA":
        check_public(root, r, check, marks, notes, verified)
        if d and records[0].get("shell"):
            notes.append("초기 HTML은 앱 화면 틀 · 별도 상세 응답 대조")
            check_gobiz_detail(root, r, check, marks, notes, success, scan)
        else:
            check("웹 상품 식별", bool(d and pid in d.get_text(" ", strip=True)))
            for label in ("Product Details", "Specifications", "Trade & Shipping"):
                check(label, bool(d and label.lower() in d.get_text(" ", strip=True).lower()))
            check("웹 상품 이미지", len(success("image")))
            if d:
                for block in d.select(
                    "#productDetail,.product-detail,.product-gallery,.product-details"
                ):
                    scan(block, "웹 상세")
    elif not d:
        issues.append("최초 상품 HTML")
    elif site == "komachine":
        check("내장 JSON 고유성", len(d.select("script#__NEXT_DATA__")) == 1)
        state = json.loads(d.select_one("#__NEXT_DATA__").string)
        pp = state["props"]["pageProps"]
        p = pp["product"]
        build = state.get("buildId")
        if build not in PRODUCT_BUILDS:
            issues.append("코머신 빌드 변경")
        if build == BODY_BUILD:
            notes.append("코머신 상품별 사진·첨부 원문 대조")
        if records[0].get("product_build", build) != build:
            issues.append("코머신 빌드 대장 불일치")
        check("상품 상세 경로", state.get("page") == PRODUCT_PAGE)
        check("상품번호", str(p["id"]) == pid)
        company = pp.get("company") or {}
        query = state.get("query") or {}
        path = unquote(urlsplit(r["root"]).path).rstrip("/").split("/")
        check(
            "요청 ID와 업체",
            set(query) == {"slug", "id"}
            and query.get("id") == path[-1]
            and path[-1].partition("-")[0] == pid
            and query.get("slug") == p["company"]["slug"] == path[3],
        )
        check(
            "업체 연결",
            company.get("slug") == p["company"]["slug"]
            and company.get("id") is not None
            and company["id"] == p["company"].get("id"),
        )
        check("회사 정보", len(company.get("i18n") or []))
        marks["모델 목록"] = len(p.get("stockNo") or [])
        marks["회사 자료(선택)"] = len(company.get("files") or [])
        titles = [t["locale"] for t in p["i18n"] if str(t.get("name") or "").strip()]
        marks["한국어 상품명"] = int("ko" in titles)
        check("원문 상품명", len(titles))
        if "ko" not in titles:
            notes.append(
                "한국어 원문 이름 없음 · 이름이 있는 언어 " + (", ".join(titles) or "없음")
            )
        for lang in p["i18n"]:
            desc = lang.get("description") or ""
            marks["본문 글자 " + lang["locale"]] = len(desc)
            if desc:
                scan(BeautifulSoup(desc, "html.parser"), lang["locale"])
            elif lang["locale"] == "ko":
                notes.append("한국어 설명 필드 비어 있음")
        for field in ["images", "files", "videos"]:
            marks[field] = len(p.get(field) or [])
            for position, item in enumerate(p.get(field) or []):
                raw = item.get("url") or item.get("path") or item.get("src")
                if (
                    field in ("images", "files")
                    and raw
                    and not raw.startswith(("https://", "http://", "//"))
                ):
                    label = field + "/" + str(position)
                    matches = [x for x in records if x["area"] == label]
                    pattern = GALLERY_KEY if field == "images" else CATALOG_KEY
                    if (
                        build == BODY_BUILD
                        and (not matches or not matches[0].get("original_path"))
                        and "코머신 자료 경로 미확인" not in issues
                    ):
                        issues.append("코머신 자료 경로 미확인")
                    if len(matches) != 1:
                        issues.append("자료 순번 " + label)
                    else:
                        ref = matches[0]
                        if (
                            ref.get("original_path", ref["url"]) != raw
                            or ref.get("ref_id") != item.get("id")
                            or ref.get("parent_seq") != 1
                        ):
                            issues.append("원문 자료 연결 " + label)
                        if ref.get("original_path") and (
                            build not in PRODUCT_BUILDS
                            or not re.fullmatch(pattern, raw)
                            or ref["url"] != "https://cdn.komachine.com/media/" + raw
                            or ref.get("gallery_build" if field == "images" else "catalog_build")
                            != build
                        ):
                            issues.append("검증되지 않은 자료 주소 " + label)
                if raw and norm(raw) not in urls and norm("https:" + raw) not in urls:
                    miss.append((field, raw))
                if field == "files":
                    matches = [x for x in records if x["area"] == "files/" + str(position)]
                    if len(matches) != 1:
                        issues.append("상품 첨부 순번 " + str(position))
                        continue
                    rec = matches[0]
                    source = rec.get("original_path", rec.get("source_url", rec["url"]))
                    if (
                        source != raw
                        or rec.get("ref_id") != item.get("id")
                        or rec.get("languages") != item.get("languages")
                        or rec.get("title") != item.get("title")
                        or rec.get("parent_seq") != 1
                    ):
                        issues.append("첨부 언어·ID·경로 연결 #" + str(rec["seq"]))
                    if rec["status"] in ("확보", "중복 참조") and rec.get("sha256") in checked:
                        marks["상품 첨부 연결"] = marks.get("상품 첨부 연결", 0) + 1
                        for language in item.get("languages") or []:
                            tag = "첨부 언어 " + language
                            marks[tag] = marks.get(tag, 0) + 1
                        if rec.get("format") == "PDF":
                            marks["상품 PDF 쪽수"] = marks.get("상품 PDF 쪽수", 0) + rec["pages"]
                        if rec.get("members"):
                            marks["DWG 도면"] = marks.get("DWG 도면", 0) + len(rec["members"])
                            notes.append("ZIP CRC·DWG 헤더 확인, 도면 내용 별도 검수")
                        if rec.get("format") == "DWG":
                            marks["DWG 도면"] = marks.get("DWG 도면", 0) + 1
                            notes.append("개별 DWG 헤더·길이 확인, 도면 내용 별도 검수")
                if field == "images" and raw:
                    expected_size = [item.get("originalWidth"), item.get("originalHeight")]
                    for img in success("image"):
                        if raw != img.get("original_path", img["url"]):
                            continue
                        if all(expected_size):
                            if list(img.get("size", [])) != expected_size:
                                issues.append("갤러리 크기 #" + str(img["seq"]))
                            else:
                                marks["갤러리 크기 일치"] = marks.get("갤러리 크기 일치", 0) + 1
        notes.append(
            "상품 첨부 연결 "
            + str(marks.get("상품 첨부 연결", 0))
            + "/"
            + str(marks["files"])
            + "건 · 회사 자료 별도"
        )
    else:
        for name, css in fields[site].items():
            if (
                site == "daara"
                and name == "거래"
                and not d.select_one(".product-details__trade-info")
                and not d.select_one(".trade-info__item")
                and d.select_one(".product-details__price .price-info")
                and d.select_one("table.specs__table")
            ):
                marks["거래"] = 0
                notes.append(
                    "상위 HTML에 거래정보 영역 없음 · 재고, A/S, 할부 제공 여부 추정 안 함"
                )
            elif site == "DeviceMart" and name == "판매가" and not d.select_one(css):
                value = money(d.select_one(".price_wrap .consumer"))
                price = money(d.select_one(".optionPrice"))
                amounts = money(d.select_one("#total_goods_price"))
                tax = money(d.select_one("#tax_total_goods_price"))
                check(
                    "대체 가격 표시",
                    bool(price and amounts and tax and value.rstrip("원") == price == amounts),
                )
                notes.append("판매가 전용 태그 없음 · 소비자가·옵션가·합계 대조, 주석 제외")
            else:
                check(name, len(d.select(css)))
        for block in d.select(images[site]):
            scan(block, "상단")
        if site == "buyKOREA":
            check("PID", money(d.select_one(".code-PID dd")) == pid)
            check("분류 복원", len(r.get("category", {}).get("path", [])))
            check("회사 탭", len(success("company")))
            check("회사 데이터 3종", len(success("company_json")) == 3)
            check("판매자 식별자", bool(records[0].get("saleEntpId")))
            for result in success("company_json"):
                check("회사 요청 " + str(result["seq"]), result["body"] == "goodsSn=" + pid)
                if result["format"] == "XML" and "/company/info/data.do" in result["url"]:
                    seller = (
                        ET.fromstring(get(root, result["sha256"])).findtext("body/data/engEntpName")
                        or ""
                    )
                    check(
                        "회사명 대조",
                        bool(
                            seller
                            and re.sub(r"\s+", "", seller).casefold()
                            == money(d.select_one("#btn-dv-entpIdName > span.text")).casefold()
                        ),
                    )
            count = len(d.select(".dv-area-certification button[goodsinfocd]"))
            if count:
                check("인증 팝업", len(success("cert")) == count)
            if d.select_one("#dv-imgZoom-view-btn"):
                check("확대 응답", len(success("zoom")))
            buttons = d.select("#dv-product-data-area button[data-goodsinfocd][data-goodsinfosn]")
            marks["첨부 버튼"] = len(buttons)
            for btn in buttons:
                suffix = (
                    "goodsInfoCd="
                    + btn["data-goodsinfocd"]
                    + "&goodsInfoSn="
                    + btn["data-goodsinfosn"]
                )
                if not any(suffix in u for u in urls):
                    issues.append("첨부 연결")
            if r.get("category"):
                notes.append(" > ".join(r["category"]["path"]))
        if site == "tradeKorea":
            check(
                "숫자 상품번호",
                {v["value"] for v in d.select("input[id=productno][value]") if v["value"].isdigit()}
                == {pid},
            )
            firm = {
                v["value"] for v in d.select("input[id=businessno][value]") if v["value"].isdigit()
            }
            links = {
                num
                for v in d.select('a[href*="/companies/detail.do?"]')
                for num in parse_qs(urlsplit(v["href"]).query).get("businessno", [])
            }
            check("업체번호와 프로필 연결", len(firm) == 1 and firm.issubset(links))
            buttons = d.select(
                "#DESCRIPTION .file_area a,#DESCRIPTION .file_area button,"
                "#DESCRIPTION .fileLink,#DESCRIPTION [download]"
            )
            marks["첨부 버튼"] = len(buttons)
            for pos, button in enumerate(buttons, 1):
                target = (button.get("href") or "").strip()
                if (
                    button.name != "a"
                    or not target
                    or target.lower().startswith(("#", "javascript:", "data:", "blob:"))
                    or button.has_attr("onclick")
                ):
                    issues.append(f"첨부 버튼 {pos} 동작 확인")
                elif not any(
                    norm(x.get("original_path") or x["url"]) == norm(urljoin(r["root"], target))
                    for x in records
                    if x["kind"] in ("file", "image") or x.get("resource") in ("file", "image")
                ):
                    issues.append(f"첨부 버튼 {pos} 파일 연결")
            for t in d.select("#DESCRIPTION iframe[src]"):
                expected(t["src"], "영상")
        if site == "Daedanhae":
            marks["옵션 수"] = len(d.select("#frmView .item_add_option_box option"))
            marks["설명 이미지"] = len(d.select("#detail img"))
            check("설정 상품번호", records[0].get("setGoodsNo") == pid)
            if records[0].get("setOptionFl") == "n":
                check(
                    "기본 주문 행",
                    bool(
                        d.select_one('#frmView input[name="goodsNo[]"][value="' + pid + '"]')
                        and d.select_one('#frmView input[name="optionSno[]"][value]')
                    ),
                )
            else:
                check("옵션 선택지", marks["옵션 수"])
            for e in d.select('a[href*="gd_change_image"] img[src]'):
                expected(e["src"], "썸네일")
            for group in ("detailKeyID", "magnifyKeyID"):
                count = 0
                for m in re.finditer(group + r"\[\d+\]\s*=\s*(.+?);\s*$", str(d), re.M):
                    try:
                        scan(BeautifulSoup(json.loads(m[1]), "html.parser"), group)
                    except ValueError:
                        issues.append(group + " 배열 해석")
                    count += 1
                check(group, count)
        if site == "daara":
            check(
                "제품 번호 행",
                any(money(e) == "제품번호" + pid for e in d.select("table.specs__table tr")),
            )
            ld = []
            for s in d.select('script[type="application/ld+json"]'):
                try:
                    obj = json.loads(s.string or "")
                except ValueError:
                    if "구조화 원문 JSON 문법 오류" not in issues:
                        issues.append("구조화 원문 JSON 문법 오류")
                    continue
                ld.extend(obj if isinstance(obj, list) else [obj])
            products = [v for v in ld if isinstance(v, dict) and v.get("@type") == "Product"]
            check(
                "구조화 상품·판매 주소",
                any(
                    t.get("url") == r["root"] and (t.get("offers") or {}).get("url") == r["root"]
                    for t in products
                ),
            )
            check(
                "사진 순서 대조",
                [e["data-zoom"] for e in d.select("#mainSwiperEl img[data-zoom]")]
                == [e["data-src"] for e in d.select("a[data-fancybox=productGallery][data-src]")],
            )
            for t in products:
                refs = t.get("image") or []
                for u in refs if isinstance(refs, list) else [refs]:
                    if isinstance(u, str):
                        expected(u, "구조화 사진")
            for e in d.select("#mainSwiperEl [data-youtube-url]"):
                expected(e["data-youtube-url"], "영상")
            top_files = d.select(".product-gallery__actions a[href]")
            marks["상단 첨부 링크"] = len(top_files)
            for e in top_files:
                expected(e["href"], "상단 첨부")
            issues.extend(daara_model_warnings(d))
            if r["root"] == supplements.DAARA:
                photos = {v["sha256"] for v in success("image") if v["area"].startswith("frame/")}
                # Human review is tied to these exact source files, never inferred from the product ID.
                if {
                    "71037a3181b977843e24294d7e130cf1f7d82928b98d1fdd9671096f2861fdda",
                    "d6a4fb3f2add07acb6260029d7cc2e7bf390f1653ea84883dcf97e15565b674b",
                } <= photos:
                    notes.append(
                        "2026-12-20 사양표·제품 명판 육안 대조 8553A422 MO · 첨부의 모델별 사양은 별도 확인"
                    )
            check("상품별 하위 응답", len(success("frame")))
            marks["기술 제원 행"] = len(d.select(".product-details__specs--tech tr"))
            for t in d.select("a[data-fancybox=productGallery]"):
                expected(t.get("data-src"), "확대")
            for x in success("frame"):
                frame = bodies.get(x["seq"])
                if frame:
                    srcs = [e["src"] for e in frame.select("img[src]")]
                    invalid = [
                        u for u in srcs if urlsplit(u).path.endswith("/") and not urlsplit(u).query
                    ]
                    marks["프레임 사진 파일 주소"] = len(srcs) - len(invalid)
                    marks["프레임 파일명 없음"] = len(invalid)
                    compare = x.get("editor_compare")
                    if compare:
                        live = [i.get("src", "") for i in frame.select("#editor_memo img")]
                        check(
                            "편집기·표시 이미지 목록 일치",
                            compare["embedded"] == compare["visible"] == live,
                        )
                        if invalid and compare["embedded"] == live:
                            notes.append(
                                "편집기와 본문 모두 파일명 없는 이미지 주소 "
                                + str(len(invalid))
                                + "곳 · 디렉터리 요청 제외"
                            )
                if x.get("text_matches"):
                    notes.append("상위 설명과 프레임 일치")
                elif x.get("scheme_only_difference"):
                    notes.append("상위 설명과 프레임의 URL 스킴만 다름")
                elif x.get("contact_only_difference"):
                    notes.append("연락처만 다름 · 전화번호 외 본문 일치")
                else:
                    top = money(d.select_one(".seo-text-hidden"))
                    sub = money(bodies.get(x["seq"]))

                    def redact(s):
                        return re.sub(r"0\d{1,3}[-.]\d{3,4}[-.]\d{4}", "", s)

                    notes.append(
                        "연락처 표기 차이"
                        if top and redact(top) in redact(sub)
                        else "프레임 본문 별도 대조"
                    )
        if site == "SsangyongTMS":
            check(
                "상품 메타 번호",
                any(
                    t.get("content") == pid for t in d.select('meta[property="product:productId"]')
                ),
            )
            check("인라인 상품번호", bool(re.search(r"\biProductNo\s*=\s*" + pid + r"\b", str(d))))
            check(
                "내장 옵션·재고 판독",
                any(
                    k in records[0]
                    for k in ("single_option_stock_data", "option_stock_data", "option_data")
                ),
            )
            prices = {t["content"] for t in d.select('meta[property$="price:amount"][content]')}
            check(
                "메타와 표시 가격",
                prices == {re.sub(r"\D", "", money(d.select_one("#span_product_price_text")))},
            )
            check("확대 응답", len(success("zoom")))
            marks["옵션 수"] = len(d.select(".xans-product-option select option"))
            marks["안내 그림"] = len(d.select("#CommonEvent2 img"))
        if site == "DeviceMart":
            thumbs = [x for x in records if x.get("full_source")]
            if thumbs:
                available = {x["url"] for x in success("image")}
                check("축소본과 대표 원본 연결", all(x["full_source"] in available for x in thumbs))
                marks["연결된 축소본"] = len(thumbs)
            check(
                "번호와 옵션 연결",
                any(money(t) == "상품번호" + pid for t in d.select(".goods_spec_table dl"))
                and any(
                    t.get("value") == pid
                    for t in d.select("#select_option_lay input[name=option_select_goods_seq]")
                ),
            )
            check(
                "상세 응답",
                len(success("detail"))
                or bool(money(d.select_one("#goods_description .goods_description"))),
            )
            for e in d.select("#goods_wiki iframe[src]"):
                if parse_qs(urlsplit(e["src"]).query).get("url"):
                    check(
                        "WIKI 응답",
                        any(x["url"] == urljoin(r["root"], e["src"]) for x in success("frame")),
                    )
            check_diagrams(r, bodies, marks, notes, check)
            alts = [x for x in records if x["kind"] == "alternative" or x.get("alternate")]
            if alts:
                marks["수식 원문"] = sum(bool(x.get("formula")) for x in alts)
                marks["외부 고배율 참조"] = sum(bool(x.get("primary")) for x in alts)
                marks["외부 대체본 고유 주소"] = len({x["url"] for x in alts})
                marks["확보한 대체본 주소"] = len({x["url"] for x in alts if x["status"] == "확보"})
                marks["도면 SVG 원본"] = sum(bool(x.get("commons")) for x in success("image"))
                marks["수식 SVG 고유 주소"] = len(
                    {x["url"] for x in success("image") if x.get("formula")}
                )
                formulas = {
                    x["url"]: x.get("svg_title") for x in success("image") if x.get("formula")
                }
                if formulas:
                    check(
                        "MathML과 SVG 수식 일치",
                        all(
                            x["formula"] == formulas[x["url"]]
                            for x in alts
                            if x.get("formula") and x["url"] in formulas
                        ),
                    )
                ready = {x["url"] for x in success("image")}
                check(
                    "대체 이미지별 원문 근거",
                    all(
                        x.get("formula")
                        or x.get("primary")
                        and urljoin(r["root"], x["primary"]) in ready
                        for x in alts
                    ),
                )
                notes.append(
                    "외부 대체 파일 "
                    + str(marks["확보한 대체본 주소"])
                    + "/"
                    + str(marks["외부 대체본 고유 주소"])
                    + " · MathML과 기본 이미지 별도 검사"
                )
            marks["단가 구간"] = len(d.select("#select_option_lay .goods_option_table li"))
            if not marks["단가 구간"]:
                notes.append("수량별 추가 단가 목록 미노출")
            for x in success("detail"):
                body = bodies[x["seq"]]
                title = money(d.select_one(".goods_name h3"))
                mpns = [
                    tr.select("td")[-1].get_text(" ", strip=True)
                    for tr in body.select("tr")
                    if tr.select("td") and re.match("^MPN", money(tr), re.I)
                ]
                if mpns:
                    notes.append("본문 MPN " + ", ".join(mpns))
                    check(
                        "제목과 MPN",
                        any(
                            re.sub(r"\s+", "", m).casefold() in title.casefold() for m in mpns if m
                        ),
                    )
                check("상세 표 행", len(body.select("tr")))
                marks["기술자료 버튼"] = len(body.select("button,[onclick],a[href]"))
                for tr in body.select("tr"):
                    if "문서자료" in money(tr):
                        notes.append("문서 자료 · " + tr.get_text(" ", strip=True)[:75])
                        if tr.select("button,[onclick]") and not tr.select(
                            'a[href]:not([href^="javascript:"])'
                        ):
                            issues.append("기술자료 버튼 목적지")
                notes.append("상세 표 " + str(len(body.select("tr"))) + "행")
        for x in records:
            child = bodies.get(x["seq"])
            if child is None or x["seq"] == 1:
                continue
            if x["kind"] in ("detail", "frame", "cert"):
                scan(child, x["kind"], r["root"] if x["kind"] == "detail" else x["url"])
            elif x["kind"] == "zoom":
                for t in child.select("img.BigImage,#dv-img-list2 img"):
                    expected(t.get("src"), "확대", x["url"])
    no_detail = records[0].get("shell") and not success("gobiz_detail")
    bad = [
        x
        for x in records
        if x["status"] in ("오류", "보류", "주소 확인", "주소만 발견", "링크 검토", "대체본 미확보")
        or (x["status"] == "화면 틀" and no_detail)
    ]
    for x in bad:
        reason = x.get("reason") or (
            "빈 앱 화면 · 웹 상세 없음"
            if x.get("shell")
            else "실제 요청 주소 미확인"
            if x["kind"] == "relative"
            else "이동 링크 검토"
        )
        if x.get("robots_http") and not x.get("http"):
            reason += " · 자료 HTTP 응답 없음"
        evidence.append(
            [
                key,
                x["seq"],
                x.get("resource", x["kind"]),
                x["area"],
                x["status"],
                reason,
                x["url"],
                x.get("title", ""),
            ]
        )
    for area, u in sorted(set(miss)):
        evidence.append([key, "", "추가 확인", area, "대장에 없음", "별도 추출", u, ""])
    counts = Counter(x.get("resource", x["kind"]) for x in bad)
    verdict = (
        "웹 상세 없음"
        if no_detail
        else "대조 필요"
        if issues or miss
        else "외부 대체본만 미확보"
        if bad
        and all(x["kind"] == "alternative" or x.get("alternate") for x in bad)
        and not r["issues"]
        else "부분 확보"
        if bad or r["issues"] or r["status"] != "발견 자료 확보·대조 전"
        else "자동 검사 이상 없음"
    )
    return dict(
        key=key,
        owner=r["owner"],
        status=r["status"],
        verdict=verdict,
        marks=marks,
        issues=issues,
        notes=notes,
        raw=len(checked),
        bad=counts,
        extra=len(set(miss)),
        evidence=evidence,
        images=len(success("image")),
        files=len(success("file")),
        url=r["root"],
        original=r["records"][0].get("sha256", ""),
        errors=r["issues"],
    )


def audit(folder, keys=None):
    verified = set()
    allrows = []
    for f in sorted((folder / "reports").glob("*/*.json")):
        if keys is not None and f.parent.name + ":" + f.stem not in keys:
            continue
        r = load(f)
        try:
            allrows.append(assess(folder, r, verified))
        except (
            IndexError,
            ValueError,
            KeyError,
            AttributeError,
            TypeError,
            OSError,
            ET.ParseError,
        ) as exc:
            allrows.append(
                dict(
                    key=r["product"],
                    owner=r["owner"],
                    status=r["status"],
                    verdict="대조 필요",
                    marks={},
                    issues=["대조 처리 실패 " + type(exc).__name__],
                    notes=[],
                    raw=0,
                    bad={},
                    extra=0,
                    evidence=[],
                    images=0,
                    files=0,
                    url=r["root"],
                    original="",
                    errors=r.get("issues", []),
                )
            )
    return allrows


def write_check(folder, keys=None, output_dir=None):
    results = audit(folder, keys)
    if not results and keys is None:
        raise ValueError("reports 폴더에서 상품을 찾을 수 없습니다.")
    output_dir = output_dir or folder

    def output(name, headers, lines):
        stream = io.StringIO()
        table = csv.writer(stream)
        table.writerow(headers)
        for row in lines:
            table.writerow(
                [
                    "'" + x
                    if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@"))
                    else x
                    for x in row
                ]
            )
        write(output_dir / name, stream.getvalue().encode("utf-8-sig"))

    output(
        "scope.csv",
        [
            "상품",
            "수집기 판정",
            "검사한 고유 파일",
            "이미지",
            "첨부",
            "확인할 영역",
            "추가 발견",
            "관찰",
            "영역별 증거 수",
            "최초 원문 해시",
            "URL",
            "대조 판정",
            "수집기 문제",
        ],
        [
            [
                x["key"],
                x["status"],
                x["raw"],
                x["images"],
                x["files"],
                " | ".join(x["issues"]),
                x["extra"],
                " | ".join(x["notes"]),
                json.dumps(x["marks"], ensure_ascii=False),
                x["original"],
                x["url"],
                x["verdict"],
                " | ".join(x["errors"]),
            ]
            for x in results
        ],
    )
    output(
        "gaps.csv",
        ["상품", "순번", "유형", "영역", "상태", "사유", "주소", "자료명"],
        [v for x in results for v in x["evidence"]],
    )
    return results


if __name__ == "__main__":
    print("검사 상품", len(write_check(Path(sys.argv[1]))))
