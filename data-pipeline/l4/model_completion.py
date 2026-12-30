"""Complete confirmed sales from one-to-one stock lists and HTML model rows."""

import json
import re
from collections import Counter

from l4 import table_extractor as te
from l4.v2 import DEV, digest, pack, require
from pipeline import unified


def _mapping(grid, stock, counts):
    # The whole body must account for the stock list, including the first and last rows.
    hits = [(i, x) for (i, j), x in sorted(grid.items()) if j == 1 and te.key(x.raw_text) in stock]
    if len(hits) != len(stock) or {te.key(x.raw_text) for i, x in hits} != stock.keys():
        return
    start = hits[0][0]
    axis = grid.get((start - 1, 1))
    if not axis or not (
        te.MODEL.fullmatch(axis.raw_text.strip())
        or te.key(axis.raw_text) in {"SIZE", "TYPE", "FORMAT", "규격", "형식"}
    ):
        return
    if (
        max(i for i, j in grid) != start + len(stock) - 1
        or any(x.rowspan != 1 or x.colspan != 1 for i, x in hits)
        or any(
            j > 1 and (te.key(x.raw_text) in stock or te.MODEL.fullmatch(x.raw_text.strip()))
            for (i, j), x in grid.items()
        )
    ):
        return
    specs = []
    for j in range(2, max(j for i, j in grid) + 1):
        path = list(dict.fromkeys(grid[i, j] for i in range(1, start) if (i, j) in grid))
        labels = [
            x.raw_text.strip()
            for x in path
            if not re.fullmatch(r"Unit\s*:\s*mm", x.raw_text.strip(), re.I)
        ]
        if not labels or any(
            te.commercial(n)
            or te.EXCLUDE.search(n)
            or unified.recall.UNSAFE.search(n)
            or re.search(
                r"price|packing|shipping|quantity per|order no|code|가격|포장|주문", n, re.I
            )
            for n in labels
        ):
            continue
        specs.append(
            dict(index=j, spec_name=" / ".join(labels), header_unit="", is_valid_spec=True)
        )
    labels = [unified.recall.final_label(x["spec_name"]) for x in specs]
    frequency = Counter(labels)
    unique = [x for x, label in zip(specs, labels, strict=False) if frequency[label] == 1]
    if len(unique) != len(specs):
        counts["ambiguous_headers"] += len(specs) - len(unique)
    if unique:
        return hits, unique


def _prefix(items, stock, sources):
    """Only extend an exact confirmed prefix of one numbered stockNo list."""
    if len(items) < 2 or len(items) >= len(stock):
        return {}
    paths = {}
    for key, loc in stock.items():
        entry = sources[loc]
        if not re.fullmatch(r"[A-Z0-9]+(?:[ ./-][A-Z0-9]+)*", entry["text"], re.I):
            return {}
        paths[entry["locator"].get("path")] = key
    ordered = [paths.get(f"/props/pageProps/product/stockNo/{i}") for i in range(len(stock))]
    if (
        None in ordered
        or len({sources[loc]["locator"].get("document") for loc in stock.values()}) != 1
    ):
        return {}
    for item, key in zip(items, ordered, strict=False):
        entry = sources[stock[key]]
        proof = next((e for e in item["evidence"] if e["ref"] == item["evidence_ref"]), None)
        if (
            item["raw_model_name"] != entry["text"]
            or not proof
            or proof["excerpt"] != entry["text"]
            or json.loads(proof["locator"]).get("location") != entry["locator"]
        ):
            return {}

    # A listing can contain several product families. Each needs a confirmed anchor.
    def family(key):
        return re.sub(r"\d+(?:\.\d+)?", "#", key)

    known = {family(key) for key in ordered[: len(items)]}
    return {
        key: dict(confirmed_prefix=len(items))
        for key in ordered[len(items) :]
        if family(key) in known
    }


def complete_models(packet, sample, blocked=(), excluded_models=()):
    """Append only grounded items/specs in place. Report uncovered stock even with no confirmed sale."""
    sources, src = sample["sources"], sample["source"]
    entries = [(te.key(x["text"]), loc) for loc, x in sources.items() if x["kind"] == "stock_entry"]
    stock = dict(entries)
    items = packet["items"] if packet else []
    indexes = {
        te.key(x["raw_model_name"]): i for i, x in enumerate(items) if x["decision"] == "confirmed"
    }
    counts = Counter(
        missing_models=len(stock.keys() - indexes.keys()), added_items=0, added_specs=0
    )
    if not items or len(stock) < 2 or not sample["restored"] or sample["block"]:
        return counts
    require(
        all(
            src[k] == packet["source"][k]
            for k in ("mall", "listing_id", "url", "revision", "sha256")
        ),
        "model completion source mismatch",
    )
    if (
        len(stock) != len(entries)
        or len(indexes) != len(items)
        or not indexes.keys() <= stock.keys()
        or any(x["raw_configuration"] for x in items)
        or any(
            not re.search(r"\d", m)
            or not re.search(r"[A-Z]", m)
            or re.search(r"SERIES|OPTION|ACCESSORY|시리즈|옵션|별매", m)
            or unified.private(m)
            or unified.batch.CONTACT.search(sources[loc]["text"])
            for m, loc in entries
        )
    ):
        counts["ambiguous_stock"] += 1
        return counts
    names = {x["raw_item_name"] for x in items}
    localized = {x["text"] for x in sources.values() if x["kind"] == "localized_name"}
    title = next(
        (
            x
            for x in sources.values()
            if x["kind"] in ("localized_name", "title_raw", "goods_name") and x["text"] in names
        ),
        None,
    )
    if (
        not title
        or (len(names) != 1 and not names <= localized)
        or unified.private(title["text"])
        or unified.batch.CONTACT.search(title["text"])
    ):
        counts["ambiguous_title"] += 1
        return counts
    grids = te.source_tables(sources, counts)
    tables = []
    listed = {}
    for t, grid in grids.items():
        # Separate size families may occupy disjoint tables with different headings.
        subset = frozenset(
            te.key(x.raw_text)
            for (i, j), x in grid.items()
            if j == 1 and te.key(x.raw_text) in stock
        )
        if len(subset) >= 2 and (mapping := _mapping(grid, dict.fromkeys(subset), counts)):
            tables.append((t, grid, *mapping, subset))
        for (i, j), x in grid.items():
            if j != 1 or not te.MODEL.fullmatch(x.raw_text.strip()):
                continue
            cell = grid.get((i, 2))
            if cell and cell.col == 2 and cell.row == i:
                tokens = [te.key(w) for w in cell.raw_text.split()]
                if len(tokens) == len(stock) and set(tokens) == stock.keys():
                    listed = {
                        key: dict(
                            table=t,
                            row=i,
                            model_loc=cell.evidence_loc,
                            model=sources[cell.evidence_loc]["locator"],
                        )
                        for key in tokens
                    }
    groups = {part for *_, part in tables}
    if sum(map(len, groups)) != len(stock) or set().union(*groups) != stock.keys():
        tables = []
    if tables:
        anchors = {
            te.key(m.raw_text): dict(
                table=table,
                row=i,
                model_loc=m.evidence_loc,
                model=sources[m.evidence_loc]["locator"],
            )
            for table, _, hits, _, _ in reversed(tables)
            for i, m in hits
        }
    else:
        counts["unverified_model_rows"] += 1
        anchors = listed or _prefix(items, stock, sources)
        # Split or multilingual tables can confirm sales without a safe value-to-header mapping.
        cells = {
            te.key(x["text"]): x
            for x in sources.values()
            if x["kind"] == "td" and x.get("cell") and x["cell"][3:] == [1, 1]
        }
        if stock.keys() <= cells.keys():
            for key in stock:
                if key in anchors or key in indexes:
                    continue
                cell = cells[key]
                # Require confirmed sales in the same model column of this table.
                t, _, col, _, _ = cell["cell"]
                if (
                    sum(cells[m]["cell"][0] == t and cells[m]["cell"][2] == col for m in indexes)
                    >= 2
                ):
                    anchors[key] = dict(table=t, row=cell["cell"][1], model=cell["locator"])
    excluded = {te.key(m) for m in excluded_models}
    sha, revision = src["sha256"], src["revision"]
    for key, anchor in anchors.items():
        if key in indexes:
            continue
        if key in excluded:
            counts["excluded_model"] += 1
            continue
        loc = stock[key]
        entry = sources[loc]
        ref = f"stock.{loc}"
        locator = dict(
            revision=revision,
            sha256=sha,
            ref=ref,
            location=entry["locator"],
            stock_loc=loc,
            title=title["locator"],
            **anchor,
        )
        proof = dict(
            ref=ref,
            observation_id=ref,
            excerpt=entry["text"],
            locator=pack(locator),
            captured_at=sample["capture"][sha],
            s3_uri=DEV + revision + "/" + sha,
        )
        indexes[key] = len(items)
        items.append(
            dict(
                item_ref=digest([src["listing"], revision, ref]),
                decision="confirmed",
                raw_model_name=entry["text"],
                raw_item_name=title["text"],
                raw_configuration=None,
                evidence_ref=ref,
                evidence=[proof],
                suppliers=[],
                specs=[],
            )
        )
        counts["added_items"] += 1
        counts["missing_models"] -= 1
    if not tables:
        counts["prefix_items"] = sum(
            "confirmed_prefix" in anchor and key not in excluded for key, anchor in anchors.items()
        )
        return counts
    # Localized copies can disagree about a column. Keep only matching header paths.
    models = {key: sources[loc]["text"] for key, loc in stock.items()}

    def candidates():
        for table, grid, hits, specs, part in tables:
            shared = [
                x
                for x in specs
                if all(x in cols for _, _, _, cols, other in tables if part == other)
            ]
            if len(shared) != len(specs):
                counts["ambiguous_headers"] += 1
            axes = [dict(index=i, listing_item_id=te.key(x.raw_text)) for i, x in hits]
            mapping = dict(
                is_spec_table=True,
                orientation="models_in_rows",
                model_axis_mapping=axes,
                spec_axis_mapping=shared,
            )
            for x in te.extract(grid, mapping, models, counts):
                if x["item_id"] not in indexes:
                    continue
                x["item_id"] = indexes[x["item_id"]]
                if x["span"] != [1, 1] or not re.search(r"\d", x["raw_value"]):
                    counts["ambiguous_value"] += 1
                    continue
                # rpm in the denominator is a condition, not the measured speed.
                if re.fullmatch(r"HP(?:PER|/)\d+RPM", te.key(x["spec_name"])) and re.fullmatch(
                    te.l2.N, x["raw_value"].strip()
                ):
                    field = dict(raw_name=x["spec_name"], raw_value=x["raw_value"])
                    x.update(te.l2.normalize(field, quantity="number")["product_spec"] or {})
                yield dict(x, table=table, orientation="models_in_rows")

    result = unified.select(packet, sources, candidates(), counts, blocked)
    for x in result["accepted"]:
        unified.attach(
            packet, sample["capture"], "stock_spec." + x["evidence_loc"], dict(accepted=[x])
        )
        counts["added_specs"] += 1
    return counts
