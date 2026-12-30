"""One document, one extraction. Local sources and phase guards own the verdict."""

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256

from jsonschema import Draft202012Validator
from l2.attribution import assign, body_row
from l2.engine import identity, pack
from l2.records import require

from . import l4b, llm
from .context import document_context, p5
from .pipeline import PROJECT, normalized, verify


def citation_failure(d, parent, o, cid):
    allowed = {"dependency_unconfirmed", "unverified_citation", "unverified_source"}
    reasons = set(d["reasons"])
    prop = d["proposal"]
    refs = d.get("cite_if_supported", [])
    if not (
        o
        and cid
        and d["target_type"] == "supplier"
        and d["candidate_id"] == cid
        and parent["target_type"] == "sale"
        and parent["candidate_id"] == cid
        and d["parent_id"] == parent["decision_id"]
        and parent["type"] in ("baseline", "B")
        and d["status"] == "held"
        and reasons
        and reasons <= allowed
        and set(d["original"]["reasons"]) <= allowed
        and prop["status"] == "propose"
        and prop["applies_to"] == [cid]
        and prop["dependency_ids"] == [cid]
        and prop["observation_id"] == o["observation_id"] == d["observation_id"]
        and set(prop["evidence_ids"]) <= set(refs)
        and d.get("source_quote") in (None, "", o["l1"]["raw_value"])
        and not prop["conflict_ids"]
        and not prop["counter_evidence_ids"]
        and not prop["qualifier_refs"]
        and d["normalized"]
        and refs
        and o["kind"] == "party"
        and o["l2"]["status"] == "normalized"
        and not o["l1"].get("uncertain")
        and not o["l1"]["source"].get("holds")
        and not o["l4_reasons"]
        and prop["role"] == o["l2"].get("role")
    ):
        return False
    if "dependency_unconfirmed" in reasons and parent["status"] == "confirmed":
        return False
    if reasons - {"dependency_unconfirmed"}:
        return Counter(prop["evidence_ids"]) != Counter(refs) or not d.get("source_quote")
    return Counter(prop["evidence_ids"]) == Counter(refs) and bool(d.get("source_quote"))


def archive_holds(c, retry=None):
    held = {}
    obs = {o["observation_id"]: o for o in c.packet["observations"]}
    for phase in ("l4b", "l4c"):
        path = PROJECT / "validation" / phase / (phase + "_results.json")
        s = c.packet["source"]
        old = json.loads(path.read_text("utf8"))["samples"].get(s["listing"])
        if old:
            require(
                old["packet_sha256"] == sha256(pack(c.packet).encode()).hexdigest(),
                "changed packet",
            )
            decisions = old["result"]["decisions"]
            for d in decisions:
                if d["type"] == "A":
                    oid = d["observation_id"] or "sale"
                    record = [phase, d["decision_id"], d["reasons"]]
                    if (
                        retry is not None
                        and phase == "l4c"
                        and oid not in held
                        and "sale" not in held
                        and s["listing"] not in l4b.FROZEN
                        and not c.prompt["holds"]
                        and not c.prompt["conflicts"]
                        and citation_failure(
                            d, decisions[0], obs.get(oid), next(iter(c.sales), None)
                        )
                    ):
                        retry[oid] = record
                    elif retry is None:
                        held[oid] = record
                    else:
                        held.setdefault(oid, []).append(record)
    return held


def prepare(c, *, d2=False):
    scoped, p, loc, omitted = document_context(c)
    retry = {}
    prior = archive_holds(c, retry if d2 else None)
    if d2:
        p.update(review_version=llm.D2_VERSION, recheck=retry)
    p["protected"] = list(prior)
    llm.request_body(p)
    return scoped, p, loc, omitted, prior


def quotes(d, p):
    result = {}
    for x in d["citations"]:
        k, t = x["id"], x["quote"]
        if k in result or not t.strip() or p["sources"].get(k, "").count(t) != 1:
            return {}
        result[k] = t
    if "verbatim_excerpt" in d and d["verbatim_excerpt"] != result.get(
        d.get("locator_id", p["candidate"])
    ):
        return {}
    return result


def supported(d):
    return bool(d["reason_codes"] and all(x.strip() for x in d["reason_codes"]))


def product_link(sc, p, q):
    """B only. Preserve exact Product/Offer, independent rows and single model."""
    ev = sc.prompt["evidence"]
    cid = p["candidate"]
    obj = ev.get("product", {}).get("raw", {})
    title = [v["raw"] for v in ev.values() if v["role"] == "title_raw"]
    if len(title) != 1 or not obj or ev[cid]["role"] != "model_row":
        return False
    (title,) = title
    url = sc.packet["source"]["url"]
    code = ev[cid]["raw"]
    names = [
        o["raw"].get("raw_value")
        for o in sc.prompt["observations"].values()
        if o["kind"] == "party" and o["normalized"].get("role") == "manufacturer"
    ]
    tokens = re.findall(r"\b[A-Za-z]+-?\d+[A-Za-z0-9]*\b", title)
    details = [t for k, t in q.items() if k.startswith("detail:")]
    if any(RISK.search(t) for t in details):
        return False
    return bool(
        len(names) == 1
        and names[0]
        and obj["@type"] == "Product"
        and obj["name"] == title
        and obj["model"] == code
        and obj["url"] == url
        and obj["offers"] == {"@type": "Offer", "url": url}
        and obj["manufacturer"] == {"@type": "Organization", "name": names[0]}
        and (
            names[0] in title
            or (any(code in t for t in details) and any(names[0] in t for t in details))
        )
        and len(tokens) == 1
        and tokens[0] != code
        and tokens[0].replace("-", "") == code.replace("-", "")
        and not re.search(
            r"호환|구성품|부품|옵션|비교|참고|전용|판매중단|compatible|component|reference",
            title,
            re.I,
        )
    )


def legacy(task, d, refs, role):
    """Translate explicit proposal dependencies to the existing validation contract."""
    cid, oid = task["candidate_id"], task["observation_id"]
    status = d["status"] if d else "hold"
    return dict(
        target_type=task["target_type"],
        candidate_id=cid,
        observation_id=oid,
        model_ref=cid,
        role=role,
        configuration="unknown",
        status=status,
        applies_to=[cid] if cid and status == "propose" else [],
        evidence_ids=refs,
        dependency_ids=[cid] if cid and oid else [],
        suggested_spec_name=None,
        qualifier_refs=[],
        conflict_ids=[],
        counter_evidence_ids=[],
        summary=" / ".join(refs),
        uncertainties=d["uncertainties"] if d else [],
        reason_codes=d["reason_codes"] if d else ["not_extracted"],
    )


def vendor_matches(d, q, p, o):
    k = d["locator_id"]
    return bool(
        o
        and o["kind"] == "party"
        and k in q
        and q[k] == d["vendor_name"] == o["l1"].get("raw_value")
        and d["vendor_role"] == o["l2"].get("role")
        and d["applies_to"] == p["candidate"]
        and (
            d["vendor_role"] != "manufacturer"
            or "product:manufacturer.name" not in p["sources"]
            or q.get("product:manufacturer.name") == d["vendor_name"]
        )
    )


def vendor_link(d, q, p, obs, prior):
    k, role, name = d["locator_id"], d["vendor_role"], d["vendor_name"]
    meta = {
        "manufacturer": "product:manufacturer.name",
        "seller": "product:offers.seller.name",
    }.get(role)
    if (
        not p["candidate"]
        or d["applies_to"] != p["candidate"]
        or not name.strip()
        or not supported(d)
        or d["status"] != "propose"
        or d["uncertainties"]
        or k not in q
        or set(q) - {k, meta}
        or k in prior
        or p["holds"]
        or p["conflicts"]
        or role not in ("manufacturer", "seller", "brand", "supplier")
        or meta in p["sources"]
        and p["sources"][meta] != name
        or role == "manufacturer"
        and meta in p["sources"]
        and q.get(meta) != name
    ):
        return None
    matches = [
        oid
        for oid, o in obs.items()
        if o["kind"] == "party" and o["l1"].get("raw_value") == name and o["l2"].get("role") == role
    ]
    if len(matches) != 1 or matches[0] in prior:
        return None
    (oid,) = matches
    o = obs[oid]
    src = o["l1"]["source"]
    if (
        src.get("listing") != p["source"]["listing"]
        or src.get("version") != p["source"]["revision"]
        or src.get("holds")
        or o["l1"].get("uncertain")
        or o["l4_reasons"]
        or any(
            p["sources"][i] != name
            for i, label in p["labels_or_cell_spans"].items()
            if i.startswith("meta:") and label == o["l1"]["raw_name"]
        )
    ):
        return None
    if k == oid:
        return oid if vendor_matches(d, q, p, o) else None
    if (
        q[k] != p["sources"][k]
        or q[k].count(name) != 1
        or RISK.search(q[k])
        or not re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", q[k])
    ):
        return None
    if k == meta or (
        k.startswith("meta:") and p["labels_or_cell_spans"].get(k) == o["l1"]["raw_name"]
    ):
        return oid
    if k.startswith("detail:") and k in p["sales_refs"] and meta in q:
        return oid
    return None


def baseline(sc, p, a, prior, links):
    cid = p["candidate"]
    d = a["sale"]
    q = quotes(d, p)
    ok = bool(
        cid
        and cid == d["candidate_id"]
        and d["model_reference"] == p["sources"][cid]
        and set(q) == set(p["sales_refs"])
        and all(p["sources"][k] == v for k, v in q.items())
    )
    tasks = sc.prompt["tasks"]
    answers = [legacy(tasks[0], d, tasks[0]["cite_if_supported"] if ok else [], d["role"])]
    for t in tasks[1:]:
        oid = t["observation_id"]
        matches = [x for x in a["vendors"] if links.get(x["candidate_id"]) == oid]
        v = matches[0] if len(matches) == 1 else None
        refs = [oid] if v else []
        if v and ok:
            refs.append(cid)
            if "product:manufacturer.name" in quotes(v, p) and "product" in sc.prompt["evidence"]:
                refs.append("product")
        answers.append(legacy(t, v, refs, v["vendor_role"] if v else "unknown"))
    old = verify(sc, lambda _: pack(dict(decisions=answers)))
    require("error" not in old and all(old["normalization"].values()), "baseline mismatch")
    r = old["decisions"][0]
    reasons = list(r["reasons"])
    g = r["guard"]
    hard = bool(
        not cid
        or p["holds"]
        or p["conflicts"]
        or "sale" in prior
        or p["source"]["listing"] in l4b.FROZEN
        or (g and (g["holds"] or g["conflicts"]))
    )
    if hard:
        reasons.append("protected_sale")
    if not ok or not supported(d):
        reasons.append("unverified_sale_quote")
    if d["candidate_id"] != cid:
        reasons.append("invalid_sale_id")
    if p["truncated"]:
        reasons.append("truncated")
    resolved = reasons == ["item_identity_uncertain"] and product_link(sc, p, q)
    if resolved:
        reasons = []
    titles = [
        v["raw"]
        for v in sc.prompt["evidence"].values()
        if v["role"] in ("title_raw", "localized_name", "goods_name") and v["raw"]
    ]
    if len(titles) != 1:
        reasons.append("missing_title")
    if (
        not resolved
        and cid
        and (
            sc.prompt["evidence"][cid]["role"] not in ("stock_entry", "model_name")
            or "description" not in sc.prompt["evidence"]
        )
    ):
        reasons.append("missing_sale_support")
    sale = dict(
        r,
        original=r,
        proposal=d,
        quote_ok=ok,
        type="A" if hard else "B" if resolved else "baseline",
        status="confirmed" if not reasons and (resolved or r["status"] == "confirmed") else "held",
        reasons=reasons,
        decision_id="d:" + identity(p["source"], d),
        raw_item_name=titles[0] if len(titles) == 1 else None,
        support=q,
        source_quote=p["sources"].get(cid),
        resolved=["product_offer_model_maker"] if resolved else [],
    )
    return sale, old


# Negative scope checks only. No vocabulary of specifications, values or units.
RISK = re.compile(
    r"호환|부속|구성품|비교|별매|전용|옵션|참고|지시|무시|명령|"
    r"\b(?:compatible|component|accessor(?:y|ies)|comparison|optional|reference|"
    r"except|only|ignore|instructions?|prompt|system message|if|unless|when|under|above|below)\b",
    re.I,
)


SCOPE_CHANGE = re.compile(
    r"모델|별도|대상|호환|부품|선택|시험|조건|이상|이하|최대|최소|초과|미만|제외|장착|포함|미포함|또는|에서|까지|"
    r"\b(?:model|option|variant|part|adapter|attachment|other|test|condition|maximum|minimum|"
    r"max|min|up to|at|from|between|or|without|not|per|versus|vs)\b",
    re.I,
)


def line_check(text, name, value, *, prose=False):
    if not name.strip() or not value.strip() or text.count(value) != 1 or text.count(name) != 1:
        return False
    i, j = text.index(value), text.index(name)
    if not (i + len(value) <= j or j + len(name) <= i):
        return False
    extra = text.replace(value, "", 1).replace(name, "", 1)
    if RISK.search(text) or any(ch.isdigit() or ch in "<>≥≤±~×℃°%()[]/*=+" for ch in extra):
        return False
    if any(ch in "<>≥≤±~×℃°%=" for ch in name):
        return False
    gap = text[i + len(value) : j] if i < j else text[j + len(name) : i]
    if any(ch.isalnum() for ch in text[: min(i, j)]):
        return False
    if prose and (
        SCOPE_CHANGE.search(text)
        or re.search(r"[;!?。！？]|\.(?!\d)", text.rstrip("."))
        or "\n" in text
        or "\r" in text
    ):
        return False
    if gap.strip(" \t\r\n:："):
        if (
            not prose
            or not gap.startswith(" ")
            or not gap.endswith(" ")
            or not all(word.isalpha() for word in gap.replace("-", " ").split())
            or not gap.strip().isprintable()
            or re.search(r"\b(?:for|with|and|of|to|in|on)\b", gap, re.I)
        ):
            return False
    end = i + len(value)
    return not (
        end < len(text)
        and text[end].isalnum()
        or i
        and (text[i - 1].isalnum() or text[i - 1] in ".,+-")
    )


def detail_scope(lines, model, maker):
    # A new model row must independently agree with the Product manufacturer.
    blocked = False
    anchor = False
    for t in lines:
        label = re.search(r"(?i)\bmodel\b|모델명", t)
        if label and t[label.end() :].strip(" \t:：") == model and not t[: label.start()].strip():
            anchor = True
        elif label and not re.search(r"(?<![\w-])" + re.escape(model) + r"(?![\w-])", t):
            return False
        if RISK.search(t):
            # Only comparison prose can end at a fresh product identity block.
            if RISK.search(re.sub(r"비교|\bcomparison\b", "", t, flags=re.I)):
                return False
            blocked = True
            anchor = False
        elif (
            anchor
            and maker
            and t.endswith(maker)
            and t[: -len(maker)].strip(" \t:：").casefold() in ("제조사", "manufacturer")
        ):
            blocked = False
        others = re.sub(r"(?<![A-Za-z0-9-])" + re.escape(model) + r"(?![A-Za-z0-9-])", "", t)
        if (
            anchor
            and SCOPE_CHANGE.search(t)
            and not label
            or re.search(r"\b[A-Za-z]+-?\d+\w*\b", others)
        ):
            return False
    return not blocked


def validate_spec(sc, p, loc, d, q, parent, phase4):
    k = d["locator_id"]
    source = loc.get(k, {})
    name, value, unit = d["spec_name"], d["raw_value"], d["raw_unit"]
    text = p["sources"].get(k, "")
    kind = source.get("kind")
    errors = []
    good = bool(
        q
        and value.strip()
        and value in q.get(k, "")
        and name.strip()
        and any(name in t for t in q.values())
        and all(i in q for i in d["condition_refs"])
    )
    if not good:
        errors.append("unverified_source")
    if d["role"] != "product" or d["configuration"] == "option" or d["condition_refs"]:
        errors.append("scope_or_condition")
    raw = dict(
        kind="spec",
        raw_name=name,
        raw_value=value,
        source=dict(
            source,
            listing=p["source"]["listing"],
            version=p["source"]["revision"],
            model_ref=p["candidate"],
            locator_id=k,
            citations=q,
        ),
    )
    path = "unbound"
    if kind in ("paragraph", "detail"):
        path = "document"
        prose = p.get("review_version") == llm.D2_VERSION
        proof = sc.prompt["evidence"].get("description", {}).get("raw", [])
        if kind == "paragraph":
            bound = any(
                x["evidence_id"] == source["evidence_id"]
                and x["xpath"].rsplit("/", 1)[0] == source["xpath"].rsplit("/", 1)[0]
                for x in proof
            )
        else:
            bound = bool(
                parent["resolved"]
                and any(
                    t.startswith("detail:") and parent["source_quote"] in v["quote"]
                    for t, v in parent["support"].items()
                )
            )
        if kind == "detail":
            before = [v for t, v in p["sources"].items() if loc[t]["kind"] == kind]
            bound = bound and before.count(text) == 1
            previous = before[: before.index(text)]
            if prose:
                bound = bound and detail_scope(
                    previous, parent["source_quote"], p["sources"].get("product:manufacturer.name")
                )
            elif any(
                RISK.search(t)
                or re.search(r"(?i)\bmodel\b|모델명", t)
                and parent["source_quote"] not in t
                for t in previous
            ):
                bound = False
        if kind == "paragraph":
            before = [
                v
                for t, v in p["sources"].items()
                if loc[t]["kind"] == kind and loc[t]["evidence_id"] == source["evidence_id"]
            ]
            bound = (
                bound
                and not any(RISK.search(t) for t in before[: before.index(text)])
                and before.count(text) == 1
            )
            if prose and any(
                re.search(r"(?i)\bmodel\b|모델명|\b[A-Za-z]+-\d+\w*\b", t)
                and parent["source_quote"] not in t
                for t in before[: before.index(text)]
            ):
                bound = False
        if (
            not bound
            or not line_check(text, name, value, prose=prose)
            or q.get(k) != text
            or set(q) != {k}
        ):
            errors.append("unbound_statement")
        if kind == "detail":
            extra = text.replace(name, "", 1).replace(value, "", 1).strip(" \t:：-•·")
            if extra and not (prose and text.endswith((name, value))):
                errors.append("unresolved_context")
    elif kind == "cell":
        path = "table"
        row = source["row"]
        table = source["table"]
        cells = {
            i: cell_info
            for i, cell_info in loc.items()
            if cell_info.get("table") == table
            and cell_info.get("evidence_id") == source["evidence_id"]
        }
        labels = [
            i
            for i, cell_info in cells.items()
            if i in q
            and cell_info["row"] == row
            and cell_info["col"] == 1
            and p["sources"][i] == name == q[i]
        ]
        if k in phase4:
            g = phase4[k]
            path = "phase4"
            if g.status != "confirmed" or g.inherited_hold_refs or g.conflict_refs:
                errors.extend(g.reason_codes)
            row_raw = json.loads(g.decision_result)["raw"]
            if row_raw.get("name", "").strip() != name or row_raw.get("value", "").strip() != value:
                errors.append("scope_value_mismatch")
            else:
                raw.update(raw_name=row_raw["name"], raw_value=row_raw["value"])
        else:
            # Only a complete, unmerged label/value row tied to this product.
            same = [i for i, cell_info in cells.items() if cell_info["row"] == row]
            if (
                row < 2
                or not any(cell_info["row"] == 1 for cell_info in cells.values())
                or len(same) not in (2, 3)
                or any(cell_info["span"] != ["1", "1"] for cell_info in cells.values())
                or not any(
                    source["evidence_id"] == x["evidence_id"]
                    for x in sc.prompt["evidence"].get("description", {}).get("raw", [])
                )
                or any(RISK.search(p["sources"][i]) for i in cells)
                or not all(loc[i]["tag"] == "th" for i in cells if loc[i]["row"] == 1)
                or any(
                    parent["source_quote"] not in p["sources"][i]
                    for i in cells
                    if loc[i]["row"] == 1 and any(ch.isdigit() for ch in p["sources"][i])
                )
            ):
                errors.append("no_verified_row_binding")
            if len(same) == 3:
                u = next((i for i in same if cells[i]["col"] == 3), None)
                if not unit or q.get(u) != unit or p["sources"].get(u) != unit:
                    errors.append("unverified_unit")
                else:
                    raw["unit"] = unit
                    q = {i: t for i, t in q.items() if i != u}
        if (
            len(labels) != 1
            or q.get(k) != text
            or value != text
            or source["col"] != 2
            or set(q) != {k, *labels}
        ):
            errors.append("unverified_cells")
    else:
        errors.append("missing_guard")
    oid = "l4d:" + identity(p["source"], k, name, value)
    o = p5.observation(oid, "body", raw)
    require(normalized(o), "normalization_mismatch")
    l2 = o["l2"]
    units = l2.get("raw_units", [])
    if (unit and unit not in units) or (units and not unit):
        errors.append("unit_mismatch")
    if (any(ch.isdigit() for ch in name) or RISK.search(name)) and kind != "cell":
        errors.append("ambiguous_label")
    if (
        kind in ("detail", "paragraph")
        and not units
        and any(ch.isalpha() for ch in text.replace(name, "", 1).replace(value, "", 1))
    ):
        errors.append("possible_missing_unit")
    if not o["product_spec"]:
        errors.append(l2["reason"])
    return o, errors, good, path


def table_guards(sc, loc):
    if not sc.sales:
        return {}
    (parent,) = sc.engine.run(list(sc.sales.values())).decisions
    proof = json.loads(parent.decision_result).get("description_evidence", [])
    rows = {
        k: body_row(sc.engine.refs[v["evidence_id"]], v["table"], v["row"])
        for k, v in loc.items()
        if v["kind"] == "cell"
        and v["row"] > 1
        and v["col"] == 2
        and any(x["xpath"] == v["table"] and x["evidence_id"] == v["evidence_id"] for x in proof)
    }
    return dict(zip(rows, assign(sc.engine, parent, rows.values()), strict=True)) if rows else {}


def conflicts(results):
    groups = defaultdict(list)
    for r in results:
        if r["target_type"] == "spec_assignment":
            groups[" ".join(r["observation"]["l2"]["name"].casefold().split())].append(r)
        elif r["target_type"] == "supplier":
            groups[("vendor", r["proposal"]["vendor_role"])].append(r)
    for group in groups.values():
        if len(group) > 1:
            for r in group:
                r.update(status="held", type="A")
                r["reasons"].append(
                    "duplicate_or_conflicting_spec"
                    if "observation" in r
                    else "multiple_role_claims"
                )


def assess(c, inp, a, *, stored=False):
    d2 = inp.get("review_version") == llm.D2_VERSION
    sc, p, loc, _, prior = prepare(c, d2=d2)
    require(pack(p) == pack(inp), "changed citation or scope")
    validator = (
        Draft202012Validator(llm.d2_schema(p["candidate"]))
        if d2 and not stored
        else llm.D_VALIDATOR
    )
    if not validator.is_valid(a):
        return None, {"error": "schema"}
    children = a["specs"] + a["vendors"]
    ids = [x["candidate_id"] for x in children]
    if any(not x.strip() or x in p["sources"] for x in ids) or len(set(ids)) != len(ids):
        return None, {"error": "candidate_id"}
    obs = {o["observation_id"]: o for o in sc.packet["observations"]}
    links = {}
    for v in a["vendors"]:
        k = v["locator_id"]
        q = quotes(v, p)
        if d2:
            links[v["candidate_id"]] = vendor_link(v, q, p, obs, prior)
        elif vendor_matches(v, q, p, obs.get(k)):
            links[v["candidate_id"]] = k
    parent, base = baseline(sc, p, a, prior, links)
    parent["support"] = {k: dict(locator=loc[k], quote=t) for k, t in parent["support"].items()}
    guards = table_guards(sc, loc)
    saved = {r["observation_id"]: r for r in base["decisions"][1:]}
    results = [parent]
    for d in children:
        q = quotes(d, p)
        k = d["locator_id"]
        detail = {}
        if "vendor_role" in d:
            target = "supplier"
            linked = links.get(d["candidate_id"])
            oid = linked or k
            v = d["vendor_name"]
            o = obs.get(oid)
            good = bool(v.strip() and v in q.get(k, ""))
            errors = []
            if not linked or not good or (not d2 and set(q) - {k, "product:manufacturer.name"}):
                errors.append("unverified_vendor_role")
            if linked:
                detail["linked_l1"] = linked
            if oid in p.get("recheck", {}):
                detail["rechecked_from"] = p["recheck"][oid]
            guard = saved.get(oid)
            if not guard or guard["target_type"] != "supplier":
                errors.append("no_l1_relation")
            else:
                detail["original"] = guard
                reasons = guard["reasons"]
                if guard["status"] != "confirmed" and not (
                    parent["resolved"]
                    and reasons == ["dependency_unconfirmed"]
                    and d["vendor_role"] == "manufacturer"
                    and q.get("product:manufacturer.name") == v
                    and o["l1"]["raw_name"] == "제조사"
                ):
                    errors.extend(reasons or ["supplier_scope"])
            route = "linked_role"
        else:
            target = "spec_assignment"
            v = d["raw_value"]
            o, errors, good, route = validate_spec(sc, p, loc, d, q, parent, guards)
            oid = o["observation_id"]
            detail["observation"] = o
            obs[oid] = o
            if k in guards:
                detail["phase4"] = json.loads(guards[k].decision_result)
        protected = parent["type"] == "A" or k in prior or oid in prior or not good
        if protected:
            errors.append("protected_or_unverified")
        if parent["status"] != "confirmed" or d["applies_to"] != p["candidate"]:
            errors.append("dependency_unconfirmed")
        if not supported(d) or d["uncertainties"]:
            errors.append("incomplete_support")
        if d["status"] != "propose":
            errors.append("model_" + d["status"])
        status = "held" if errors else "confirmed"
        if (
            not protected
            and parent["status"] == "confirmed"
            and k in guards
            and guards[k].status == "excluded"
        ):
            status = "excluded"
        results.append(
            dict(
                target_type=target,
                candidate_id=p["candidate"],
                observation_id=oid,
                decision_id="d:" + identity(p["source"], target, d),
                parent_id=parent["decision_id"],
                proposal=d,
                support={i: dict(locator=loc[i], quote=t) for i, t in q.items()},
                quote_ok=good,
                source_quote=v,
                status=status,
                reasons=list(dict.fromkeys(errors)),
                type="A" if protected else route,
                **detail,
            )
        )
    conflicts(results)
    sc.packet = dict(sc.packet, observations=list(obs.values()))
    return sc, dict(
        input_revision=sc.engine.scope.revision,
        decisions=results,
        prior_A=prior,
        baseline=base,
        normalization={k: normalized(o) for k, o in obs.items()},
        counts=dict(Counter(r["status"] for r in results)),
    )
