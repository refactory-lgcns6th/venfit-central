"""Bind selected source locations, never caller-supplied values or verdicts."""

import json
from collections import defaultdict
from dataclasses import dataclass, replace

from l2.engine import Spec, _body, identity, pack
from l2.records import Ref, require

RULES = "phase4-v1"
ROLES = {
    "Component only": "component_only",
    "Compatible device only": "compatibility_target",
    "Comparison only": "comparison_model",
    "Reference only": "reference_model",
    "Not applicable": "not_applicable_to_item",
}


def media_links(db, listing):
    """Read only explicit Phase 3 edges. No join by URL, uid or hash alone."""
    for row in db.execute(
        """
        SELECT r.snapshot,r.ref,r.listing,r.parent_sha256,r.candidates,r.original,
               o.sha256,o.kind,o.page,o.frames,o.analysis_version,o.path,o.observation
        FROM media_reference_units e JOIN media_references r ON e.reference_id=r.id
        JOIN media_observations o ON e.observation_id=o.id AND r.media_sha256=o.sha256
        WHERE r.listing=? ORDER BY r.snapshot,r.ref,o.sha256,o.kind,o.page,o.frames,o.analysis_version
    """,
        (listing,),
    ):
        (
            snapshot,
            ref,
            owner,
            parent,
            versions,
            original,
            sha,
            kind,
            page,
            frames,
            version,
            path,
            data,
        ) = row
        raw = json.loads(original)["raw"]
        obs = json.loads(data)
        u = obs["unit"]
        require(
            (raw["상품"], raw["SHA256"], u["hash"], u["kind"], u["page"] or 0, u["path"])
            == (owner, sha, sha, kind, page, path),
            "inconsistent media edge",
        )
        yield dict(
            snapshot=snapshot,
            ref=ref,
            listing=owner,
            parent_sha256=parent,
            candidates=json.loads(versions),
            url=raw["URL"],
            sha256=sha,
            kind=kind,
            page=u["page"],
            frames=frames,
            analysis_version=version,
            path=path,
            coordinate=u["coordinate"],
            offset=u["coordinate_shift"],
            observation=obs,
        )


@dataclass(frozen=True)
class BodyRow:
    ref: Ref
    table: str
    row: int


@dataclass(frozen=True)
class MediaRow:
    link: dict
    source: Ref | None
    table: str
    cells: dict
    option: Ref | None = None


def body_row(ref, table, row):
    return BodyRow(ref, table, row)


def media_row(link, source, table, *, option=None, **cells):
    """Cell numbers are one-based positions in the legacy table, not row IDs."""
    return MediaRow(link, source, table, cells, option)


def _body_spec(engine, sale, request, errors, refs):
    # Only the simple Process/Description table cited by an existing model decision.
    ref, path, row = request.ref, request.table, request.row
    refs.append(ref)
    root = _body(engine.raw(ref))
    proof = sale.get("description_evidence", [])
    tables = [] if root is None else root.xpath(".//table")
    table = next((t for t in tables if t.getroottree().getpath(t) == path), None)
    require(
        table is not None
        and any(p["evidence_id"] == ref.key and p["xpath"] == path for p in proof),
        "uncited description table",
    )
    rows = table.xpath("./tr|./tbody/tr")
    require(1 < row <= len(rows), "body row")
    header = [c.text_content() for c in rows[0].xpath("./td|./th")]
    cells = rows[row - 1].xpath("./td|./th")
    if (
        header != ["Process", "Description"]
        or len(cells) != 2
        or table.xpath(".//*[@rowspan or @colspan]|.//sup|.//table")
    ):
        errors.append("row_assignment_uncertain")
    raw = dict(zip(("name", "value"), (c.text_content() for c in cells), strict=False))
    return raw, dict(
        body=dict(
            evidence_id=ref.key,
            table=path,
            row=row,
            cells=[c.getroottree().getpath(c) for c in cells],
        )
    )


def _link(engine, request, errors, refs):
    link, ref = request.link, request.source
    loc = {k: v for k, v in link.items() if k != "observation"}
    if link["listing"] != engine.scope.listing_id:
        errors.append("listing_mismatch")
    versions = [
        v
        for v in link["candidates"]
        if link["parent_sha256"]
        and v["listing"] == engine.scope.listing_id
        and v["sha256"] == link["parent_sha256"]
        and v["input_revision"] == engine.scope.revision
    ]
    if len(versions) != 1:
        errors.append("ambiguous_scope")
    else:
        loc["document"] = versions[0]
    if ref is None:
        errors.append("missing_evidence")
        return loc
    refs.append(ref)
    value = engine.raw(ref)
    matches = []
    if engine.ev[ref.key]["rule_id"] == "description_html":
        root = _body(value)
        if root is not None:
            matches = [
                n.getroottree().getpath(n)
                for n in root.xpath(".//image-node|.//img|.//a")
                if n.get("src" if n.tag != "a" else "href") == link["url"]
            ]
    elif (
        engine.ev[ref.key]["rule_id"] in ("media_url", "image_url", "pdf_url")
        and value == link["url"]
    ):
        matches = [ref.location.locator]
    loc.update(evidence_id=ref.key, positions=matches)
    if len(matches) != 1:
        errors.append("ambiguous_scope")
    return loc


def _media_spec(engine, parent, code, request, errors, refs):
    loc = _link(engine, request, errors, refs)
    obs = request.link["observation"]
    (pair,) = [p for p in obs["tables"] if p["table"]["id"] == request.table]
    t = pair["table"]
    cells = t["cells"]
    numbers = request.cells
    require(
        set(numbers) <= {"name", "value", "model", "unit", "option", "role", "condition", "note"}
        and "value" in numbers
        and all(type(i) is int and 1 <= i <= len(cells) for i in numbers.values()),
        "invalid cell selection",
    )
    chosen = {k: cells[i - 1] for k, i in numbers.items()}
    raw = {k: c[5] for k, c in chosen.items()}
    loc.update(
        table=t["id"],
        frame=t["frame"],
        status=t["status"],
        risks=obs["unit"]["risks"],
        cells={
            k: dict(
                number=numbers[k],
                row=c[0],
                column=c[1],
                rowspan=c[2],
                colspan=c[3],
                box=c[4],
                tokens=c[6],
            )
            for k, c in chosen.items()
        },
    )
    if (
        t["status"] != "복원 성공"
        or t.get("ambiguous")
        or t.get("weak_cuts")
        or t.get("unplaced")
        or len(set(numbers.values())) != len(numbers)
    ):
        errors.append("row_assignment_uncertain")
    if t.get("conflict") or "겹치는 판독 차이" in loc["risks"]:
        errors.append("conflicting_evidence")
        loc["reading_conflict"] = True
    if (
        obs["unit"]["state"] == "실패"
        or set(t.get("low", [])) & set(numbers.values())
        or any(r in loc["risks"] for r in ("저신뢰 문자", "내장 문자 손상 의심", "문자 미검출"))
        or loc["frames"] == "unknown"
        or t["frame"] not in json.loads(loc["frames"])
        or any(not c[4] or len(c[4]) != 4 or not c[5].strip() for c in chosen.values())
    ):
        errors.append("missing_evidence")

    value = chosen["value"]
    row, col, height, width = value[:4]

    def covers(cell, r, c):
        return cell[0] <= r < cell[0] + cell[2] and cell[1] <= c < cell[1] + cell[3]

    # Restrict positive attribution to a model column and an explicit column header.
    name, model = chosen.get("name"), chosen.get("model")
    path = t.get("header_path", {}).get(str(col), [])
    if not (
        name
        and name[0] + name[2] <= row
        and covers(name, name[0], col)
        and width == 1
        and name[3] == 1
        and (numbers["name"] in path if path else name[0] == 1)
        and all(i in numbers.values() for i in path)
        and sum(covers(c, row, col) for c in cells) == 1
    ):
        errors.append("row_assignment_uncertain")
    if not model or not t.get("model_headers"):
        errors.append("ambiguous_model")
    else:
        headers = [cells[i - 1] for i in t["model_headers"]]
        if not (
            any(h[0] < row and covers(h, h[0], model[1]) for h in headers)
            and row <= model[0] < row + height
            and model[2:4] == [1, 1]
            and model[1] != col
            and numbers["model"] in t["model_rows"]
        ):
            errors.append("row_assignment_uncertain")
        if pack(raw["model"]) != pack(code) and raw.get("role") not in ROLES:
            errors.append("ambiguous_model")
    if height > 1:
        # One merged cell, explicitly bounded by a distinct model on every row.
        models = [
            cells[i - 1] for i in t.get("model_rows", []) if row <= cells[i - 1][0] < row + height
        ]
        if (
            not model
            or len(models) != height
            or len({m[5] for m in models}) != height
            or {m[0] for m in models} != set(range(row, row + height))
            or any(m[1] != model[1] or not m[5] for m in models)
            or any(sum(covers(c, i, col) for c in cells) != 1 for i in range(row, row + height))
        ):
            errors.append("ambiguous_scope")
    for key, c in chosen.items():
        if key in ("name", "model", "value"):
            continue
        if (
            key == "unit"
            and c[0] < row
            and covers(c, c[0], col)
            and numbers[key] in t.get("units", [])
        ):
            continue
        if not (
            c[0] == row
            and c[2] == height
            and any(h[0] < row and covers(h, h[0], c[1]) and h[5] == key.title() for h in cells)
        ):
            errors.append("ambiguous_scope")
    for key in ("role", "option", "condition", "note", "unit"):
        if key not in chosen and any(h[0] < row and h[5] == key.title() for h in cells):
            errors.append("ambiguous_scope")
    for i in t.get("notes", []) + t.get("conditions", []):
        if i not in numbers.values():
            other = cells[i - 1]
            # Only discard a qualifier explicitly bound to a different model row.
            if not (
                other[0] not in range(row, row + height)
                and other[2] == 1
                and any(cells[j - 1][0] == other[0] for j in t.get("model_rows", []))
            ):
                errors.append("ambiguous_scope")
    if t.get("scope_warnings") or any(
        path[-1] for path in pair["scope"].get("value_paths", []) if path[0] == numbers["value"]
    ):
        errors.append("ambiguous_scope")
    if "option" in chosen or request.option:
        opt = request.option
        if opt:
            refs.append(opt)
        if not (
            opt
            and parent.decision_type in ("registered_configuration", "item_identity")
            and engine.ev[opt.key]["rule_id"] == "option"
            and engine.raw(opt) == raw.get("option")
            and any(
                engine.row_key(r) == engine.row_key(opt) and engine.raw(r) == code
                for r in parent.target_refs
                if r.kind == "evidence"
            )
        ):
            errors.append("registration_unconfirmed")
    if raw.get("role") not in (*ROLES, "Product", None):
        errors.append("ambiguous_scope")
    if (raw.get("model") != code and raw.get("role") == "Product") or (
        raw.get("model") == code
        and raw.get("role")
        in ("Component only", "Compatible device only", "Reference only", "Comparison only")
    ):
        errors.append("conflicting_evidence")
    return raw, dict(media=loc, shared=height > 1)


def assign(engine, parent, rows, *, relations=()):
    """Assess all selected citations of a sale together, one decision per location."""
    require(
        parent.input_ref == engine.scope
        and parent.decision_type
        in ("sales_model", "sales_target", "registered_configuration", "item_identity"),
        "foreign or invalid sale",
    )
    sale = json.loads(parent.decision_result)
    code = sale["code"]
    model_refs = [
        r
        for r in parent.evidence_refs
        if r not in engine.listing_refs
        and r in parent.target_refs
        and pack(engine.raw(r)) == pack(code)
    ]
    relations = tuple(relations)
    if (
        engine.scope.source_id == "komachine"
        and parent.status == "held"
        and not engine.model_refs.get("stock_entry")
    ):
        relations += tuple(
            engine.relation(h["target_ref"])
            for h in engine.holds.values()
            if h["scope"] == "stock_entry"
        )
    candidates = []
    groups = defaultdict(list)
    for request in rows:
        errors, refs = [], []
        refs.extend(model_refs)
        if not model_refs:
            errors.append("missing_evidence")
        if isinstance(request, Spec):
            require(request.sale.code in model_refs, "unbound body spec")
            prior = engine._spec(request, parent)
            refs.extend(prior.target_refs)
            if prior.status == "held":
                errors.extend(prior.reason_codes)
            raw = dict(value=engine.raw(request.value))
            fields = {}
            for r in engine.refs.values():
                field = engine.ev[r.key]["rule_id"]
                if field not in ("spec_name", "unit", "condition", "note", "option", "role"):
                    continue
                if engine.row_key(r) != engine.row_key(request.value):
                    continue
                refs.append(r)
                if field in fields or field in ("option", "role"):
                    errors.append("ambiguous_scope")
                fields[field] = r.key
                raw["name" if field == "spec_name" else field] = engine.raw(r)
            trace = dict(
                body=dict(
                    evidence_id=request.value.key,
                    applies=request.applies.key if request.applies else None,
                    fields=fields,
                ),
                shared=prior.reason_code == "shared_spec_confirmed",
            )
        elif isinstance(request, BodyRow):
            raw, trace = _body_spec(engine, sale, request, errors, refs)
        else:
            raw, trace = _media_spec(engine, parent, code, request, errors, refs)
        if not raw.get("name") or raw.get("value") is None or raw["value"] == "":
            errors.append("missing_evidence")
        if raw.get("value") in ("-", "—", "–"):
            errors.append("ambiguous_missing_value")
        record = dict(
            rule_version=RULES,
            code=code,
            model_evidence=[r.key for r in model_refs],
            raw=raw,
            **trace,
        )
        key = pack([raw.get(k) for k in ("name", "option", "condition", "note")])
        if isinstance(request, Spec) and prior.status == "excluded":
            record["non_application"] = prior.reason_code
        candidate = (record, refs, errors, request.relations if isinstance(request, Spec) else ())
        candidates.append(candidate)
        if not errors and "non_application" not in record:
            groups[key].append(candidate[:3])

    for group in groups.values():
        if len({pack([r["raw"].get(k) for k in ("value", "unit")]) for r, _, _ in group}) > 1 or (
            len({r["raw"].get("role") in ROLES for r, _, _ in group}) > 1
        ):
            sources = sorted([r.get("body") or r["media"] for r, _, _ in group], key=pack)
            conflicting = sorted({ref for _, refs, _ in group for ref in refs}, key=lambda r: r.key)
            for record, refs, errors in group:
                errors.append("conflicting_evidence")
                record["conflict_locations"] = sources
                refs.extend(conflicting)

    result = []
    for record, refs, errors, links in candidates:
        reason = "shared_spec_confirmed" if record.get("shared") else "spec_assignment_confirmed"
        decision = engine._decision(
            "spec_assignment",
            list(dict.fromkeys(refs)) or engine.listing_refs,
            relations + links,
            errors,
            reason,
            record.get("non_application") or ROLES.get(record["raw"].get("role")),
            parent.listing_item_id,
            record,
            parent=parent,
        )
        # The shared engine only knows L1 keys. Include cell positions and analysis version too.
        result.append(replace(decision, decision_id="d:" + identity(decision.decision_id, record)))
    return tuple(result)
