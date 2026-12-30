"""The reviewed GETs for the eleven products, including their source references."""

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import gobiz
import supplements

DATA = json.loads(Path(__file__).with_name("public11.json").read_text(encoding="utf8"))
ALLOWED = DATA["verified"]
WIKI = json.loads(Path(__file__).with_name("wiki_png.json").read_text(encoding="utf8"))
STANDARD = WIKI["standard"]
EXTRA = set(STANDARD) - set(ALLOWED)
REJECTED = DATA["unavailable"]
ALIASES = {v["source"]: u for u, v in ALLOWED.items() if "source" in v}
ROBOTS = {"ai.esmplus.com": 404, "wikimedia.org": 302}
DAARA_PDF = "http://pimg2.daara.co.kr/mc2/mem_img/146/146143/20260316/1773638372_56.pdf"
DAARA_ROBOTS = "http://pimg2.daara.co.kr/robots.txt"
TRADE_PDF = "https://www.tradekorea.com/product/download.do?productfileno=118219"
COMMONS = "https://upload.wikimedia.org/wikipedia/commons/"


def matches(job):
    u = job["url"]
    if u in EXTRA:
        spec = STANDARD[u]
        return (
            job.get("root") in supplements.DEVICE
            and job.get("parent") == WIKI["frame"]
            and job.get("kind") == "image"
            and job.get("method") == "GET"
            and not job.get("body")
            and job.get("area") == spec["area"] + "/표준 폭"
            and job.get("derived_from") in spec["sources"]
            and job.get("standard_for") == spec["sources"]
        )
    spec = ALLOWED.get(u)
    if not spec or job["kind"] != spec["kind"] or job.get("method") != "GET" or job.get("body"):
        return False
    if not re.fullmatch("[0-9a-f]{64}", job.get("parent") or ""):
        return False
    root = job.get("root")
    if root not in spec["roots"]:
        return False
    area = job["area"]
    if "source" in spec:
        return job.get("original_path") == spec["source"] and area.endswith("/src")
    if u == TRADE_PDF:
        return (
            root == supplements.TRADE
            and "#DESCRIPTION" in area
            and job.get("title") == "ballvalve_en.pdf"
        )
    if u == DAARA_PDF:
        return root == supplements.DAARA and area.startswith("상단 첨부/")
    if root in supplements.DEVICE:
        if u.startswith(COMMONS) and spec.get("commons"):
            return area.startswith("WIKI/") and job.get("derived_from") in spec["thumbs"]
        return supplements.source(job) in ("wiki_thumb", "wiki_formula")
    if job.get("build") != gobiz.BUILD:
        return False
    pid = root.split("/GDS_")[-1]
    if pid not in gobiz.IDS or root != gobiz.HOST + "/products/GDS_" + pid:
        return False
    if job["kind"] in gobiz.KINDS:
        return (
            u
            == dict(
                zip(gobiz.KINDS, (gobiz.CONFIG, gobiz.PAYMENT, gobiz.PRODUCT + pid), strict=False)
            )[job["kind"]]
        )
    return (
        area.startswith(("갤러리/", "본문 사진/"))
        and gobiz.CONFIG in ALLOWED
        and job.get("config_sha256") == ALLOWED[gobiz.CONFIG]["sha256"]
        and job.get("original_path") == spec.get("path")
        and bool(spec.get("path"))
    )


def original_diagrams(refs):
    for url, spec in ALLOWED.items():
        if not spec.get("commons"):
            continue
        for item in refs:
            if (
                item["kind"] == "alternative"
                and item.get("primary")
                and item["url"] in spec["thumbs"]
            ):
                yield dict(
                    kind="image",
                    url=url,
                    area=item["area"] + "/도면 원본",
                    derived_from=item["url"],
                    commons=spec["commons"],
                    method="GET",
                    body="",
                )
                break


def standard_diagrams(refs, frame):
    """Only exact mappings seen on the reviewed public WIKI page. No arbitrary URL resizing."""
    if hashlib.sha256(frame).hexdigest() != WIKI["frame"]:
        return
    for url, spec in STANDARD.items():
        if url not in EXTRA:
            continue  # One 500px PNG is already a page reference.
        sources = [
            x["url"]
            for x in refs
            if x["kind"] == "alternative"
            and x["area"] == spec["area"]
            and x["url"] in spec["sources"]
            and x.get("primary") == spec["primary"]
        ]
        if sources == spec["sources"]:
            yield dict(
                kind="image",
                url=url,
                area=spec["area"] + "/표준 폭",
                method="GET",
                body="",
                derived_from=sources[0],
                standard_for=sources,
                standard_guide=WIKI["guidance"],
            )


def inspect_svg(b, url):
    # Only these exact bytes were decoded and checked in an offline browser.
    h = hashlib.sha256(b).hexdigest()
    if (
        ALLOWED.get(url, {}).get("svg_digest") != h
        or len(b) > 1024 * 1024
        or re.search(rb"<!ENTITY|<!DOCTYPE", b, re.I)
    ):
        raise ValueError("SVG 신규 판본 · 렌더링 대조 필요")
    root = ET.fromstring(b)
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        raise ValueError("SVG 루트 확인")
    for node in root.iter():
        if node.tag.split("}")[-1].lower() in ("script", "image", "foreignobject", "iframe"):
            raise ValueError("외부 SVG 요소")
        for k, v in node.attrib.items():
            key = k.split("}")[-1].lower()
            if key.startswith("on") or key == "href" and not v.startswith("#"):
                raise ValueError("외부 SVG 참조")
    return dict(
        format="SVG",
        svg_title=root.findtext("{http://www.w3.org/2000/svg}title") or "",
        decoded_size=ALLOWED[url]["decoded_size"],
    )
