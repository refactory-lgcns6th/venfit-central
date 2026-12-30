"""Recheck the two frozen journals offline. Run from the handover root with python -m scripts.recover_unit_disagreement."""

import json
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from l4 import v2_batch as batch
from l4.v2_batch import digest, pack, require
from scripts.build_v56_final_er_seed import er

from scripts import build_v56_final_er_seed as base

SQL = Path("outputs/v5.6_final_er_v2") / base.SQL.name
RESULT = Path("validation/v5.6_final_er_v2/final_er_v2_results.json")
PINS = {base.SQL: "cf4d9f61f56f2d7ebefb6c9c4b2a01c8bc5e9f356f5be4f630fe31b0c39158c4", **base.PINS}
TARGET = "komachine:47785"


def recover(d, sales):
    c, r = d["candidate"], d["review"]
    require(
        c["kind"] == "spec" and d["status"] == "held" and d["reason"] == "unit_disagreement",
        "not_candidate",
    )
    require((d["part"], c["parent"]) in sales, "unverified_parent")
    require(
        r["verdict"] == "confirm"
        and r["issues"] == []
        and r["unit"]["unit_status"] == "verified"
        and r["unit"]["expression_preserved"] is True,
        "unverified",
    )
    require(c["unit"]["canonical_unit"] == r["unit"]["verified_unit"], "unit_disagreement")
    require(c["unit"]["quantity_kind"] != r["unit"]["verified_quantity"], "not_numeric_error")
    return dict(d, status="confirmed", reason="confirmed", normalization=batch.specification(c, r))


def replay(name, expected, seen, held, stats):
    folder = Path("validation") / name
    m = batch.v.read(folder / "manifest.json")
    require(
        len(set(m["main"])) == len(m["main"]) == expected and not seen.intersection(m["main"]),
        "coverage",
    )
    seen.update(m["main"])
    if name == batch.NAME:
        require(
            m["contract"] == batch.contract(legacy=True)
            and er.digest(batch.INPUT) == m["hashes"][batch.INPUT.name],
            "frozen contract",
        )
    with patch.object(batch, "DIR", folder):
        ledger, done, journal = batch.state(m, False)
        holds = batch.review_holds()
    for listing in m["main"]:
        row = batch.process(m, listing, "main", ledger)
        stored = batch.fetch(journal.path, done[listing])
        require(row == {k: stored[k] for k in row}, "replay " + listing)
        batch.apply_holds(row, holds)
        sales = {
            (d["part"], d["candidate"]["id"]): d
            for d in row["decisions"]
            if d["candidate"]["kind"] == "sale" and d["status"] == "confirmed"
        }
        approved = []
        for d in row["decisions"]:
            if d["candidate"]["kind"] != "spec" or d["reason"] != "unit_disagreement":
                continue
            stats[name] += 1
            key = f"{listing}/{d['part']}.{d['candidate']['id']}"
            try:
                approved.append(recover(d, sales))
            except ValueError as exc:
                held[key] = str(exc)
        if approved:
            s = batch.fetch(batch.INPUT, m["refs"][listing])
            subset = dict(row, decisions=[*sales.values(), *approved])
            stats["quotes"] += batch.audit_row(s, subset)
            packet = batch.packet(m, s, subset)
            for d in approved:
                c = d["candidate"]
                ref = f"{d['part']}.{c['id']}"
                parent = sales[d["part"], c["parent"]]
                quote = next(x for x in d["grounding"] if x.get("field") == "raw_value")
                text = s["sources"][quote["loc"]]["text"]
                item = next(
                    i for i in packet["items"] if i["evidence_ref"] == f"{d['part']}.{c['parent']}"
                )
                spec = next(p for p in item["specs"] if p["evidence_ref"] == ref)
                require(
                    spec["product_spec"] == d["normalization"]["product_spec"], "packet mismatch"
                )
                yield dict(
                    key=listing + "/" + ref,
                    listing=listing,
                    worker=1,
                    line=stats[name],
                    packet=packet,
                    item=item,
                    spec=spec,
                    parent=batch.v.fields(parent["candidate"]),
                    quote=quote,
                    context=text[max(0, quote["start"] - 45) : quote["end"] + 35],
                    facts=d["grounding"],
                    citations=d["review_grounding"],
                    verified=d["review"]["unit"],
                    quantity=c["unit"]["quantity_kind"],
                    **spec["product_spec"],
                )
    require(
        ledger.seen == {a["hash"] for a in ledger.attempts if a["group"] == "main"},
        "request coverage",
    )
    stats[name + "_requests"] = len(ledger.seen)
    print(name, expected, stats[name], flush=True)


def scan():
    stats, seen, held, rows = Counter(), set(), {}, []
    with batch.offline():
        for name, n in ((batch.NAME, 2000), ("l4v2_full", 2273)):
            rows.extend(replay(name, n, seen, held, stats))
    stats["posts"] = len(seen)
    stats["candidates"] = stats[batch.NAME] + stats["l4v2_full"]
    stats["passed"] = len(rows)
    require(
        len(seen) == 4273 and len(held) + len(rows) == stats["candidates"] == 1487,
        "scan accounting",
    )
    print(stats, Counter(held.values()), flush=True)
    return rows, held, stats, seen


def merge(dbrows, rows, held, stats, seen):
    ids, existing = {}, []
    for r in dbrows:
        ident = (
            r["source_name"],
            r["source_listing_key"],
            r["raw_model_name"],
            r["raw_item_name"],
            r["raw_configuration"],
        )
        item = r["listing_item_id"]
        require(ids.setdefault(ident, item) == item, "ambiguous item")
        if r["product_spec_id"]:
            existing.append(
                dict(
                    worker=0,
                    line=r["product_spec_id"],
                    item_id=item,
                    listing=f"{ident[0]}:{ident[1]}",
                    spec_name=r["spec_name"],
                    spec_data=r["spec_data"],
                    key=f"0/{r['product_spec_id']}",
                )
            )
    posts = {r["listing"] for r in existing}
    require(
        len(ids) == 6018 and len(existing) == 3122 and len(posts) == 1049 and posts <= seen,
        "baseline",
    )
    for r in rows:
        src, i = r["packet"]["source"], r["item"]
        r["item_id"] = ids[
            src["mall"],
            src["listing_id"],
            i["raw_model_name"],
            i["raw_item_name"],
            i["raw_configuration"],
        ]
    kept, conflicts = base.merge(existing + rows)
    held.update(conflicts)
    new = {r["listing"] for r in kept}
    stats.update(
        dict(
            baseline_posts=len(posts),
            zero_posts=len(seen - posts),
            recovered=len(kept),
            affected=len(new),
            new_posts=len(new - posts),
            final_posts=len(posts | new),
            final_specs=len(existing) + len(kept),
        )
    )
    require(
        len(held) + len(kept) == stats["candidates"] and len({r["key"] for r in kept}) == len(kept),
        "merge accounting",
    )
    require(sum(r["listing"] == TARGET for r in kept) == 3, "regression")
    print(stats, conflicts, flush=True)
    return kept


def packets(kept, started):
    groups = defaultdict(dict)
    for r in kept:
        groups[r["listing"]][r["spec"]["evidence_ref"]] = r
    result = []
    with base.vision.m.PACKETS.open(encoding="utf8") as stream:
        for original in map(json.loads, stream):
            src = original["source"]
            listing = src["mall"] + ":" + src["listing_id"]
            if listing not in groups:
                continue
            items = {}
            for ref, r in groups.pop(listing).items():
                i = r["item"]
                (anchor,) = (a for a in original["items"] if a["item_ref"] == i["item_ref"])
                require(
                    src == r["packet"]["source"]
                    and all(
                        anchor[k] == i[k]
                        for k in (
                            "decision",
                            "raw_model_name",
                            "raw_item_name",
                            "raw_configuration",
                            "evidence_ref",
                        )
                    ),
                    "source/parent drift " + listing,
                )
                if i["item_ref"] not in items:
                    (proof,) = (e for e in anchor["evidence"] if e["ref"] == anchor["evidence_ref"])
                    items[i["item_ref"]] = dict(anchor, evidence=[proof], specs=[], suppliers=[])
                item = items[i["item_ref"]]
                (evidence,) = (e for e in i["evidence"] if e["ref"] == ref)
                item["specs"].append(r["spec"])
                item["evidence"].append(evidence)
            result.append(dict(original, items=list(items.values())))
    require(not groups, "missing parent packet")
    key = digest([r["items"] for r in result])
    dev = "s3://venfit-l4v21-development-only/"
    run = dict(
        stage="L4",
        started_at=started,
        finished_at=datetime.now(UTC).isoformat(),
        manifest_uri=f"{dev}v56_final_v2/{key}/manifest.json",
        result_uri=dev + RESULT.as_posix(),
    )
    for r in result:
        r["run"] = run
    return result


# Undo only derived ER columns and tables in the disposable in-memory copy.
# Require the approved pre-ER snapshot before invoking the existing Phase 6 loader.
PHASE6 = base.PHASE6.replace(
    "  const before=await snapshot(db)",
    """
  await db.exec(`
    UPDATE venfit.listing_item SET product_id=NULL;
    UPDATE venfit.supply_relation SET vendor_id=NULL;
    UPDATE venfit.source_vendor SET vendor_id=NULL;
    DELETE FROM venfit.product;
    DELETE FROM venfit.vendor;
  `)
  const before=await snapshot(db)""",
).replace(
    "6c3c3d8b7acc991cc0c3098e75a9cf15b863147c739be0fb975d42bc5c968c29",
    "183c391982ef92a0d29f61d5b8945ee59a6276d7aba117bbc9886915734c5441",
)

COMPARE = (
    base.BASE.split("const db=new PGlite()")[0]
    + r"""
async function restore(path,prefix) {
  const db=new PGlite()
  try {
    await db.exec(ddl56)
    await importSql(db,path)
    const rows=await snapshot(db,{names:[...tables,'product'],prefix})
    if(prefix) {
      const [bad]=await query(db,'SELECT count(*)-count(DISTINCT (listing_item_id,spec_name)) n FROM venfit.product_spec')
      assert.equal(bad.n,0)
      const [last]=await query(db,'SELECT llm_call_count FROM venfit.processing_run ORDER BY run_id DESC LIMIT 1')
      assert.equal(last.llm_call_count,0)
      specs=await query(db,'SELECT to_jsonb(p) AS data FROM venfit.product_spec p ORDER BY product_spec_id OFFSET '+prefix.product_spec.length)
    }
    return rows
  } finally {await db.close()}
}
let specs
const before=await restore(usage.seed), after=await restore(file,before)
const preserved=Object.values(before).reduce((n,t)=>n+t.length,0)
assert.equal(preserved,32083)
console.log(JSON.stringify({preserved,prior_sha256:hash(before),final_sha256:hash(after),added:specs.map(r=>r.data)}))
"""
)


def build():
    started = datetime.now(UTC).isoformat()
    for path, h in PINS.items():
        require(er.digest(path) == h, str(path))
    rows, held, stats, seen = scan()
    modules = Path.home() / "AppData/Local/Temp/venfit-phase6-01a2a636/node_modules"
    env = dict(os.environ, NODE_PATH=os.environ.get("NODE_PATH") or str(modules))
    ddl = er.DDL.read_text(encoding="utf8")
    dbrows = base.node(base.BASE, dict(file=str(base.SQL), ddl56=ddl, jsonl=""), env)
    kept = merge(dbrows, rows, held, stats, seen)
    data = packets(kept, started)
    manifest = dict(
        manifest_uri=data[0]["run"]["manifest_uri"],
        input_sha256=base.vision.v.prior.old.preflight(data)["input_sha256"],
    )
    SQL.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=SQL.parent) as folder:
        seed, output = Path(folder) / er.SEED.name, Path(folder) / SQL.name
        phase = base.node(
            PHASE6,
            dict(
                ddl56=ddl,
                file=str(seed),
                manifest=manifest,
                jsonl="".join(pack(r) + "\n" for r in data),
                usage=dict(seed=str(base.SQL), posts=stats["final_posts"], n=len(kept)),
            ),
            env,
        )
        print("Phase 6", phase["posts"], flush=True)
        result = er.build(seed, output, env=env, expected_sha256=er.digest(seed))
        check = result["validation"]
        counts = check["imported"]["counts"]
        require(
            check["conflict_blocked"]
            and counts["product_spec"] == stats["final_specs"]
            and sum(counts.values()) == 32084 + 2 * len(kept),
            "ER counts",
        )
        compare = base.node(
            COMPARE,
            dict(ddl56=ddl, file=str(output), jsonl="", usage=dict(seed=str(base.SQL))),
            env,
        )
        added = {(s["listing_item_id"], s["spec_name"]): s for s in compare.pop("added")}
        accepted = []
        for r in kept:
            s = added.pop((r["item_id"], r["spec_name"]))
            require(s["raw_value"] == r["raw_value"] and base.value(s) == base.value(r), r["key"])
            accepted.append(
                dict(
                    {
                        k: v
                        for k, v in r.items()
                        if k not in ("item", "packet", "spec", "worker", "line")
                    },
                    evidence_id=s["evidence_id"],
                    product_spec_id=s["product_spec_id"],
                )
            )
        require(not added, "unexpected spec")
        fixed = [r for r in accepted if r["listing"] == TARGET]
        pool = [r for r in accepted if r["listing"] != TARGET]
        sample = fixed + sorted(pool, key=lambda r: digest(["v56-unit-audit-1", r["key"]]))[:22]
        require(len(sample) == 25, "sample")
        for path, h in PINS.items():
            require(er.digest(path) == h, str(path))
        result.update(
            phase6=phase,
            comparison=compare,
            stats=stats,
            held=held,
            held_counts=Counter(held.values()),
            accepted=accepted,
            audit=[r["key"] for r in sample],
            protected={str(p): h for p, h in PINS.items()},
            new_calls=0,
            new_usd=0,
        )
        RESULT.parent.mkdir(parents=True, exist_ok=True)
        RESULT.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8", newline="\n"
        )
        output.replace(SQL)
        print(counts, result["sha256"], er.digest(RESULT))


if __name__ == "__main__":
    build()
