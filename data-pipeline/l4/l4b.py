"""Additional evidence for the approved L4-B sample, without mutating Phase 2/4 decisions."""

import re
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

from l2.engine import identity, pack
from l2.records import require

from .context import review_context
from .llm import L4B_LISTINGS
from .pipeline import verify

FROZEN = {"SsangyongTMS:5919", "SsangyongTMS:5882", "SsangyongTMS:5895", "DeviceMart:1058421"}


def prepare_review(c):
    s = c.packet["source"]
    require(
        s["listing"] in L4B_LISTINGS
        and c.engine.scope.listing_id == s["listing"]
        and all(c.prompt["source"][k] == s[k] for k in ("listing", "revision", "sha256"))
        and c.binding
        == sha256(pack([c.packet, c.prompt, c.engine.scope.revision]).encode()).hexdigest()
        and s["listing"] == s["mall"] + ":" + s["listing_id"],
        "foreign input",
    )
    scoped = replace(c, prompt=deepcopy(c.prompt))
    review_context(scoped)
    return scoped


def product_matches(p, cid, title):
    # The spelling difference alone proves nothing. Require the original object's
    # exact title, model, offer URL and an independent labelled manufacturer row.
    ev = p["evidence"]
    obj = ev.get("product", {}).get("raw", {})
    code = ev[cid]["raw"]
    names = [
        v["raw"]["raw_value"]
        for v in p["observations"].values()
        if v["kind"] == "party" and v["normalized"].get("role") == "manufacturer"
    ]
    tokens = re.findall(r"\b[A-Za-z]+-?\d+[A-Za-z0-9]*\b", title)
    return (
        ev[cid]["role"] == "model_row"
        and obj.get("@type") == "Product"
        and obj["name"] == title
        and obj["model"] == code
        and obj["url"] == p["listing_url"]
        and obj["offers"] == {"@type": "Offer", "url": p["listing_url"]}
        and len(names) == 1
        and obj["manufacturer"] == {"@type": "Organization", "name": names[0]}
        and names[0] in title
        and len(tokens) == 1
        and tokens[0].replace("-", "") == code
        and not re.search(
            r"호환|구성품|부품|옵션|비교|참고|전용|판매중단|compatible|component|reference",
            title,
            re.I,
        )
    )


def assess(c, prompt, response):
    # Rebuild from local evidence, never accept a caller's amended quote or task.
    scoped = prepare_review(c)
    p = scoped.prompt
    require(pack(prompt) == pack(p), "changed citation or scope")
    result = verify(scoped, lambda _: response)
    if "error" in result:
        return result
    source = c.packet["source"]
    listing = source["listing"]
    ev = p["evidence"]
    parents = {}
    for r in result["decisions"]:
        cid, oid, g, d = (r[k] for k in ("candidate_id", "observation_id", "guard", "proposal"))
        old = dict(status=r["status"], reasons=r["reasons"])
        reasons = list(old["reasons"])
        r["original"] = old
        r["decision_id"] = "l4b:" + identity(
            listing, source["sha256"], result["input_revision"], cid, oid, d
        )
        protected = []
        if listing in FROZEN or not cid:
            protected.append("frozen_or_unsupported")
        if p["holds"] or (g and (g["holds"] or g["conflicts"])):
            protected.append("protected_evidence")
        if (
            d["counter_evidence_ids"]
            or d["conflict_ids"]
            or {
                "foreign_evidence",
                "conflicting_evidence",
                "protected_hold",
                "inherited_hold",
                "listing_mismatch",
                "duplicate_or_conflicting_spec",
            }
            & set(reasons)
        ):
            protected.append("unresolved_evidence")
        if oid and (cid not in parents or parents[cid]["type"] == "A"):
            protected.append("protected_parent")
        if oid and cid in parents:
            r["parent_id"] = parents[cid]["decision_id"]
        refs = r.get("cite_if_supported", [])
        if d["status"] == "propose":
            if not refs or Counter(d["evidence_ids"]) != Counter(refs) or d["qualifier_refs"]:
                protected.append("unverified_citation")
            if d["suggested_spec_name"] is not None and (
                r["target_type"] != "spec_assignment"
                or d["suggested_spec_name"] != p["observations"][oid]["normalized"]["name"]
            ):
                reasons.append("unverified_label")
        route = "B"
        resolved = []
        if not oid and cid:
            titles = [
                v["raw"]
                for v in ev.values()
                if v["role"] in ("title_raw", "localized_name", "goods_name") and v["raw"]
            ]
            title = titles[0] if len(titles) == 1 else None
            if g and g["status"] == "confirmed":
                route = "baseline"
                if (
                    not title
                    or "description" not in refs
                    or ev[cid]["role"] not in ("stock_entry", "model_name")
                ):
                    reasons.append("missing_sale_support")
            elif (
                not protected
                and title
                and source["mall"] == "daara"
                and g
                and list(g["reasons"]) == ["item_identity_uncertain"]
                and reasons == ["item_identity_uncertain"]
                and product_matches(dict(p, listing_url=source["url"]), cid, title)
            ):
                resolved = ["same_product_name_model_offer"]
                reasons = []
            if title:
                r["raw_item_name"] = title
        elif oid:
            ob = p["observations"][oid]
            if ob["normalized"]["status"] in ("missing", "invalid", "unreadable"):
                route = "insufficient"
            parent = parents.get(cid)
            if not parent or parent["status"] != "confirmed":
                if "dependency_unconfirmed" not in reasons:
                    reasons.append("dependency_unconfirmed")
            elif r["target_type"] == "supplier" and d["status"] == "hold" and parent["resolved"]:
                # Preserve the old guard's parent failure only in original.reasons.
                reasons = [x for x in reasons if x != "dependency_unconfirmed"]
            elif (
                r["target_type"] == "supplier"
                and not protected
                and reasons == ["dependency_unconfirmed"]
                and parent["resolved"]
                and d["role"] == "manufacturer"
                and ob["raw"]["raw_name"] == "제조사"
                and ev["product"]["raw"]["manufacturer"]["name"] == ob["raw"]["raw_value"]
            ):
                resolved = ["verified_l4b_parent_and_explicit_manufacturer"]
                reasons = []
            elif old["status"] == "confirmed":
                route = "baseline"
        if protected:
            route = "A"
            reasons.extend(protected)
        status = "held"
        if not reasons and d["status"] == "propose" and (old["status"] == "confirmed" or resolved):
            status = "confirmed"
            r["support"] = {k: ev[k] if k in ev else p["observations"][k] for k in refs}
        elif (
            not protected
            and old["status"] == "excluded"
            and (not oid or parents[cid]["status"] == "confirmed")
        ):
            status = "excluded"
        r.update(type=route, status=status, reasons=list(dict.fromkeys(reasons)), resolved=resolved)
        if not oid:
            parents[cid] = r
    result["counts"] = dict(Counter(r["status"] for r in result["decisions"]))
    return result
