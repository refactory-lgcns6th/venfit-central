"""Reviewed exceptions for robots.txt responses, never for asset responses."""

import re

from sites import CATALOG_KEY, GALLERY_KEY, PRODUCT_BUILDS, identity, safe
from sites import GALLERY_BUILD as GALLERY_BUILD

KOM = "cdn.komachine.com"
GODO = "godomall-storage.cdn-nhncommerce.com"
EDITOR = "cdn-saas-web-116-236.cdn-nhncommerce.com"
IMAGE_ROBOTS = {KOM: 403, GODO: 401, EDITOR: 302}
GODO_PREFIX = "/96fa7bd66c5549ed75c07b031964b927/goods/"
EDITOR_PREFIX = "/tanhaytr7677_godomall_com/data/editor/goods/"
GOODS_PREFIX = "/tanhaytr7677_godomall_com/data/goods/"


def reviewed_catalog(job):
    """Only product.files entries, never company files or arbitrary links."""
    key = job.get("original_path", "")
    return bool(
        job.get("kind") == "file"
        and job.get("method") == "GET"
        and not job.get("body")
        and job.get("parent_seq") == 1
        and re.fullmatch("[a-f0-9]{64}", job.get("parent", ""))
        and job.get("catalog_build") in PRODUCT_BUILDS
        and type(job.get("ref_id")) is int
        and job["ref_id"] > 0
        and re.fullmatch(r"files/\d+", job.get("area", ""))
        and re.fullmatch(CATALOG_KEY, key)
        and job.get("url") == "https://" + KOM + "/media/" + key
        and job.get("root")
        and identity(job["root"])[0] == "komachine"
    )


def reviewed_image(job):
    """Restrict a CDN request to an original image linked to its product."""
    if (
        job.get("kind") != "image"
        or job.get("method") != "GET"
        or job.get("body")
        or not job.get("root")
        or job.get("parent_seq") != 1
        or not re.fullmatch("[0-9a-f]{64}", job.get("parent", ""))
    ):
        return False
    a = safe(job["url"])
    if a.query or a.fragment or "%" in a.path.replace("%20", ""):
        return False
    site, pid, _, _ = identity(job["root"])
    if a.hostname == KOM and site == "komachine":
        if a.path.startswith("/media/product/"):
            key = job.get("original_path", "")
            return bool(
                job.get("gallery_build") in PRODUCT_BUILDS
                and re.fullmatch(GALLERY_KEY, key)
                and job["url"] == "https://" + KOM + "/media/" + key
            )
        if re.fullmatch(
            r"/media/product-desc-image/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}-[A-Za-z0-9]{7}\.gif",
            a.path,
        ):
            return bool(re.fullmatch(r"[\w-]+/\d+/(?:src|data-src)", job.get("area", "")))
        # Product description editors use both path conventions.
        if re.fullmatch(
            r"/media/(?:product-desc(?:-image)?/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}|product-desc-image/(?:(?:[\w-]{1,80}_)?[a-f0-9]{32}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})\.gif)",
            a.path,
        ):
            return bool(re.fullmatch(r"[\w-]+/\d+/(?:src|data-src)", job.get("area", "")))
        return bool(
            re.fullmatch(
                r"/media/product-desc-image/[^/]+\.(?i:jpg|png)|/media/product-desc/[^/]+\.bmp",
                a.path,
            )
        )
    if site != "Daedanhae" or safe(job["root"]).hostname != "www.bearingt.com":
        return False
    gallery = job.get("area", "").startswith(("#mainImage,", "detailKeyID[", "magnifyKeyID["))
    if a.hostname == GODO:
        if gallery and re.fullmatch(
            GODO_PREFIX
            + pid
            + r"/image/(detail|magnify)/(?:\d{10}_\1_\d+\.(?:jpg|png)|KBC_DD\.jpg)",
            a.path,
        ):
            return True
        return bool(
            re.fullmatch(
                GODO_PREFIX + pid + r"/image/(detail|magnify)/" + pid + r"_\1_\d+\.(?:jpg|png)",
                a.path,
            )
        )
    if a.hostname == EDITOR:
        if gallery and re.fullmatch(GOODS_PREFIX + r"\d{10}_(?:detail|magnify)_\d+\.jpg", a.path):
            return True
        if gallery and re.fullmatch(
            EDITOR_PREFIX + r"\d{6}/[a-zA-Z0-9_-]{1,64}_\d{6}\.(?:png|jpg|gif)", a.path
        ):
            return True
        return bool(
            re.fullmatch(
                EDITOR_PREFIX + r"\d{6}/(?:[a-f0-9]{32}|\d{1,6})_\d{6}\.(?:png|jpg)", a.path
            )
        )
    return False


def linked_image(job):
    """Asset URL printed in the product itself. No guessed SKU or alternative host."""
    if (
        job.get("kind") != "image"
        or job.get("method") != "GET"
        or job.get("body")
        or not job.get("parent_seq")
        or not re.fullmatch("[a-f0-9]{64}", job.get("parent", ""))
        or not job.get("root")
    ):
        return False
    a = safe(job["url"])
    if a.query or a.fragment:
        return False
    site = identity(job["root"])[0]
    if job["parent_seq"] != 1:
        return bool(
            site == "DeviceMart"
            and a.hostname == "www.devicemart.co.kr"
            and job["parent_seq"] > 1
            and re.fullmatch(r"detail/\d+/src", job["area"])
            and re.fullmatch(
                r"/data/editor/(?:goods/\d+/\d{4}/\d\d/\d+|temp)_\d+\.(?:jpe?g|png)", a.path, re.I
            )
        )
    if (
        a.hostname == "web.tradekorea.com"
        and site == "tradeKorea"
        and job["area"].startswith("#img_popup_contents_org,")
    ):
        return bool(
            re.fullmatch(
                r"/(?:tradekorea/editor/upload_image/\d{4}/\d\d|upload_file2/product/\d{3}/P\d+|upload_file2/sell/\d{2}/S\d+)/[a-z0-9_-]+\.(?:jpe?g|gif|png|webp)",
                a.path,
                re.I,
            )
        )
    if a.hostname == "www.devicemart.co.kr" and site == "DeviceMart":
        return bool(
            re.fullmatch(
                r"/data/goods/\d+/\d{4}/\d\d/[-a-z0-9_]+\.(?:jpe?g|gif|png|webp)", a.path, re.I
            )
        )
    if a.hostname == "pimg3.daara.co.kr" and site == "daara" and job["area"].startswith("확대/"):
        return bool(re.fullmatch(r"/exhi/cyber/\d+/\d{8}//?\d+_\d+\.(?:png|jpg)", a.path))
    if a.hostname == "pimg.daara.co.kr" and site == "daara" and job["area"].startswith("확대/"):
        if re.fullmatch(r"확대/(?:data-zoom|data-src)/\d+", job["area"]) and re.fullmatch(
            r"/exhi/cyber/\d+//\d+_\d+\.(?:png|jpg)", a.path
        ):
            return True
        return bool(re.fullmatch(r"/mall/photo/\d{6}//?\d+_\d+\.jpg", a.path))
    if (
        a.hostname == "www.fresnelfactory.com"
        and site == "buyKOREA"
        and job["area"].startswith("#dv-img-list,")
    ):
        return bool(re.fullmatch(r"/images/product/PIR/detail/[a-zA-Z0-9_-]+\.jpg", a.path))
    if a.hostname == "media.digikey.com" and site == "DeviceMart":
        return bool(
            re.fullmatch(r"/Renders/(?:[a-zA-Z0-9_;-]|%20)+/(?:[a-zA-Z0-9_;-]|%20)+\.jpg", a.path)
        )
    if site == "tradeKorea" and job["area"].startswith("#img_popup_contents_org,#DESCRIPTION["):
        if a.hostname == "hifluxshop.com":
            return bool(re.fullmatch(r"/_wg/img/[a-zA-Z0-9_-]+\.jpg", a.path))
        if a.hostname == "www.s-pack.kr":
            return bool(
                re.fullmatch(
                    r"/data/editor/\d{4}/[0-9a-f]{32}_\d+_\d+\.(?:png|jpe?g|gif)", a.path, re.I
                )
            )
        if a.hostname == "m.media-amazon.com":
            return bool(
                re.fullmatch(
                    r"/images/S/(?:aplus-media-library-service-media|aplus-media/vc)/[0-9a-f-]{36}\.[a-z0-9_,]+\.(?:png|jpe?g)",
                    a.path,
                    re.I,
                )
            )
        if a.hostname == "www.zedflo.com.au":
            return bool(re.fullmatch(r"/wp-content/uploads/\d{4}/\d\d/[a-zA-Z0-9_-]+\.jpg", a.path))
    return False


def linked_pdf(job):
    if (
        job.get("kind") != "file"
        or job.get("method") != "GET"
        or job.get("body")
        or not job.get("parent_seq")
        or job["parent_seq"] < 2
        or not job.get("area", "").startswith("detail/")
        or not re.fullmatch("[a-f0-9]{64}", job.get("parent", ""))
        or not job.get("root")
        or identity(job["root"])[0] != "DeviceMart"
    ):
        return False
    return bool(
        re.fullmatch(
            r"https://(?:www\.ti\.com/lit/ds/symlink/[a-z0-9_-]+|www\.skyworksinc\.com/-/media/[A-F0-9]{32})\.pdf",
            job["url"],
        )
    )
