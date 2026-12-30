"""Deterministic L0 documents -> one L1 listing. Requires lxml and ruamel.yaml."""

from __future__ import annotations

import argparse
import csv
import io
import json
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from lxml import html

SCHEMAS = Path(__file__).resolve().parents[1] / "schemas"
OPERATIONS = ("copy_raw", "map_exact", "link_by_key", "link_structure", "preserve_only")
ABSENT = object()
TYPES = {
    type(None): "null",
    str: "string",
    int: "number",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


@lru_cache(maxsize=64)
def _validate(encoded, name):
    schema = SCHEMAS / name
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        result = subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference='Stop'; $s=[Console]::In.ReadToEnd(); "
                "if (!(Test-Json -Json $s -SchemaFile ./" + name + ")) {exit 1}",
            ],
            cwd=SCHEMAS,
            input=encoded,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if result.returncode:
            raise ValueError(f"Validation failed ({name}): " + result.stderr) from None
    else:
        validator = Draft202012Validator(json.loads(schema.read_text(encoding="utf8")))
        error = next(validator.iter_errors(json.loads(encoded)), None)
        if error:
            raise ValueError(error.message)


def load_mapping(source, *, strict=False):
    """Accept a YAML path, YAML text or decoded mapping. Validate before reading L0."""
    if isinstance(source, Path) or (
        isinstance(source, str)
        and "\n" not in source
        and source.endswith((".yaml", ".yml", ".json"))
    ):
        source = Path(source).read_text(encoding="utf-8-sig")
    if isinstance(source, (str, bytes)):
        from ruamel.yaml import YAML
        from ruamel.yaml.error import YAMLError

        try:
            source = YAML(typ="safe", pure=True).load(source)
        except YAMLError as exc:
            raise ValueError("Invalid mapping YAML") from exc
    if not isinstance(source, dict) or not isinstance(source.get("rules"), list):
        raise ValueError("Expected a mapping with rules")
    if strict and not source["rules"]:
        raise ValueError("strict: empty rules")
    seen = set()
    for rule in source["rules"]:
        if not isinstance(rule, dict) or rule.get("operation") not in OPERATIONS:
            raise ValueError("Unsupported operation")
        if not isinstance(rule.get("id"), str) or rule["id"] in seen:
            raise ValueError("Invalid or duplicate rule id")
        if strict and (
            rule["id"].partition(":")[0] == "test_only" or rule.get("test_only") is True
        ):
            raise ValueError("strict: test-only rule")
        seen.add(rule["id"])
    encoded = json.dumps(source, allow_nan=False)
    _validate(encoded, "source_mapping.schema.json")
    return json.loads(encoded)


def _pointer(path):
    if path.startswith("/"):
        return path
    return "/" + "/".join(path.removeprefix("$.").split("."))


def _json_values(root, path):
    """Expand array wildcards in order, with concrete JSON Pointer locations."""
    nodes = [("", root)]
    for token in _pointer(path)[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        next_nodes = []
        for parent, obj in nodes:
            if isinstance(obj, list) and key == "*":
                next_nodes.extend((f"{parent}/{i}", v) for i, v in enumerate(obj))
                continue
            value = ABSENT
            if isinstance(obj, dict):
                value = obj.get(key, ABSENT)
            elif (
                isinstance(obj, list) and key.isascii() and key.isdecimal() and int(key) < len(obj)
            ):
                value = obj[int(key)]
            next_nodes.append((parent + "/" + token, value))
        nodes = next_nodes
    return nodes


def _dom_groups(root, match, scope):
    tree = root.getroottree()
    for node in root.iter(match["tag"]):
        path = tree.getpath(node)
        parent = node.getparent()
        parent_path = tree.getpath(parent) if parent is not None else ""
        within = scope["within"]
        if within not in ("document", "self", "same_parent", "same_row", "same_column"):
            ancestor = within.removeprefix("same_")
            if not any(
                p.tag == ancestor or tree.getpath(p) == within for p in node.iterancestors()
            ):
                continue
        if match.get("path", path) != path or scope.get("parent_path", parent_path) != parent_path:
            continue
        if any(node.get(k) != v for k, v in match.get("attributes", {}).items()):
            continue
        text = node.text_content()
        if "text_exact" in match and match["text_exact"] != text:
            continue
        mode = scope["value"]
        if mode == "corresponding_dd":
            if node.tag != "dt" or parent is None or parent.tag != "dl":
                continue
            values = []
            for other in node.itersiblings(tag="*"):
                if other.tag != "dd":
                    break
                values.append((tree.getpath(other), other.text_content()))
            yield [(path, text)], values
        elif mode == "attribute":
            attr = match["attribute"]
            yield [], [(path + "/@" + attr, node.get(attr, ABSENT))]
        elif mode in ("same_row", "same_column"):
            table = next(node.iterancestors("table"), None)
            if table is None or parent.tag != "tr" or node.tag not in ("td", "th"):
                yield [(path, text)], []
                continue
            rows = [r for r in table.iter("tr") if next(r.iterancestors("table")) is table]
            cells = [[c for c in r if c.tag in ("td", "th")] for r in rows]
            col = cells[rows.index(parent)].index(node)
            if mode == "same_row":
                peers = cells[rows.index(parent)]
            elif any(
                c.get("rowspan", "1") != "1" or c.get("colspan", "1") != "1"
                for row in cells
                for c in row
            ):
                peers = []
            else:
                peers = [row[col] for row in cells if col < len(row)]
            yield [(path, text)], [(tree.getpath(c), c.text_content()) for c in peers if c != node]
        elif mode == "self":
            yield [], [(path, text)]
        else:
            raise ValueError("Unsupported DOM scope")


def _groups(data, rule):
    match, scope = rule["match"], rule["scope"]
    kind = match["kind"]
    if kind == "dom":
        yield from _dom_groups(data, match, scope)
        return
    if scope["value"] not in ("self", "same_object", "same_row"):
        raise ValueError("Unsupported source scope")
    if kind == "json":
        for path, value in _json_values(data, match["path"]):
            parent = path.rpartition("/")[0]
            if "parent_path" in scope and parent != _pointer(scope["parent_path"]):
                continue
            if "object_type" in match:
                obj = _json_values(data, parent)[0][1] if parent else data
                if not isinstance(obj, dict) or obj.get("@type") != match["object_type"]:
                    continue
            yield [], [(path, value)]
    elif kind == "csv":
        col = match["column"]
        for i, row in enumerate(data):
            yield [], [(f"/{i}/{col}", row.get(col, ABSENT))]
    elif kind == "url":
        param = match["parameter"]
        hits = [(f"/{i}/{param}", v) for i, (k, v) in enumerate(data) if k == param]
        for hit in hits or [(f"/{param}", ABSENT)]:
            yield [], [hit]


def _decode(kind, data):
    if kind == "dom":
        return html.fromstring(data, parser=html.HTMLParser(no_network=True))
    if kind == "csv":
        if isinstance(data, str):
            reader = csv.DictReader(io.StringIO(data, newline=""), restval=ABSENT)
            if len(set(reader.fieldnames or [])) != len(reader.fieldnames or []):
                raise ValueError("Duplicate CSV headers")
            return list(reader)
        return data
    if kind == "url":
        return parse_qsl(urlsplit(data).query, keep_blank_values=True)
    if kind == "json":
        return json.loads(data) if isinstance(data, (str, bytes)) else data
    raise ValueError("Unknown document type")


def _key(value):
    return type(value) in (str, int) and value != ""


def _same(a, b):
    return type(a) is type(b) and a == b


def _observe(row, doc, rule, path, value, field):
    index = len(row["evidence"])
    ev = dict(
        evidence_id=f"e{index}",
        document_id=doc["document_id"],
        rule_id=rule["id"],
        source_field_id=field,
        locator=dict(
            kind=rule["match"]["kind"],
            path=path,
            parent_ref=path.rpartition("/")[0],
            occurrence_index=index,
            structure_ref=None,
        ),
        presence="absent",
    )
    if value is not ABSENT:
        notation = "ordinary"
        if isinstance(value, str):
            if not value or value.isspace():
                notation = "blank"
            elif value in ("-", "–", "N/A", "Not available"):
                notation = "missing_symbol"
        ev.update(
            presence="present", raw_type=TYPES[type(value)], raw_value=value, notation=notation
        )
    row["evidence"].append(ev)
    return ev["evidence_id"]


def _link(row, rule, refs, target, reason=None):
    rel = dict(
        relation_id=f"r{len(row['relations'])}",
        from_ref=refs[0],
        to_ref=target,
        relation_type=rule["target"]["kind"],
        evidence_refs=refs,
        status="linked",
    )
    if reason:
        rel.update(status="held", hold_id=f"h{len(row['holds'])}")
        hold = dict(
            hold_id=rel["hold_id"],
            target_ref=rel["relation_id"],
            scope=rule["id"],
            reason=reason,
            evidence_refs=refs,
        )
        if len(refs) > 1 and reason in ("ambiguous", "key_conflict"):
            hold["conflict_refs"] = refs[1:] if reason == "ambiguous" and len(refs) > 2 else refs
        row["holds"].append(hold)
    row["relations"].append(rel)


def _apply(row, doc, data, rule, labels, values, items):
    op = rule["operation"]
    constraints = rule.get("constraints", {})
    target = rule["target"]["context"]
    listing = row["listing"]
    lid = listing["listing_id"]
    fields = rule["source_field_ids"]
    refs = [
        _observe(row, doc, rule, path, val, fields[min(i, len(fields) - 1)])
        for i, (path, val) in enumerate(labels + values)
    ]
    if op == "preserve_only":
        return
    value = values[0][1] if values else ABSENT
    company_name = target == "party_context" and rule["target"]["kind"] == "company_name"
    if company_name and value is ABSENT:
        # Optional company translations must not block the product's sale.
        return
    reason = None
    if not values or value is ABSENT:
        reason = "missing"
    elif len(values) > 1 and rule["scope"]["value"] == "corresponding_dd":
        reason = "ambiguous"
    elif "raw_type" in constraints and any(
        TYPES.get(type(v)) != constraints["raw_type"] for _, v in values
    ):
        reason = "type_mismatch"
    if op == "link_by_key":
        if doc["document_type"] != "json":
            raise ValueError("key_paths require a JSON document")
        keys = []
        for path in constraints["key_paths"]:
            hits = _json_values(data, path)
            if "*" in _pointer(path).split("/"):
                hits = [
                    (p, v)
                    for p, v in hits
                    if p.rpartition("/")[0] == values[0][0].rpartition("/")[0]
                ]
            if len(hits) != 1:
                reason = "key_conflict"
            for p, v in hits:
                if not any(p == original for original, _ in values):
                    refs.append(
                        _observe(row, doc, rule, p, v, fields[min(len(keys) + 1, len(fields) - 1)])
                    )
                keys.append((p, v))
        if not keys or any(not _key(v) or not _same(v, keys[0][1]) for _, v in keys):
            reason = "key_conflict"
        elif (target in ("listing", "listing_items") or len(keys) == 1) and not _same(
            value, keys[0][1]
        ):
            reason = "key_conflict"
        if (
            constraints.get("same_parent")
            and len({p.rpartition("/")[0] for p, _ in keys + values}) > 1
        ):
            reason = "key_conflict"
    if target in ("listing", "listing_items") and not _key(value):
        reason = "missing_key"
    if target == "listing_items" and not constraints.get("registered_only"):
        reason = "registration_unconfirmed"
    if reason:
        _link(row, rule, refs, lid, reason)
        return
    if target == "listing":
        listing["evidence_refs"].extend(refs)
        if "source_listing_key" not in listing:
            listing["source_listing_key"] = value
        elif not _same(listing["source_listing_key"], value):
            raise ValueError("Conflicting listing keys")
    elif target == "listing_items":
        if value not in items:
            item = dict(
                listing_item_id=f"{lid}:item:{json.dumps(value)}",
                listing_id=lid,
                source_item_key=value,
                product_id=None,
                registration_refs=[],
            )
            items[value] = item
            row[target].append(item)
        items[value]["registration_refs"].extend(refs)
        _link(row, rule, refs, items[value]["listing_item_id"])
    elif target == "relations":
        _link(row, rule, refs, lid)
    elif target != "evidence":
        context = dict(
            context_id="c" + refs[0], scope_ref=lid, kind=rule["target"]["kind"], evidence_refs=refs
        )
        if target == "commercial_context":
            context["pre_quote_recommendation_allowed"] = False
        elif target == "structure_context":
            context["order"] = len(row[target])
        elif target == "spec_context":
            context["assignment_status"] = "unclassified"
        elif company_name:
            context["name_refs"] = refs
        row[target].append(context)
        _link(row, rule, refs, context["context_id"])


def parse_l1(mapping, documents, *, listing_id, strict=False):
    """Each document supplies document_id, l0_ref, document_type and data.

    Use dom/json/csv/url as document_type. Map a source key to listing.
    JSON paths are pointers or dotted keys. DOM paths are exact lxml paths.
    """
    config = load_mapping(mapping, strict=strict)
    if not isinstance(listing_id, str) or not listing_id:
        raise ValueError("listing_id required")
    row = dict(
        schema_version="1.0",
        source=dict(source_id=config["source_id"], mapping_version=config["version"]),
        listing=dict(listing_id=listing_id, evidence_refs=[]),
        documents=[],
        listing_items=[],
        evidence=[],
        relations=[],
        holds=[],
        product_context=[],
        structure_context=[],
        spec_context=[],
        option_context=[],
        party_context=[],
        commercial_context=[],
    )
    seen, items = set(), {}
    for source in documents:
        doc = {
            k: source[k]
            for k in ("document_id", "l0_ref", "document_type", "url", "language", "collected_at")
            if k in source
        }
        if not {"document_id", "l0_ref", "document_type"} <= doc.keys() or not all(
            isinstance(v, str) and v for v in doc.values()
        ):
            raise ValueError("Invalid document metadata")
        if doc["document_id"] in seen:
            raise ValueError("Duplicate document_id")
        seen.add(doc["document_id"])
        row["documents"].append(doc)
        kind = doc["document_type"]
        data = _decode(kind, source["data"])
        detail = doc["document_id"].startswith("detail-frame-")
        for rule in config["rules"]:
            if rule["match"]["kind"] != kind or detail != (rule["id"] == "detail_frame_html"):
                continue
            for labels, values in _groups(data, rule):
                _apply(row, doc, data, rule, labels, values, items)
    if "source_listing_key" not in row["listing"]:
        raise ValueError("No verified listing key")
    json.dumps(row, allow_nan=False)
    return row


MAPPINGS = SCHEMAS.parent / "mappings"
FIXTURES = SCHEMAS.parent / "fixtures" / "l1"


def _sample_json(name, path, target, op="copy_raw"):
    return dict(
        id="test_only:" + name,
        source_field_ids=[name],
        match=dict(kind="json", path=path),
        scope=dict(within="document", value="self"),
        operation=op,
        target=dict(context=target, kind=name),
        on_ambiguous="held",
    )


def _sample_dom(name, tag, target, *, attr=None, attributes=None, label=None):
    rule = _sample_json(name, "/", target, "map_exact")
    rule["match"] = dict(kind="dom", tag=tag, attributes=attributes or {})
    if label is not None:
        rule["match"]["text_exact"] = label
        rule["scope"] = dict(within="same_dl", value="corresponding_dd")
    elif attr:
        rule["match"]["attribute"] = attr
        rule["scope"]["value"] = "attribute"
    return rule


# These rules are scoped to the bundled synthetic samples only.
_SAMPLE_RULES = {
    "devicemart": [
        _sample_json("goods", "/goodsNo", "listing"),
        _sample_json("label", "/options/*/label", "option_context"),
    ],
    "komachine": [
        _sample_json("product", "/product/id", "listing"),
        _sample_json("query", "/query/id", "evidence", "preserve_only"),
        _sample_json("stock", "/product/stockNo/*", "product_context"),
    ],
    "ssangyongtms": [
        _sample_json("page", "/productNo", "listing"),
        _sample_json("sku", "/hasVariant/*/sku", "option_context"),
        _sample_json("color", "/hasVariant/*/color", "option_context"),
    ],
    "daara": [
        _sample_dom("hidden", "input", "listing", attr="value", attributes={"name": "no"}),
        _sample_dom("number", "dt", "listing", label="제품 번호"),
        _sample_dom("model", "dt", "product_context", label="모델명"),
    ],
    "gobizkorea": [
        _sample_json("code", "/data/gdsCd", "listing"),
        _sample_json("id", "/data/gdsId", "evidence", "preserve_only"),
        _sample_json("model", "/data/mdlNm", "product_context"),
    ],
    "tradekorea": [
        _sample_dom(
            "key", "span", "listing", attr="data-value", attributes={"data-type": "productno"}
        ),
        _sample_dom("inputs", "input", "evidence", attr="value", attributes={"name": "productno"}),
        _sample_dom("part", "dt", "product_context", label="Part #"),
        _sample_dom("sku", "dd", "evidence", attr="data-of-spec-sku"),
    ],
}


def _run_validated(config, mapping, fixture, strict):
    source = config["source_id"]
    if not config["rules"]:
        if (
            strict
            or source not in _SAMPLE_RULES
            or fixture.resolve() != (FIXTURES / f"{source}_sample.json").resolve()
            or mapping.resolve() != (MAPPINGS / f"{source}.yaml").resolve()
        ):
            raise ValueError("No rules for this input")
        config = dict(config, rules=_SAMPLE_RULES[source])
    sample = json.loads(fixture.read_text(encoding="utf-8-sig"))
    if not isinstance(sample, dict) or set(sample) != {"listing_id", "documents"}:
        raise ValueError("Expected listing_id and documents")
    if not isinstance(sample["listing_id"], str) or not sample["listing_id"].startswith(
        source + ":"
    ):
        raise ValueError("Fixture source mismatch")
    row = parse_l1(config, strict=strict, **sample)
    _validate(json.dumps(row, allow_nan=False), "l1_schema.json")
    return row


def run_fixture(mapping, fixture, *, strict=False):
    config = load_mapping(mapping, strict=strict)
    return _run_validated(config, Path(mapping), Path(fixture), strict)


def run_batch(mappings=MAPPINGS, fixtures=FIXTURES, *, strict=False):
    paths = sorted(Path(fixtures).glob("*.json"))
    if not paths:
        raise ValueError("No JSON fixtures")
    # Reject the entire batch before parsing any document if a mapping fails.
    jobs = []
    for path in paths:
        mapping = Path(mappings) / (path.stem.removesuffix("_sample") + ".yaml")
        try:
            config = load_mapping(mapping, strict=strict)
        except ValueError as exc:
            raise ValueError(f"{mapping.name}: {exc}") from exc
        jobs.append((config, mapping, path))
    rows = []
    for config, mapping, path in jobs:
        try:
            rows.append(_run_validated(config, mapping, path, strict))
        except ValueError as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
    return rows


def main(argv=None):
    cli = argparse.ArgumentParser(description="Validate and emit L1 JSON to stdout")
    cli.add_argument("--strict", action="store_true", help="Reject empty rules and test_only: IDs")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--batch", action="store_true", help="Emit an array (default)")
    mode.add_argument("--fixture", type=Path)
    cli.add_argument("--mapping", type=Path)
    cli.add_argument("--mappings-dir", type=Path, default=MAPPINGS)
    cli.add_argument("--fixtures-dir", type=Path, default=FIXTURES)
    args = cli.parse_args(argv)
    if args.mapping and not args.fixture:
        cli.error("--mapping requires --fixture")
    try:
        if args.fixture:
            source = args.fixture.stem.removesuffix("_sample")
            mapping = args.mapping or args.mappings_dir / (source + ".yaml")
            output = run_fixture(mapping, args.fixture, strict=args.strict)
        else:
            output = run_batch(args.mappings_dir, args.fixtures_dir, strict=args.strict)
        print(json.dumps(output, allow_nan=False))
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
