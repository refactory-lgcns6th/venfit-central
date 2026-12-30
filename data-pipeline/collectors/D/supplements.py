"""Exact product references for reviewed public resources. No URL rewriting."""

import re

BUY = "https://buykorea.org/ec/prd/selectGoodsDetail.do?goodsSn="
TRADE = "https://www.tradekorea.com/product/detail/P345631/HIFLUX---High-Pressure-3-Way-Trunnion-Ball-Valve.html"
DAARA = "https://www.daara.co.kr/sell/s_view.php?no=1642899"
ALI = {
    "http://i01.i.aliimg.com/img/pb/" + n + ".jpg"
    for n in ("423/810/111/111810423_123", "144/884/111/111884144_681", "147/884/111/111884147_208")
} | {
    "http://i00.i.aliimg.com/img/pb/" + n + ".jpg"
    for n in (
        "145/884/111/111884145_191",
        "146/884/111/111884146_945",
        "172/884/111/111884172_436",
        "148/884/111/111884148_341",
    )
}
VALVES = {"ball_in_3way", "ball_out_3way", "flow_guide_3way"}
ESM = {"http://ai.esmplus.com/hiflux1/ENG/BV/" + n + "-tb.jpg" for n in ("BV11S", "BV20S")}


# Each pair was observed in the 2026-12-19 offline Chrome request log and
# currentSrc for the original tag. It is not a general HTTP upgrade rule.
def browser_image(job):
    if job.get("resource") != "image" or not job.get("area", "").endswith("/src"):
        return None
    url = job["url"]
    if (job["root"] == BUY + "3009640" and url in ALI) or (job["root"] == TRADE and url in ESM):
        return "https://" + url.split("://", 1)[1]


HIFLUX = {
    BUY + "3048437": {"https://hiflux.com/product-ko/images/bv/" + n + ".jpg" for n in VALVES},
    TRADE: {
        "https://hiflux.net/product-ko/images/bv/" + n + ".jpg"
        for n in VALVES | {"pro_bv15_2way_img"}
    },
}
DEVICE = {
    "https://www.devicemart.co.kr/goods/view?no=" + n
    for n in ("1056784", "1056895", "1056911", "1056921", "1057046", "1057061")
}
THUMBS = {
    "https://upload.wikimedia.org/wikipedia/commons/thumb/"
    + folder
    + "/"
    + name
    + ".svg/"
    + str(w)
    + "px-"
    + name
    + ".svg.png"
    for folder, name, pair in [
        ("9/97", "Op-amp_symbol", (270, 360)),
        ("0/0d", "Op-Amp_Internal", (375, 500)),
        ("5/55", "Op-Amp_Inverting_Amplifier_KCL", (525, 700)),
    ]
    for w in pair
}


def source(job):
    if job.get("method") != "GET" or job.get("body") or not job.get("parent"):
        return None
    root = job.get("root")
    url = job["url"]
    kind = job["kind"]
    area = job["area"]
    if kind == "image" and area.endswith("/src") and url in HIFLUX.get(root, ()):
        return "hiflux"
    if (
        kind == "image"
        and job.get("parent_seq") == 1
        and area.endswith("/src")
        and (root.startswith(BUY) or root.startswith("https://www.tradekorea.com/product/detail/"))
        and re.fullmatch(
            r"https://hiflux\.net/product-ko/images/(?:rv|cv|conv)/[a-zA-Z0-9_-]+\.(?:jpg|gif)", url
        )
    ):
        return "hiflux"
    if root in DEVICE and kind == "image" and area.startswith("WIKI/"):
        if job.get("primary") and area.endswith("/srcset") and url in THUMBS:
            return "wiki_thumb"
        if (
            job.get("formula")
            and area.endswith("/src")
            and re.fullmatch(
                r"https://wikimedia\.org/api/rest_v1/media/math/render/svg/[a-f0-9]{40}", url
            )
        ):
            return "wiki_formula"


def candidate(job):
    """Test an alternative/HTTP URL in its intended role before changing the queue."""
    if job.get("kind") not in ("alternative", "http_only"):
        return None
    if job.get("resource") not in ("image", "file"):
        return None
    return source(dict(job, kind=job["resource"]))
