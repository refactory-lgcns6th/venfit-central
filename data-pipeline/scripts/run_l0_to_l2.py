"""Read-only reproduction of the seven-source L0 -> L1 -> L2 sample."""

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from lxml import html

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.dry_run import bind
from l2.engine import Engine, _body, _visible
from parsers.l1_parser import load_mapping, parse_l1

BASE = Path(__file__).resolve().parents[1]

CONTEXT = {
    "offer_state_raw",
    "offer_seller_ref",
    "registered_combinations",
    "listing_item",
    "form_goods",
    "description_html",
    "title_raw",
    "goods_name",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_original(root, files, ref):
    h = ref["SHA256"]
    require(re.fullmatch("[0-9a-f]{64}", h), "invalid SHA256")
    path = files[h]["경로"]
    require(re.fullmatch("objects/" + h[:2] + "/" + h + r"\.(?:html|json|bin)", path), path)
    raw = (root / path).read_bytes()
    require(digest(raw) == h, "hash mismatch: " + path)
    try:
        return path, raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return path, raw.decode("cp949")


def originals(root, links, files, key):
    category = "gobiz_detail" if key.startswith("Gobiz") else "page"
    for i, ref in enumerate(links[key]):
        if ref["분류"] != category:
            continue
        path, text = read_original(root, files, ref)
        yield i, ref, path, text


DETAIL_KINDS = {"frame", "detail"}


def detail_refs(primary, references, files):
    versions = {}
    for ref in references:
        h = ref["SHA256"]
        if (
            ref["분류"] in DETAIL_KINDS
            and ref["상품"] == primary["상품"]
            and ref.get("상위 해시") == primary["SHA256"]
            and h != primary["SHA256"]
            and ref.get("상태") == "확보"
            and h in files
            and ref["URL"].strip()
            and files[h]["경로"].endswith(".html")
        ):
            url = ref["URL"]
            stamp = ref.get("관측 시각", "")
            if url not in versions or stamp > versions[url][0]:
                versions[url] = stamp, {h: ref}
            elif stamp == versions[url][0]:
                versions[url][1][h] = ref
    by_hash = {}
    for _, (_, refs) in sorted(versions.items()):
        if len(refs) == 1:
            (h,) = refs
            by_hash.setdefault(h, refs[h])
    return [by_hash[h] for h in sorted(by_hash)]


def documents(root, links, files, k, m, *, details=()):
    for i, r, path, s in originals(root, links, files, k):

        def doc(kind, data, suffix, *, i=i, path=path, r=r):
            return dict(
                document_id=str(i) + "-" + suffix,
                document_type=kind,
                l0_ref=path + "#" + suffix,
                url=r["URL"],
                data=data,
            )

        if m == "komachine":
            tree = html.fromstring(s)
            for j, v in enumerate(tree.xpath('//script[@id="__NEXT_DATA__"]/text()')):
                yield doc("json", json.loads(v), "next-" + str(j))
        elif m == "gobizkorea":
            yield doc("json", json.loads(s), "detail")
        else:
            yield doc("dom", s, "page")
            if m == "daedanhae":
                yield doc("url", r["URL"], "url")
            if m == "devicemart":
                for j, v in enumerate(re.finditer(r"\bvar\s+gl_option_n0\s*=\s*", s)):
                    val, _ = json.JSONDecoder().raw_decode(s[v.end() :])
                    if isinstance(val, list):
                        yield doc("json", val, "gl_option_n0-" + str(j))
            if m == "ssangyongtms":
                for j, v in enumerate(
                    html.fromstring(s).xpath('//script[@type="application/ld+json"]/text()')
                ):
                    if "hasVariant" in v:
                        obj = json.loads(v)
                        if isinstance(obj, dict) and "hasVariant" in obj:
                            yield doc("json", obj, "variants-" + str(j))
                data = {}
                for name in ["option_value_mapper", "option_stock_data"]:
                    matches = list(
                        re.finditer(r"\bvar\s+" + name + r"\s*=\s*'((?:\\.|[^'\\])*)'", s)
                    )
                    if len(matches) > 1:
                        raise ValueError("multiple option scripts")
                    if matches:
                        val = matches[0].group(1)
                        if val:
                            obj = json.loads(json.loads('"' + val.replace("\\'", "'") + '"'))
                            if isinstance(obj, dict):
                                data[name] = obj
                if data:
                    yield doc("json", data, "option_variables")
    for ref in details:
        path, text = read_original(root, files, ref)
        require(not ref.get("통합경로") or ref["통합경로"] == path, "detail path mismatch")
        if text.strip():
            yield dict(
                document_id="detail-frame-" + ref["SHA256"],
                document_type="json",
                l0_ref=path + "#detail-frame",
                url=ref["URL"],
                data={"html": text},
            )


def evaluate(key, mapping, docs, stats, result):
    require(docs, "no documents")
    row = parse_l1(mapping, docs, listing_id=key, strict=True)
    revision = digest(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode())
    engine = Engine(row, revision)
    batch = bind(engine)
    counts = stats["counts"]
    counts.update(["n", "L1"])
    batch.count_input(counts)
    sales = []
    for binding in batch.bindings:
        sales.append(binding.sale)
        for role, ref in binding.context:
            require(ref.input_ref == engine.scope, "wrong context")
            if ref.kind == "evidence":
                engine.raw(ref)
            if role in CONTEXT:
                counts["ctx_" + role] += 1
    if key in ("daara:1003160", "daara:1534918", "daara:1665538"):
        require(engine.owner == key.split(":")[1], "owner mismatch")
    if not sales:
        return [batch.unsupported_reason, len(batch.holds)]
    counts["offer"] += sum(s.offer is not None for s in sales)
    counts["registered"] += sum(s.registered is not None for s in sales)
    stats["rules"].update(engine.ev[s.code.key]["rule_id"] for s in sales)
    out = engine.run(sales)
    require(out.decisions, "no decisions")
    for item in out.new_items:
        d = item.decision
        data = json.loads(d.decision_result)
        require(not d.inherited_hold_refs and not d.conflict_refs, "unsafe confirmation")
        require(data["description_evidence"] and not data["offers"], "missing description")
        citations = []
        for cit in data["description_evidence"]:
            ref = engine.refs[cit["evidence_id"]]
            require(ref in d.evidence_refs, "missing citation")
            (node,) = _body(engine.raw(ref)).getroottree().xpath(cit["xpath"])
            require(_visible(node)[:180] == cit["excerpt"], "wrong excerpt")
            citations.append([ref.key, cit["xpath"]])
        require(key not in result["new_items"], "unexpected second new item")
        result["new_items"][key] = dict(
            id=d.listing_item_id,
            revision=engine.scope.revision,
            code=data["code"],
            citations=citations,
        )
    for d in out.decisions:
        require(
            d.pre_quote_recommendation_allowed is False and d.input_ref == engine.scope,
            "scope or recommendation flag",
        )
        require(not d.inherited_hold_refs or d.status == "held", "lost hold")
        require(
            d.status != "confirmed"
            or d.reason_code in ("existing_item_matched", "sales_model_confirmed"),
            "unexpected confirmation",
        )
        counts[d.status] += 1
        stats["reasons"][d.reason_code] += 1
    return [[d.status, d.reason_code] for d in out.decisions]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--index", type=Path, default=BASE / "tmp/profile_01a29c6c")
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--smoke", action="store_true")
    args = cli.parse_args()
    require(not args.output.exists(), "use a new output filename")
    baseline = (BASE / "validation/baseline.json").read_bytes()
    expected = json.loads(baseline)
    indexes = {}
    for name, checksum in expected["index_sha256"].items():
        data = (args.index / (name + ".json")).read_bytes()
        require(digest(data) == checksum, "index changed: " + name)
        indexes[name] = json.loads(data)
    products, links, files = (indexes[n] for n in ("products", "short", "files"))
    require(
        products.keys() == links.keys() and len(products) == expected["totals"]["n"],
        "wrong product keys",
    )
    groups = {m: [] for m in expected["sources"]}
    for key in sorted(products):
        groups[key.split(":")[0].lower()].append(key)
    maps = {m: load_mapping(BASE / "mappings" / (m + ".yaml"), strict=True) for m in groups}
    result = dict(
        smoke=args.smoke,
        baseline_sha256=digest(baseline),
        sources={},
        new_items={},
        checks={},
        errors=[],
    )
    watched = set(expected["checks"]) | set(expected["new_items"])
    with ThreadPoolExecutor(max_workers=12) as pool:
        for m, keys in groups.items():
            if args.smoke:
                keys = sorted({keys[0]} | (set(keys) & watched))
            stats = result["sources"][m] = dict(
                counts=Counter(), reasons=Counter(), rules=Counter()
            )
            for start in range(0, len(keys), 24):
                jobs = {
                    k: pool.submit(list, documents(args.root, links, files, k, m))
                    for k in keys[start : start + 24]
                }
                for key, job in jobs.items():
                    try:
                        check = evaluate(key, maps[m], job.result(), stats, result)
                        if key in expected["checks"]:
                            result["checks"][key] = check
                    except Exception as exc:
                        result["errors"].append([key, type(exc).__name__, str(exc)[:200]])
                        if len(result["errors"]) >= 3:
                            break
                if result["errors"]:
                    break
            print(m, dict(stats["counts"]), result["errors"][:1], flush=True)
            if result["errors"]:
                break
    totals = Counter()
    for stats in result["sources"].values():
        totals.update(stats["counts"])
    totals["errors"] = len(result["errors"])
    totals["decisions"] = sum(totals[n] for n in ("confirmed", "held", "excluded"))
    result["totals"] = {k: totals[k] for k in expected["totals"]}
    fields = ["checks", "new_items"] if args.smoke else ["checks", "new_items", "totals", "sources"]
    # Compare plain dictionaries, including missing zero-valued fields.
    result = json.loads(json.dumps(result))
    result["differences"] = [k for k in fields if result[k] != expected[k]]
    result["passed"] = not result["errors"] and not result["differences"]
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(result["totals"], result["differences"], flush=True)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
