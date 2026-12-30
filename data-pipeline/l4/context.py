"""Rebind a Phase 5-A handoff to immutable L1 and explicit Phase 3 edges."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256

from l2.attribution import media_links
from l2.dry_run import bind
from l2.engine import Engine, pack
from l2.records import require
from lxml import html
from media_l1.import_existing import store_sample

from scripts import run_l0_l2_packet as p5


@dataclass
class Context:
    packet: dict
    engine: Engine
    sales: dict
    links: list
    prompt: dict
    binding: str | None = None


def read_packets(lines):
    seen = set()
    for line in lines:
        p = json.loads(line)
        s = p["source"]
        require(
            p["schema_version"] == "phase5a-1.0"
            and p["normalization_version"] == p5.VERSION
            and p["l1_mode"] in ("stored", "reparse"),
            "packet version",
        )
        require(
            s["listing"] == s["mall"] + ":" + s["listing_id"] and s["listing"] not in seen,
            "listing identity or duplicate",
        )
        seen.add(s["listing"])
        yield p


def restore(listings, lines=None):
    """With no JSONL, generate the selected handoff in memory using Phase 5-A."""
    require(listings and len(set(listings)) == len(listings), "explicit unique listings")
    supplied = {p["source"]["listing"]: p for p in read_packets(lines)} if lines is not None else {}
    require(lines is None or supplied.keys() == set(listings), "listing selection")
    with closing(sqlite3.connect(p5.PHASE1.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        versions = []
        for key in listings:
            (v,) = db.execute(
                "SELECT listing,sha256,url,path,revision,l1 FROM versions WHERE listing=?", (key,)
            )
            versions.append(v)
    index = p5.index(p5.L0)
    links, sample = p5.media_inputs(versions, p5.CLASSIFICATION, p5.LEDGERS, p5.L0)
    with closing(sqlite3.connect(":memory:")) as media:
        if sample:
            refs = {r["ref"] for group in links.values() for r in group if r["state"] == "linked"}
            store_sample(media, sample | {"refs": {r: sample["refs"][r] for r in refs}})
        for v in versions:
            key = v["listing"]
            mode = supplied[key]["l1_mode"] if supplied else "reparse"
            row = p5.body(v, mode, p5.L0, index)
            require(pack(row) == pack(json.loads(v["l1"])), "stored L1 mismatch")
            original = p5.assemble(v, row, mode, links.get(key, []), sample, None)
            require(not original["processing"]["errors"], "incomplete media restoration")
            if supplied:
                require(pack(supplied[key]) == pack(original), "packet/source mismatch")
                packet = supplied[key]
            else:
                packet = next(read_packets([pack(original)]))
            edges = list(media_links(media, key)) if sample else []
            shared = (
                {u for u, edge in sample["edges"].items() if len(edge["products"]) > 1}
                if sample
                else set()
            )
            c = prepare(packet, row, edges, shared)
            c.binding = sha256(
                pack([packet, c.prompt, c.engine.scope.revision]).encode()
            ).hexdigest()
            yield c


def media_context(packet, engine, edges, shared, observations):
    src = packet["source"]
    units = {u["uid"]: u for u in packet["media_units"]}
    usable, context = [], []
    for link in edges:
        uid = link["observation"]["unit"]["id"]
        u = units.get(uid)
        if not u or link["ref"] not in u["refs"]:
            continue
        version = [
            v
            for v in link["candidates"]
            if v["listing"] == src["listing"]
            and v["document_revision"] == src["revision"]
            and v["url"] == src["url"]
            and v["sha256"] == src["sha256"]
            and v["input_revision"] == engine.scope.revision
        ]
        snap = packet["media_snapshot"]
        require(
            len(version) == 1
            and link["listing"] == src["listing"]
            and link["parent_sha256"] == src["sha256"]
            and link["sha256"] == u["hash"]
            and link["snapshot"] == snap["snapshot"]
            and link["analysis_version"] == snap["analysis_version"],
            "media scope mismatch",
        )
        usable.append(link)
    # Only model-bearing paths and paths of selected values need supplemental cells.
    paths = [
        (a["uid"], a["table"], a["path"])
        for a in packet["processing"]["unprocessed"]
        if a["reason"] == "ambiguous_cells" and "모델 자체 후보" in a["path"][-1]
    ]
    for o in observations:
        s = o["l1"]["source"]
        paths.extend((s["uid"], s["table"], path) for path in s.get("scope_candidates", []))
    for uid, tid, path in paths:
        matches = [link_row for link_row in usable if link_row["observation"]["unit"]["id"] == uid]
        if not matches:
            continue
        (table,) = [
            x["table"] for x in matches[0]["observation"]["tables"] if x["table"]["id"] == tid
        ]
        indices = {path[0], *(i for group in path[1:-1] for i in group)}
        require(all(1 <= i <= len(table["cells"]) for i in indices), "cell index")
        context.append(
            dict(
                uid=uid,
                table=tid,
                frame=table["frame"],
                page=units[uid]["page"],
                refs=sorted(link_row["ref"] for link_row in matches),
                shared=uid in shared,
                flags=path[-1],
                cells={str(i): table["cells"][i - 1][:6] for i in sorted(indices)},
            )
        )
    return usable, context


def prepare(packet, row, edges=(), shared=()):
    s = packet["source"]
    engine = Engine(row, s["revision"])
    require(engine.scope.listing_id == s["listing"] and row["holds"] == packet["holds"], "scope")
    batch = bind(engine)
    sales = {b.sale.code.key: b.sale for b in batch.bindings}
    evidence = {}
    for b in batch.bindings:
        for role, ref in b.context:
            if (
                ref.kind == "evidence"
                and ref.key not in engine.commercial
                and role != "description_html"
            ):
                value = engine.raw(ref)
                if type(value) in (str, int, bool) and len(str(value)) <= 300:
                    evidence[ref.key] = dict(
                        role=role, raw=value, path=engine.ev[ref.key]["locator"]["path"]
                    )
    obs = packet["observations"]
    names = {o["l2"]["name"] for o in obs if o["product_spec"]}
    selected = [o for o in obs if o["kind"] in ("model", "party") or o["l2"]["name"] in names]
    usable, media = media_context(packet, engine, edges, shared, selected)
    tasks, compact = [], {}
    for o in selected:
        oid, field = o["observation_id"], o["l1"]
        src = field["source"]
        loc = (
            dict(
                document_refs=[e["evidence_id"] for e in src["evidence"]],
                paths=[e["locator"]["path"] for e in src["evidence"]],
            )
            if o["origin"] == "body"
            else dict(
                uid=src["uid"],
                refs=src["refs"],
                table=src.get("table"),
                frame=src.get("frame"),
                cells={k: c["index"] + 1 for k, c in src.get("cells", {}).items()},
            )
        )
        compact[oid] = dict(
            origin=o["origin"],
            kind=o["kind"],
            locator=loc,
            raw={
                k: field[k]
                for k in ("raw_name", "raw_value", "unit", "condition", "uncertain")
                if k in field
            },
            normalized=o["l2"],
            reasons=o["l4_reasons"],
        )
    for cid in list(sales) or [None]:
        tasks.append(dict(target_type="sale", candidate_id=cid, observation_id=None))
        for oid, o in compact.items():
            if o["kind"] != "model":
                tasks.append(
                    dict(
                        target_type="supplier" if o["kind"] == "party" else "spec_assignment",
                        candidate_id=cid,
                        observation_id=oid,
                    )
                )
    prompt = dict(
        source={k: s[k] for k in ("listing", "revision", "sha256")},
        candidates=list(sales),
        no_candidate_reason=batch.unsupported_reason,
        evidence=evidence,
        observations=compact,
        media_context=media,
        shared_media=[
            dict(uid=u["uid"], refs=u["refs"]) for u in packet["media_units"] if u["uid"] in shared
        ],
        holds=packet["holds"],
        conflicts=[h.get("conflict_refs", []) for h in packet["holds"]],
        review=packet["l4"]["reasons"],
        tasks=tasks,
    )
    return Context(packet, engine, sales, usable, prompt)


def product_evidence(source, *, include_seller=False):
    """Read only the Product linked from this exact L0 page. Never follow a URL."""
    data = (p5.L0 / source["path"]).read_bytes()
    require(sha256(data).hexdigest() == source["sha256"], "changed original")
    root = html.fromstring(data.decode("utf-8-sig"))
    products = []
    for node in root.xpath('//script[@type="application/ld+json"]'):
        try:
            obj = json.loads(node.text or "")
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("@type") == "Product":
            products.append((node, obj))
    if len(products) != 1:
        return {}
    node, obj = products[0]
    offer, maker = obj.get("offers"), obj.get("manufacturer")
    if not isinstance(offer, dict) or not isinstance(maker, dict):
        return {}
    raw = {k: obj.get(k) for k in ("@type", "name", "model", "url")}
    raw["offers"] = {k: offer.get(k) for k in ("@type", "url")}
    raw["manufacturer"] = {k: maker.get(k) for k in ("@type", "name")}
    if include_seller and isinstance(offer.get("seller"), dict):
        raw["offers"]["seller"] = {k: offer["seller"].get(k) for k in ("@type", "name")}
    return {
        "product": dict(
            role="Product", path=node.getroottree().getpath(node), line=node.sourceline, raw=raw
        )
    }


def review_context(c):
    """Bind compact citations to the existing single-candidate tasks in this sample."""
    p = c.prompt
    require(len(c.sales) <= 1, "multiple candidates outside sample")
    p["review_version"] = "l4b"
    if not c.sales:
        # A frozen listing has no sale to which unrelated PDF cells could apply.
        if not p["observations"]:
            p["media_context"] = []
        return
    (cid,) = c.sales
    (parent,) = c.engine.run(list(c.sales.values())).decisions
    proof = json.loads(parent.decision_result).get("description_evidence")
    if proof:
        (eid,) = {q["evidence_id"] for q in proof}
        p["evidence"]["description"] = dict(
            role="description_html", path=c.engine.ev[eid]["locator"]["path"], raw=proof
        )
    if c.engine.scope.source_id == "daara":
        p["evidence"].update(product_evidence(c.packet["source"]))
    titles = [
        k
        for k, v in p["evidence"].items()
        if v["role"] in ("title_raw", "localized_name", "goods_name") and v["raw"]
    ]
    sale_refs = list(
        dict.fromkeys(
            [cid, *titles, *[k for k in ("product", "description") if k in p["evidence"]]]
        )
    )
    for task in p["tasks"]:
        oid = task["observation_id"]
        task["cite_if_supported"] = (
            sale_refs
            if not oid
            else [cid, oid]
            + (
                ["product"]
                if "product" in p["evidence"] and task["target_type"] == "supplier"
                else []
            )
        )


def document_context(c):
    """Compact input and a separate lossless locator index. Rebuilt before scoring."""
    from copy import deepcopy
    from dataclasses import replace

    from l2.engine import _body, _visible

    from . import llm

    s = c.packet["source"]
    require(
        c.binding
        == sha256(pack([c.packet, c.prompt, c.engine.scope.revision]).encode()).hexdigest()
        and c.engine.scope.listing_id == s["listing"] == s["mall"] + ":" + s["listing_id"]
        and all(c.prompt["source"][k] == s[k] for k in ("listing", "revision", "sha256")),
        "foreign input",
    )
    data = (p5.L0 / s["path"]).read_bytes()
    require(sha256(data).hexdigest() == s["sha256"], "changed original")
    scoped = replace(c, prompt=deepcopy(c.prompt))
    review_context(scoped)
    p = scoped.prompt
    ev, sources, loc, required = p["evidence"], {}, {}, []
    cid = next(iter(c.sales), None)

    def add(key, text, kind, **info):
        if not isinstance(text, str) or not text.strip():
            return
        require(key not in sources, "locator collision")
        sources[key] = text
        loc[key] = dict(kind=kind, **info)

    for k, e in ev.items():
        if k == cid or e["role"] in ("title_raw", "localized_name", "goods_name"):
            add(k, e["raw"], e["role"], path=e["path"])
            if k in sources:
                required.append(k)
    for o in c.packet["observations"]:
        f = o["l1"]
        if o["kind"] == "model":
            continue
        key = o["observation_id"]
        add(key, f.get("raw_value"), o["kind"], source=f["source"], name=f.get("raw_name"))
    product = (
        product_evidence(s, include_seller=True).get("product")
        if s["path"].endswith(".html")
        else None
    )
    if product and "product" in ev:
        obj = product["raw"]
        for k, value in (
            ("name", obj["name"]),
            ("url", obj["url"]),
            ("model", obj["model"]),
            ("offers.url", obj["offers"]["url"]),
            ("manufacturer.name", obj["manufacturer"]["name"]),
            ("offers.seller.name", obj["offers"].get("seller", {}).get("name")),
        ):
            key = "product:" + k
            add(key, value, "metadata", path=product["path"], field=k, line=product["line"])
            if key in sources and k != "offers.seller.name":
                required.append(key)
        # The product detail field is separate from the seller and recommendation sections.
        root = html.fromstring(data.decode("utf-8-sig"))
        blocks = root.xpath(
            '//main//div[@class="product-detail__section-body"]/div[@class="seo-text-hidden"]'
        )
        if len(blocks) == 1:
            (block,) = blocks
            for i, line in enumerate(block.text_content().splitlines(), 1):
                add(
                    "detail:" + str(i),
                    line.strip(),
                    "detail",
                    path=block.getroottree().getpath(block),
                    line=i,
                )
        maker = obj["manufacturer"]["name"]
        if maker and maker not in obj["name"]:
            for target in (obj["model"], maker):
                hits = [
                    k
                    for k, t in sources.items()
                    if loc[k]["kind"] == "detail" and target and target in t
                ]
                if hits:
                    required.append(
                        min(
                            hits,
                            key=lambda k: (
                                not all(x in sources[k] for x in (maker, obj["model"])),
                                len(sources[k]),
                            ),
                        )
                    )
        for n, row in enumerate(root.xpath("//main/section[1]//table//tr"), 1):
            cells = row.xpath("./th|./td")
            if len(cells) == 2 and cells[0].tag == "th":
                add(
                    "meta:" + str(n),
                    _visible(cells[1]),
                    "metadata",
                    name=_visible(cells[0]),
                    path=row.getroottree().getpath(cells[1]),
                )
    if s["path"].endswith(".json") and any(e["path"] == "/data/gdsNm" for e in ev.values()):
        fields = json.loads(data)["data"]
        require(
            fields["gdsCd"] == s["listing_id"] and fields["mdlNm"] == sources[cid], "foreign json"
        )
        for name in ("mkrNm", "brndNm", "entNm"):
            add("meta:" + name, fields.get(name), "metadata", path="/data/" + name)

    proof = ev.get("description", {}).get("raw", [])
    for eid, e in c.engine.ev.items():
        if e["rule_id"] != "description_html":
            continue
        root = _body(c.engine.raw(c.engine.refs[eid]))
        if root is None:
            continue

        def path(n):
            return n.getroottree().getpath(n)

        base = dict(path=e["locator"]["path"], evidence_id=eid)
        for i, n in enumerate(
            root.xpath(
                ".//*[self::p or self::li or self::h1 or self::h2 or self::h3 or self::dt or self::dd or self::div[not(*)]][not(ancestor::table)]"
            ),
            1,
        ):
            k = eid + ":p" + str(i)
            add(k, _visible(n), "paragraph", xpath=path(n), **base)
            if k in sources and any(
                x["xpath"] == path(n) and x["evidence_id"] == eid for x in proof
            ):
                required.append(k)
        for ti, t in enumerate(root.xpath(".//table"), 1):
            tid = eid + ":t" + str(ti)
            add(
                tid + ":caption",
                " ".join(t.xpath("./caption//text()")),
                "caption",
                xpath=path(t),
                **base,
            )
            for ri, row in enumerate(t.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr"), 1):
                for ci, cell in enumerate(row.xpath("./th|./td"), 1):
                    add(
                        f"{tid}:r{ri}:c{ci}",
                        _visible(cell),
                        "cell",
                        table=path(t),
                        row=ri,
                        col=ci,
                        tag=cell.tag,
                        span=[cell.get("rowspan", "1"), cell.get("colspan", "1")],
                        xpath=path(cell),
                        **base,
                    )
    observations = {
        o["observation_id"]: [
            o["l1"].get("raw_name"),
            o["l2"].get("role"),
            o["l2"]["reason"],
            o["l2"].get("spec_data"),
            o["l4_reasons"],
        ]
        for o in c.packet["observations"]
    }
    structure = {
        k: ([v["tag"], *v["span"]] if v["kind"] == "cell" else v.get("name"))
        for k, v in loc.items()
        if v.get("name") or v["kind"] == "cell" and (v["tag"] == "th" or v["span"] != ["1", "1"])
    }
    inp = dict(
        review_version=llm.D_VERSION,
        source=p["source"],
        candidate=cid,
        sales_refs=list(dict.fromkeys(required)),
        sources=sources,
        labels_or_cell_spans=structure,
        observations=observations,
        media=p["media_context"],
        holds=p["holds"],
        conflicts=p["conflicts"],
        review=p["review"],
        shared=p["shared_media"],
        no_candidate=p["no_candidate_reason"],
        truncated=False,
    )
    omitted = []
    while True:
        try:
            llm.request_body(inp)
            break
        except ValueError:
            key = next(
                (
                    k
                    for k in reversed(sources)
                    if k not in required and loc[k]["kind"] in ("paragraph", "detail", "cell")
                ),
                None,
            )
            require(key, "input_limit")
            omitted.append(key)
            sources.pop(key)
            structure.pop(key, None)
            inp["truncated"] = True
    return scoped, inp, loc, omitted
