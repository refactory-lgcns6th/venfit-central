"""Per-listing enrichment. Reuse the audited rules without running historical batches."""

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256

from l4 import table_extractor as te
from l4 import v2_batch as batch
from l4.v2 import DEV, fields, pack, require

from scripts import recover_text_recall_v6 as recall

PRIVATE = re.compile(
    r"기밀도면|기밀(?!시험|검사|성|도|패킹)|대외비|사외비|비공개|외부유출금지|무단복제금지|"
    r"CONFIDENTIAL|INTERNALUSEONLY|PROPRIETARY"
)


def private(text):
    return bool(PRIVATE.search(te.key(text)))


def fallback(d, sources):
    c, r = d["candidate"], d.get("review", {})
    if c["kind"] != "spec" or r.get("verdict") != "confirm" or r.get("issues") != []:
        return
    f = fields(c)
    if te.commercial(f["spec_name"]):
        d.update(status="held", reason="commercial_key")
        return
    u, w = c["unit"], r.get("unit")
    symbol = f.get("raw_unit") or te.inline_unit(f["raw_value"]) or u["canonical_unit"]
    single = te.needs_quantity(symbol)
    if d["status"] == "confirmed":
        if not single or (
            w
            and w["unit_status"] == "verified"
            and u["quantity_kind"]
            and u["quantity_kind"] == w["verified_quantity"]
        ):
            return
        d.update(status="held", reason="ambiguous_symbol")
    elif d["reason"] not in {
        "unsupported_unit",
        "unsupported_expression",
        "expression_mismatch",
        "qualified_text",
        "unit_unresolved",
        "uncertain_unit",
        "unit_disagreement",
    }:
        return
    if w and not w["expression_preserved"]:
        return
    if not single and (not w or w["unit_status"] == "invalid"):
        return
    if any(
        sources[q["loc"]]["text"][q["start"] : q["end"]] != q["verbatim_excerpt"]
        for q in d["grounding"] + d["review_grounding"]
    ):
        return
    try:
        if not single:
            recall.v4.check_dimension(u, w)
    except ValueError:
        return
    name, raw = f["spec_name"].strip(), f["raw_value"]
    if (
        not name
        or not raw.strip()
        or te.key(name) == te.key(raw)
        or te.MISSING.fullmatch(raw.strip())
    ):
        return
    spec = te.verbatim(name, raw)
    d.update(
        status="confirmed",
        reason="confirmed",
        normalization=dict(
            name=spec["spec_name"], product_spec=spec, route="verbatim", original_reason=d["reason"]
        ),
    )


def upper(s, sources, held):
    src = s["source"]
    if not src.get("path"):
        return [], None
    root = recall.RAW.resolve()
    path = (root / src["path"]).resolve()
    require(
        path.is_relative_to(root) and path.suffix.lower() in {".html", ".htm", ".json"},
        "source path",
    )
    if re.fullmatch("[0-9a-f]{64}", path.stem) and path.stem != src["sha256"]:
        held["source_hash"] += 1
        return [], None
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        held["source_missing"] += 1
        return [], None
    require(sha256(data).hexdigest() == src["sha256"], "HTML hash")
    if src["mall"] == "GobizKOREA":
        return list(recall.upper(dict(s, sources=sources), data)), None
    if path.suffix.lower() == ".json" or not data.strip():
        return [], None
    dom = te.html.fromstring(data.decode("utf-8-sig", errors="replace"))
    return list(te.attributes(dom, sources)), dom


def grids(sources, dom, held):
    # Restored cells already carry coordinates. Expand each table just once.
    if any(x["kind"] in ("th", "td") for x in sources.values()):
        yield from te.source_tables(sources, held).items()
    elif dom is not None:
        for n, grid in enumerate(te.html_tables(dom)):
            if any(x.evidence_loc in sources for x in grid.values()):
                continue  # Already handled by the upper attribute parser.
            for cell in grid.values():
                loc = cell.evidence_loc
                sources[loc] = dict(text=cell.raw_text, locator=dict(xpath=loc))
            yield f"DOM{n}", grid


def tables(s, row, blocked):
    sources = dict(s["sources"])
    items = {i: x["raw_model_name"] for i, x in enumerate(row["items"])}
    held = Counter()
    attrs, dom = upper(s, sources, held)

    def pairs():
        if len(items) == 1:
            for header, loc in attrs:
                yield False, 0, [header], loc, "KV", None
        else:
            held["ambiguous_attributes"] += len(attrs)
        for table, grid in grids(sources, dom, held):
            for i, path, cell, model in te.spec_pairs(grid, items):
                yield (
                    False,
                    i,
                    [h.evidence_loc for h in path],
                    cell.evidence_loc,
                    table,
                    model and model.evidence_loc,
                )
            for i, path, cell, model in te.shared_model_pairs(grid, items):
                yield (
                    True,
                    i,
                    [h.evidence_loc for h in path],
                    cell.evidence_loc,
                    table,
                    model.evidence_loc,
                )

    def candidates():
        individual, shared = set(), []
        for is_shared, i, headers, loc, table, model in pairs():
            labels = [sources[h]["text"].strip() for h in headers]
            name = " / ".join(labels)
            raw = sources[loc]["text"]
            units = re.findall(r"[\[(]([^()\[\]]+)[\])]", name)
            if len(headers) > 1:
                units.append(labels[-1])
            units = {
                te.l2.symbol(u.strip())
                for u in units
                if te.l2.symbol(u.strip()) in te.l2.QUANTITIES
            }
            stored = sources[loc].get("header_unit")
            if stored:
                units.add(te.l2.symbol(stored))
            if len(units) > 1:
                held["header_conflict"] += 1
                continue
            unit = next(iter(units), "")
            if unit == "min" and not re.search("time|시간|주기", name, re.I):
                unit = ""
            candidate = dict(
                item_id=i,
                table=table,
                header_locs=headers,
                header_unit=unit,
                model_loc=model,
                evidence_loc=loc,
                start=0,
                end=len(raw),
                **te.product_spec(name, raw, unit),
            )
            if is_shared:
                shared.append(candidate)
            else:
                if te.reviewable(name, raw):
                    individual.add((i, recall.final_label(name)))
                yield candidate
        # A common value never replaces a field with direct model-specific evidence.
        for candidate in shared:
            field = candidate["item_id"], recall.final_label(candidate["spec_name"])
            if field in individual:
                held["individual_spec_precedence"] += 1
            else:
                yield candidate

    return select(row, sources, candidates(), held, blocked)


def select(row, sources, jobs, held, blocked):
    groups = defaultdict(list)
    for x in jobs:
        i, name, raw = x["item_id"], x["spec_name"], x["raw_value"]
        src = sources[x["evidence_loc"]]
        require(src["text"][x["start"] : x["end"]] == raw, "source slice")
        if (
            not te.reviewable(name, raw)
            or batch.CONTACT.search(name + " " + raw)
            or private(name + raw)
        ):
            held["non_spec"] += 1
            continue
        if any(i == parent and recall.equivalent(name, other) for parent, other in blocked):
            held["body_hold"] += 1
            continue
        if any(
            recall.equivalent(name, p["product_spec"]["spec_name"])
            for p in row["items"][i]["specs"]
        ):
            held["existing_spec"] += 1
            continue
        x["location"] = src["locator"]
        if "table" in x:
            x["scope"] = sources[x["model_loc"]]["text"] if x["model_loc"] else ""
            if private(x["scope"]) or batch.CONTACT.search(x["scope"]):
                held["unsafe_scope"] += 1
                continue
            x["headers"] = [sources[h]["locator"] for h in x["header_locs"]]
            if x["model_loc"]:
                x["model"] = sources[x["model_loc"]]["locator"]
        groups[i, recall.final_label(name)].append(x)
    accepted, conflicts = [], []
    for group in groups.values():
        if len({pack(x["spec_data"]) for x in group}) > 1:
            held["conflict"] += len(group)
            conflicts.extend([x["item_id"], x["spec_name"]] for x in group)
        else:
            accepted.append(group[0])
            held["duplicate"] += len(group) - 1
    return dict(accepted=accepted, holds=+held, conflicts=conflicts)


CONTEXT = """
Judge trade terms from the actual context. A word like delivery, packaging, 포장 or 박스
can be a technical label. Keep product properties such as delivery pressure, packing speed,
gearbox material and control box ratings. Exclude shipment and sales terms and promotional claims."""


def request(ledger, s, row, stage, payload):
    prior = [x["product_spec"] for item in row["items"] for x in item["specs"]]
    wire = recall.request(
        s["source"]["listing"], stage, dict(enumerate(row["items"])), prior, payload
    )
    if not wire:
        return [], None
    req = json.loads(wire)
    req["instructions"] += CONTEXT
    if stage == 1 and ledger.config.get("table_reasons"):
        req["instructions"] = (
            req["instructions"]
            .replace("Return empty if unsure.", "Set keep=false if unsure.")
            .replace("Keep indices ONLY", "Keep pairs ONLY")
        )
        req["instructions"] += """
Return one decision for EVERY pair. id is its index as a decimal string.
Give a short Korean reason for each decision citing the relevant field or product context.
If evidence is insufficient, say what is missing. Do not invent facts."""
        review = recall.obj(
            dict(id={"type": "string"}, keep={"type": "boolean"}, reason={"type": "string"})
        )
        req["text"]["format"].update(
            name="table_decisions", schema=recall.obj(dict(reviews=recall.v.array(review)))
        )
        req["max_output_tokens"] = max(req["max_output_tokens"], 96 * len(payload))
        return ledger.request(req, "tables.review", [str(x[0]) for x in payload])
    return ledger.request(req, "tables.review" if stage == 1 else "residual.extract")


def review_tables(ledger, s, row, plan):
    pairs = plan["accepted"]
    if not pairs:
        return plan
    payload = [
        [i, p["item_id"], p["table"], p["spec_name"], p["raw_value"], p["scope"]]
        for i, p in enumerate(pairs)
    ]
    decisions, h = request(ledger, s, row, 1, payload)
    if ledger.config.get("table_reasons"):
        reviews = [
            dict(
                d,
                item_id=pairs[int(d["id"])]["item_id"],
                spec_name=pairs[int(d["id"])]["spec_name"],
                evidence_loc=pairs[int(d["id"])]["evidence_loc"],
            )
            for d in decisions
        ]
        plan = dict(plan, reviews=reviews)
        chosen = {int(d["id"]) for d in decisions if d["keep"]}
    else:
        chosen = set(decisions)  # Replay historical keep-only checkpoints.
    held = dict(plan["holds"])
    dropped = [i for i in range(len(pairs)) if i not in chosen]
    if dropped:
        held["review_excluded"] = dropped
    return dict(
        plan, request=h, holds=held, accepted=[p for i, p in enumerate(pairs) if i in chosen]
    )


def residual(ledger, s, row, blocked):
    items = dict(enumerate(row["items"]))
    prior = [x["product_spec"] for item in items.values() for x in item["specs"]]
    if len(prior) > 2:
        return dict(accepted=[], holds={}, skipped="sufficient_specs")
    lines, seen = {}, set()
    for loc, x in s["sources"].items():
        text = x["text"]
        if (
            x["kind"] not in ("detail", "short_desc")
            or len(text) > 24000
            or private(text)
            or te.EMAIL_OR_URL.search(text)
            or batch.CONTACT.search(text)
            or batch.CONTACT.search(pack(text))
        ):
            continue
        # Leave offsets intact and retain surrounding context for the model.
        for spec in prior:
            # A repeated value can also belong to a different field on this line.
            if spec["spec_name"] in text and text.count(spec["raw_value"]) == 1:
                for key in ("spec_name", "raw_value"):
                    text = text.replace(spec[key], " " * len(spec[key]), 1)
        if text.strip() and text.strip() not in seen:
            lines[loc] = text
            seen.add(text.strip())
    body = "\n".join(lines.values()).strip()
    if len(body) < 8 or not (recall.SIGNAL.search(body) or len(body) >= 80):
        return dict(accepted=[], holds={}, skipped="no_description")
    specs, h = request(ledger, s, row, 2, list(lines.items()))
    if not h:
        return dict(accepted=[], holds={"unsafe_request": 1})
    held, checked = Counter(), []
    for spec in specs:
        loc, i, raw = spec["loc"], spec["item_id"], spec["quote"]
        text = lines.get(loc, "")
        original = s["sources"][loc]["text"] if loc in lines else ""
        start = recall.quote_start(original, spec["name"], raw)
        end = start + len(raw)
        if start < 0 or text[start:end] != raw:
            held["quote"] += 1
            continue
        if not recall.scope_ok(original, i, items):
            held["scope"] += 1
        elif (
            raw.rstrip().endswith(("/", "…", "..."))
            or raw[0].isdigit()
            and re.search(
                r"(?:\d|\b(?:up to|at least|less than|more than|over|under|approximately)|[±≤≥<>~–]|"
                r"\d\s*[-x×]|최대|최소|약)\s*$",
                original[:start],
                re.I,
            )
            or raw[-1].isdigit()
            and re.match(r"\s*(?:\d|[±~～×]|[xX]\s*\d|이상|이하|미만|초과)", original[end:])
        ):
            held["partial_expression"] += 1
        else:
            checked.append(
                dict(
                    item_id=i,
                    evidence_loc=loc,
                    start=start,
                    end=end,
                    **te.product_spec(spec["name"].strip(), raw),
                )
            )
    return dict(select(row, s["sources"], checked, held, blocked), request=h)


def attach(row, capture, stage, result):
    src = row["source"]
    for j, x in enumerate(result["accepted"]):
        item = row["items"][x["item_id"]]
        ref = f"{stage}.{j}"
        spec = {k: x[k] for k in ("spec_name", "raw_value", "spec_type", "spec_data")}
        locator = dict(
            revision=src["revision"],
            sha256=src["sha256"],
            ref=ref,
            **{k: v for k, v in x.items() if k not in spec},
        )
        item["evidence"].append(
            dict(
                ref=ref,
                observation_id=ref,
                locator=pack(locator),
                excerpt=x["raw_value"],
                captured_at=capture[src["sha256"]],
                s3_uri=DEV + src["revision"] + "/" + src["sha256"],
            )
        )
        item["specs"].append(
            dict(decision="confirmed", evidence_ref=ref, observation_id=ref, product_spec=spec)
        )
