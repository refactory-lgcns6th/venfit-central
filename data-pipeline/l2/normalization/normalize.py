"""Phase 5: one L1 observation at a time, independent of product assignment."""

import math
import re
from decimal import Decimal, localcontext

from l2.records import require

VERSION = "phase5-1.0"
ALIASES = {"㎜": "mm", "㎝": "cm", "㎾": "kW", "㎷": "mV", "㎸": "kV"}
EXPECTED = {"길이": "mm", "전력": "W", "정격전력": "W", "전압": "V", "정격전압": "V"}
ROLES = {"제조사": "manufacturer", "판매사": "seller", "브랜드": "brand"}
OPS = {
    "이상": ">=",
    "이하": "<=",
    "초과": ">",
    "미만": "<",
    "≥": ">=",
    "≤": "<=",
    "최소": ">=",
    "최대": "<=",
}
N = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
UNIT_VERSION = "l4v21-units-2"
# Each tuple is base, symbol: multiplier or (numerator, denominator, offset before scale).
# International inch, avoirdupois pound, standard gravity. Mechanical hp = 550 ft·lbf/s.
UNITS = {
    "length": ("mm", {"μm": ".001", "mm": 1, "cm": 10, "m": 1000, "km": 1000000, "in": "25.4"}),
    "area": ("m²", {"mm²": "1e-6", "cm²": "1e-4", "m²": 1}),
    "volume": ("L", {"mm³": "1e-6", "cm³": ".001", "m³": 1000, "mL": ".001", "L": 1, "cc": ".001"}),
    "power": (
        "W",
        {
            "mW": ".001",
            "W": 1,
            "kW": 1000,
            "MW": 1000000,
            "hp": "745.69987158227022",
            "PS": "735.49875",
        },
    ),
    "voltage": ("V", {"μV": "1e-6", "mV": ".001", "V": 1, "kV": 1000}),
    "current": ("A", {"μA": "1e-6", "mA": ".001", "A": 1, "kA": 1000}),
    "frequency": ("Hz", {"Hz": 1, "kHz": 1000, "MHz": 1000000, "GHz": 1000000000}),
    "pressure": (
        "Pa",
        {
            "Pa": 1,
            "kPa": 1000,
            "MPa": 1000000,
            "bar": 100000,
            "mbar": 100,
            "psi": ("4.4482216152605", ".00064516", 0),
        },
    ),
    "mass": ("kg", {"mg": "1e-6", "g": ".001", "kg": 1, "t": 1000}),
    "temperature": ("°C", {"°C": 1, "K": (1, 1, "-273.15"), "°F": (5, 9, -32)}),
    "temperature_delta": ("Δ°C", {"°C": 1, "K": 1, "°F": (5, 9, 0)}),
    "rotation": ("rpm", {"rpm": 1, "r/min": 1}),
    "resistance": ("Ω", {"Ω": 1, "kΩ": 1000, "MΩ": 1000000}),
    "force": ("N", {"N": 1, "kN": 1000}),
    "torque": ("N·m", {"N·m": 1}),
    "time": ("s", {"μs": "1e-6", "ms": ".001", "s": 1, "min": 60, "h": 3600}),
    "speed": ("m/s", {"mm/s": ".001", "m/s": 1, "m/min": (1, 60, 0), "km/h": (5, 18, 0)}),
    "flow": ("L/min", {"mL/min": ".001", "L/min": 1, "L/s": 60, "m³/h": (50, 3, 0)}),
    "percent": ("%", {"%": 1}),
    "ppm": ("ppm", {"ppm": 1}),
    "number": ("", {"": 1}),
}
SPELL = {
    **ALIASES,
    "µm": "μm",
    "µA": "μA",
    "µV": "μV",
    "µs": "μs",
    "inch": "in",
    "℃": "°C",
    "℉": "°F",
    "Nm": "N·m",
    "N⋅m": "N·m",
}
CONTEXT = {
    ("K", "kΩ", "resistance"),
    ("파이", "mm", "length"),
    ("마력", "hp", "power"),
    ("마력", "PS", "power"),
}


def symbol(s):
    return SPELL.get(s, s)


# Temperature differences require an explicit quantity.
QUANTITIES = {
    code: kind
    for kind, (_, symbols) in UNITS.items()
    if kind != "temperature_delta"
    for code in symbols
}
BASIC = {"mm", "cm", "m", "W", "kW", "mV", "V", "kV", ""}
U = r"[a-zA-Z㎜㎝㎾㎷㎸]+"
V = rf"({N})\s*({U})?"
PATTERNS = {
    "tolerance": rf"{V}\s*±\s*({N})\s*({U}|%)?",
    "range": rf"{V}\s*[~～]\s*{V}",
    "bound": rf"(>=|<=|≥|≤|>|<|최소|최대)?\s*{V}\s*(이상|이하|초과|미만)?",
    "dimension": rf"({N}(?:\s*[×xX]\s*{N}){{1,2}})\s*({U})?",
}


def _scale(kind, code):
    factor = UNITS[kind][1][code]
    return tuple(map(Decimal, factor if isinstance(factor, tuple) else (factor, 1, 0)))


def _values(tokens, kind, code, typ, relative):
    a, b, shift = _scale(kind, code)
    values = []
    with localcontext() as ctx:
        ctx.prec = 70
        for i, token in enumerate(tokens):
            require(len(token) < 40, "json_precision")
            x = Decimal(token.replace(",", ""))
            delta = i == 1 and typ == "tolerance"
            if not (delta and relative):
                x = (x + (0 if delta else shift)) * a / b
            if kind == "temperature" and not delta:
                require(x >= Decimal("-273.15"), "absolute_zero")
            if x == x.to_integral_value():
                require(abs(x) <= 9007199254740991, "json_precision")
                values.append(int(x))
            else:
                if b != 1 or code == "hp":
                    with localcontext() as rounding:
                        rounding.prec = 15
                        x = +x
                value = float(x)
                require(math.isfinite(value) and Decimal(str(value)) == x, "json_precision")
                values.append(value)
    require(not (shift and relative), "temperature_tolerance")
    return values


def normalize_spec(f):
    """Adapt a quoted L4 field without guessing the meaning of a grade."""
    raw = f["raw_value"]
    kind = "spec" if any(x.isnumeric() for x in str(raw)) or f.get("raw_unit") else "text"
    return normalize(
        dict(
            kind=kind,
            raw_name=f["spec_name"],
            raw_value=raw,
            unit=f.get("raw_unit"),
            condition=f.get("condition"),
        )
    )


def convert(f, canonical, kind, basis="explicit", proof=False):
    """Validate reviewed L4 quantity and unit evidence before running L2."""
    unit = f.get("raw_unit") or ""
    code = symbol(canonical or "")
    name = " ".join(f["spec_name"].split()).rstrip(":：").strip()
    require(name and kind in UNITS and code in UNITS[kind][1], "unsupported_unit")
    if symbol(unit) != code:
        require((unit, code, kind) in CONTEXT and basis == "contextual" and proof, "unit_conflict")
    require(basis not in ("uncertain", None) and (basis != "contextual" or proof), "uncertain_unit")
    field = dict(raw_name=name, raw_value=f["raw_value"], unit=unit, condition=f.get("condition"))
    result = _normalize(field, quantity=kind, canonical=code)
    require(result["product_spec"] is not None, result["reason"])
    a, b, shift = _scale(kind, code)
    return dict(
        rule_version=UNIT_VERSION,
        name=name,
        canonical=code,
        quantity=kind,
        base=UNITS[kind][0],
        scale=[str(a), str(b)],
        shift=str(shift),
        basis=basis,
        route=result["route"],
        product_spec=result["product_spec"],
    )


def normalize(field, *, quantity=None):
    """Phase 5 accepts extended units only with a known physical quantity."""
    if quantity is None:
        return _normalize(field)
    code = symbol((field.get("unit") or "").strip())
    require(quantity in UNITS and code in UNITS[quantity][1], "unsupported_unit")
    return _normalize(field, quantity=quantity, canonical=code)


def _normalize(field, *, quantity=None, canonical=None):
    """Always read the original input. Only product_spec is the four-field payload."""
    raw = field.get("raw_value")
    label = field.get("raw_name") or ""
    name = " ".join(label.split()).rstrip(":：").strip()
    rules = ["label_spacing"] if label != name else []
    reasons = list(dict.fromkeys(field.get("l4_reasons", [])))
    out = dict(
        input=field,
        rule_version=UNIT_VERSION if quantity else VERSION,
        rules=rules,
        l4_reasons=reasons,
        name=name,
        product_spec=None,
    )

    def finish(status, reason, review=None):
        if review and review not in reasons:
            reasons.append(review)
        if field.get("uncertain") and status in ("normalized", "preserved"):
            status = "partial"
        out.update(status=status, reason=reason)
        return out

    if field.get("error"):
        return finish("invalid", field["error"], "check_evidence")
    if field.get("read_state") == "failed":
        return finish("unreadable", "read_failed")
    if field.get("read_state") == "no_text":
        return finish("missing", "no_text")
    if field.get("presence") == "absent":
        return finish("missing", "absent")
    if "raw_value" not in field:
        return finish("invalid", "missing_value_ref", "check_evidence")
    if raw is None:
        return finish("missing", "null")
    if type(raw) not in (str, int, float) or (isinstance(raw, float) and not math.isfinite(raw)):
        return finish("invalid", "unsupported_raw_type")
    text = str(raw).strip()
    if not text or field.get("notation") == "blank":
        return finish("missing", "blank")
    if text in ("-", "—") or field.get("notation") == "missing_symbol":
        return finish("missing", "missing_symbol")
    if field.get("uncertain") and "check_reading" not in reasons:
        reasons.append("check_reading")
    if text != str(raw):
        rules.append("trim_edges")
    kind = field.get("kind", "spec")
    if kind in ("model", "party"):
        out["value"] = text
        if kind == "party":
            if name not in ROLES:
                return finish("preserved", "no_explicit_role", "party_role")
            rules.append("explicit_role")
            out["role"] = ROLES[name]
        elif re.search(r"[,;/\n]", text):
            return finish("preserved", "multiple_candidates", "model_scope")
        return finish("normalized" if rules else "preserved", kind)
    if kind not in ("spec", "text"):
        return finish("invalid", "unknown_field_kind")

    def emit(typ, data):
        out.update(spec_type=typ, spec_data=data)
        if not name:
            return finish("partial", "no_label", "spec_name")
        if field.get("qualifiers"):
            return finish("partial", "unresolved_qualifiers", "condition_scope")
        if field.get("uncertain"):
            return finish("partial", "uncertain_observation")
        out["product_spec"] = dict(spec_name=name, raw_value=raw, spec_type=typ, spec_data=data)
        return finish("preserved" if typ == "text" and not rules else "normalized", typ)

    if kind == "text":
        if field.get("unit") or field.get("condition"):
            return finish("preserved", "qualified_text", "condition_scope")
        return emit("text", {"value": text})

    condition = field.get("condition")
    if any(re.search(r"(?<![0-9,.])0[0-9]*,[0-9]", part) for part in (text, condition or "")):
        return finish("preserved", "ambiguous_separator", "number_format")
    inline = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", text)
    if inline:
        text, extra = inline.groups()
        out["inline_condition"] = extra
        if condition and condition != extra:
            return finish("preserved", "multiple_conditions", "condition_scope")
        condition = extra
    operator = {"Max.": "<=", "Min.": ">=", "max.": "<=", "min.": ">="}.get(condition)
    if operator and quantity:
        text, condition = operator + text, None
    patterns = PATTERNS
    # Allow a compound symbol only when the quoted unit covers it in full.
    if quantity and field.get("unit") and not re.fullmatch(U, field["unit"]):
        exact = rf"(?:{re.escape(field['unit'])}|{U})"
        patterns = {k: p.replace(U, exact) for k, p in PATTERNS.items()}
    for candidate_type, pattern in patterns.items():
        match = re.fullmatch(pattern, text)
        if match:
            typ = candidate_type
            break
    else:
        if not quantity and re.fullmatch(r"[+-]?[0-9.,]+\s*(?:mm|cm|m|W|kW|mV|V|kV)?", text):
            return finish("invalid", "number_format")
        return finish("preserved", "unsupported_expression", "complex_spec")

    data = {}
    other = None
    if typ == "bound":
        prefix, token, unit, suffix = match.groups()
        if prefix and suffix:
            return finish("invalid", "multiple_operators")
        op = prefix or suffix
        if op:
            data["op"] = OPS.get(op, op)
        else:
            typ = "numeric"
        tokens = [token]
    elif typ == "dimension":
        dims, unit = match.groups()
        tokens = re.split(r"\s*[×xX]\s*", dims)
        if any(v.startswith("-") for v in tokens):
            return finish("invalid", "negative_dimension")
    else:
        first, unit, second, other = match.groups()
        tokens = [first, second]
        if typ == "tolerance":
            if second.startswith(("-", "+")):
                return finish("invalid", "signed_tolerance")
            data["tol_kind"] = "relative" if other == "%" else "absolute"
        else:
            data["inclusive"] = [None, None]

    # A unit in the label is a consistency check only, never a default.
    label_unit = re.search(r"[\[(]([^\[\]()]+)[\])]$", name)
    relative = typ == "tolerance" and other == "%"
    units = [u for u in (unit, None if relative else other, field.get("unit")) if u]
    out["raw_units"] = units
    codes = [symbol(u.strip()) for u in units]
    if len(set(codes)) > 1:
        return finish("preserved", "unit_conflict", "unit_context")
    code = canonical if quantity else (codes[0] if codes else "")
    if quantity and not field.get("unit") and codes and codes[0] != code:
        return finish("preserved", "unit_conflict", "unit_context")
    if label_unit and symbol(label_unit[1]) in QUANTITIES and symbol(label_unit[1]) != code:
        return finish("preserved", "label_unit_mismatch", "unit_context")
    quantity_kind = quantity or QUANTITIES.get(code)
    if not quantity_kind or (not quantity and code not in BASIC):
        return finish("preserved", "unsupported_unit", "unit_context")
    target = UNITS[quantity_kind][0]
    if name in EXPECTED and (target or quantity) and target != EXPECTED[name]:
        return finish("preserved", "unit_conflict", "unit_context")
    if typ == "dimension" and (target != "mm" or name in ("수량", "개수", "포장수량")):
        return finish("preserved", "unclear_dimensions", "dimension_context")
    if target:
        data["unit"] = target
    if units != codes:
        rules.append("unit_spelling")
    if "," in text:
        rules.append("grouped_digits")
    try:
        values = _values(tokens, quantity_kind, code, typ, relative)
    except ValueError as exc:
        return finish("preserved", str(exc))
    rules.append(typ)
    basic = code in BASIC and not operator
    if code and code != target:
        a, b, shift = _scale(quantity_kind, code)
        if basic:
            rules.append(f"{code}*10^{a.adjusted()}->{target}")
        else:
            rules.append(f"({code}+{shift})*{a}/{b}->{target}")
    if typ == "range":
        if values[0] > values[1]:
            return finish("invalid", "reversed_range")
        data.update(min=values[0], max=values[1])
    elif typ == "tolerance":
        data.update(base=values[0], tol_value=values[1])
    elif typ == "dimension":
        data["dims"] = values
    else:
        data["value"] = values[0]
    if condition:
        temp = re.fullmatch(rf"({N})\s*(?:℃|°C)", condition.strip())
        if not temp and not quantity:
            out.update(spec_type=typ, spec_data=data)
            return finish("partial", "unsupported_condition", "condition_scope")
        if temp and basic:
            rules.append("temperature_notation")
            data["condition"] = temp[1].replace(",", "") + " °C"
        else:
            basic = False
            data["condition"] = condition
    if quantity:
        # The accepted v2.1 journal includes this provenance label in each checksum.
        out["route"] = "L2" if basic else "extended"
    return emit(typ, data)


def body_field(listing, context, *, version=None):
    """Resolve explicit refs or one verified DOM label/value pair."""
    if context in listing["spec_context"]:
        category = "spec"
    elif context in listing["party_context"]:
        category = "party"
    elif context in listing["product_context"] and context["kind"] in ("model_name", "model_raw"):
        category = "model"
    else:
        raise ValueError("Expected spec, model or party observation")
    evidence = {e["evidence_id"]: e for e in listing["evidence"]}
    ids = list(dict.fromkeys(r for k, refs in context.items() if k.endswith("_refs") for r in refs))
    rows = [evidence[r] for r in ids if r in evidence]
    docs = [
        d for d in listing["documents"] if any(d["document_id"] == r["document_id"] for r in rows)
    ]
    targets = {context["context_id"], *ids}
    holds = [
        h
        for h in listing["holds"]
        if h["target_ref"] in targets or targets.intersection(h["evidence_refs"])
    ]
    ref = dict(
        listing=listing["listing"]["listing_id"],
        version=version,
        context=context,
        documents=docs,
        evidence=rows,
        holds=holds,
    )
    reasons = []
    field = dict(kind=category, source=ref, l4_reasons=reasons)
    if context.get("assignment_status") == "held" or holds:
        reasons.append("existing_hold")
    if any(h.get("conflict_refs") for h in holds):
        reasons.append("conflict")
    if context.get("model_cell_refs") or context.get("assignment_status") == "unclassified":
        reasons.append("model_scope")
    if len(evidence) != len(listing["evidence"]):
        return dict(field, error="duplicate_evidence_id")
    if len(rows) != len(ids) or any(
        not any(d["document_id"] == e["document_id"] for d in docs) for e in rows
    ):
        return dict(field, error="broken_reference")
    labels = context.get("role_label_refs" if category == "party" else "label_refs", [])
    values = context.get("name_refs" if category == "party" else "value_refs", [])
    if not labels and not values:
        if len(rows) == 1 and category == "model":
            values = ids
        elif len(rows) == 2:
            a, b = rows
            left, right = a["locator"], b["locator"]
            tags = (left["path"].split("/")[-1], right["path"].split("/")[-1])
            if (
                a["document_id"] == b["document_id"]
                and left["parent_ref"]
                and left["kind"] == right["kind"] == "dom"
                and left["parent_ref"] == right["parent_ref"]
                and tags in (("dt", "dd"), ("th", "td"))
            ):
                labels, values = ids[:1], ids[1:]
    if len(values) != 1 or len(labels) > 1 or values[0] in labels:
        return dict(field, error="ambiguous_field_refs")
    value = evidence[values[0]]
    field.update(
        {k: value[k] for k in ("raw_value", "raw_type", "presence", "notation") if k in value}
    )
    for key, refs in (
        ("raw_name", labels),
        ("unit", context.get("unit_refs", [])),
        ("condition", context.get("condition_refs", [])),
    ):
        if refs:
            item = evidence[refs[0]].get("raw_value")
            if len(refs) != 1 or not isinstance(item, str) or not item.strip():
                return dict(field, error="ambiguous_" + key)
            field[key] = item
    if context.get("footnote_refs") or context.get("exception_refs"):
        field["qualifiers"] = True
    return field


def media_field(
    sample, uid, table_id=None, *, value=None, label=None, unit=None, condition=None, kind="spec"
):
    """Use explicit zero-based cell indices only. Never infer the applicable model."""
    obs = sample["observations"][uid]
    meta = obs["unit"]
    ref = dict(
        uid=uid,
        snapshot=sample["snapshot"],
        analysis_version=sample["version"],
        refs=sample["edges"].get(uid, {}).get("refs", []),
        **{k: meta[k] for k in ("hash", "kind", "page", "path", "coordinate", "state", "risks")},
    )
    field = dict(kind=kind, source=ref, l4_reasons=[])
    if meta["state"] == "실패":
        return dict(field, read_state="failed")
    if meta.get("ocr_state") == "문자 미검출":
        return dict(field, read_state="no_text")
    tables = [p for p in obs["tables"] if p["table"]["id"] == table_id]
    if len(tables) != 1 or value is None:
        return dict(field, error="missing_table_or_value")
    table = tables[0]["table"]
    ref.update(table=table_id, frame=table["frame"], restoration=table["status"], cells={})
    for key, index in (
        ("raw_value", value),
        ("raw_name", label),
        ("unit", unit),
        ("condition", condition),
    ):
        if index is None:
            continue
        if not 0 <= index < len(table["cells"]):
            return dict(field, error="missing_cell")
        cell = table["cells"][index]
        ref["cells"][key] = dict(index=index, cell=cell)
        field[key] = cell[5]
    ref["classification"] = sample["classes"][uid]["classification"]
    field["uncertain"] = bool(
        meta["risks"]
        or meta["state"] != "완료"
        or table["status"] != "복원 성공"
        or ref["classification"] != "재사용 가능"
    )
    paths = tables[0]["scope"].get("value_paths", [])
    ref["scope_candidates"] = [p for p in paths if p[0] == value + 1]
    if any("모델 범위 확인" in p[-1] for p in ref["scope_candidates"]):
        field["l4_reasons"].append("model_scope")
    if not ref["refs"]:
        field["l4_reasons"].append("missing_media_reference")
    return field
