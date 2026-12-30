"""Public page sources as emitted by the reviewed product screen. No JS execution."""

import json
import re
from html import unescape
from urllib.parse import quote

from bs4 import BeautifulSoup


def description(raw):
    if re.search(r"&lt;(?:div|p|span|br|img|table)\b", raw, re.I) and not re.search(
        r"<[a-z]", raw, re.I
    ):
        raw = unescape(raw)
    return BeautifulSoup(raw, "html.parser")


HOST = "https://www.gobizkorea.com"
BUILD = "/assets/index-CtPHb1Ta.js"
IDS = ("GS2025010245548", "GS2025050746525")
CONFIG = HOST + "/api/site/common/images/config"
PAYMENT = HOST + "/api/site/en/codes/DFRY_CND"
PRODUCT = HOST + "/api/site/en/products/GDS_"
KINDS = ("gobiz_config", "gobiz_payment", "gobiz_detail")


def page_jobs(doc, pid, root, task):
    if pid not in IDS or root != HOST + "/products/GDS_" + pid:
        return []
    if not doc.select_one('script[type=module][src="' + BUILD + '"]'):
        return []
    return [
        task(k, u, a, build=BUILD)
        for k, u, a in (
            ("gobiz_config", CONFIG, "상품 이미지 표시 설정"),
            ("gobiz_payment", PAYMENT, "거래 조건 결제 코드"),
            ("gobiz_detail", PRODUCT + pid, "웹 상세·규격·거래·공급사·인증"),
        )
    ]


def payload(kind, b, url):
    obj = json.loads(b)
    if not isinstance(obj, dict) or obj.get("rsltCd") != "00":
        raise ValueError("Gobiz 정상 응답 코드 확인 필요")
    data = obj.get("data")
    if kind == "gobiz_config":
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("cdnEnabled"), bool)
            or "{path}" not in str(data.get("originalUrl"))
            or "{path}" not in str(data.get("thumbnailUrl"))
            or "{width}" not in str(data.get("thumbnailUrl"))
        ):
            raise ValueError("이미지 설정 형식 불일치")
    elif kind == "gobiz_payment":
        if (
            not isinstance(data, list)
            or not data
            or not all(isinstance(x, dict) and x.get("cdVl") for x in data)
        ):
            raise ValueError("결제 코드 응답 확인 필요")
    elif kind == "gobiz_detail":
        pid = url.removeprefix(PRODUCT)
        # Offline handoff archives include a separate 100-product sample. Verify
        # the response against its URL here. The GET gates remain in page_jobs
        # and public11.matches, and do not derive authority from a saved body.
        if (
            not url.startswith(PRODUCT)
            or not re.fullmatch(r"GS\d{13}", pid)
            or not isinstance(data, dict)
            or data.get("gdsCd") != pid
            or data.get("gdsId") != "GDS_" + pid
            or not (data.get("engGdsNm") or data.get("gdsNm"))
        ):
            raise ValueError("Gobiz 상세 상품번호·상품명 불일치")
        if not str(data.get("dtlExpln") or "").strip():
            raise ValueError("Gobiz 상세 설명 없음")
    return data


def original(path, template):
    if not isinstance(path, str) or not path or any(p in (".", "..") for p in path.split("/")):
        raise ValueError("상품 사진 경로 확인")
    value = template.replace("{path}", quote(path, safe="/-_.!~*'()")).replace("{width}", "")
    if value.startswith("//"):
        value = "https:" + value
    if value.startswith("/"):
        value = HOST + "/api" + value
    if not value.startswith("https://") or "{" in value or "}" in value:
        raise ValueError("이미지 표시 설정 미검토")
    return value


def references(data, config, job, add, media, check):
    # Upper and lower slots share the same ordered array, including duplicates.
    photos = [(i, x["imgPath"]) for i, x in enumerate(data.get("images") or []) if x.get("imgPath")]
    check(photos, "갤러리 이미지 배열 확인")
    if not config:
        check(False, "사진 원본 주소 설정 미확보")
    else:
        job["config_sha256"] = config["sha256"]
        for pos, (i, src) in enumerate(photos):
            u = original(src, config["originalUrl"])
            meta = dict(
                original_path=src,
                json_path=f"data.images[{i}].imgPath",
                build=BUILD,
                config_sha256=config["sha256"],
            )
            add("image", u, "갤러리/" + str(pos + 1), **meta)
            if pos < 3:
                add("image", u, "본문 사진/" + str(pos + 1), **meta)
    if data.get("vdoUrl"):
        add("video", data["vdoUrl"], "상품 영상")
    fragment = description(data["dtlExpln"])
    if fragment.find():
        media(fragment, "data.dtlExpln")
    job["spec_paths"] = ["data.adis[" + str(i) + "]" for i, _ in enumerate(data.get("adis") or [])]
    job["certificate_rows"] = [
        i for i, v in enumerate(data.get("certs") or []) if v.get("fileSeCd") == "CERT"
    ]
    job["display_fields"] = {
        "설명": "data.dtlExpln",
        "결제": "data.dfryCnd",
        "가격": "data.prcCnds",
        "규격": "data.adis",
        "인증": "data.certs",
        "거래 키워드": "data.kywd",
    }
