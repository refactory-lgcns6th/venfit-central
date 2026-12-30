"""Offline v7 -> v8. Run --scan --baseline --build --verify from the handoff root."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from l4.v2 import filehash, pack, read, require
from pipeline import run_continuous as p

from scripts import build_v56_final_er_seed as base
from scripts import run_batch as b

OUT = Path("outputs/v5.6_final_er_v8")
DIR = Path("validation/v5.6_final_er_v8")
SEED = Path("outputs/v5.6_final_er_v7") / p.er.SQL.name
PIN = "5c3a412329e1934f182a4ff1b2d44406f97dee5c68a32f656f0ca414b47e3079"


def baseline():
    sql = base.BASE.replace("p.spec_name,p.spec_data", "p.spec_name,p.raw_value,p.spec_data")
    records = base.node(
        sql, dict(ddl56=p.er.DDL.read_text(encoding="utf8"), file=str(SEED), jsonl=""), p.node_env()
    )
    require(len({x["listing_item_id"] for x in records}) == 6018, "items")
    require(sum(bool(x["product_spec_id"]) for x in records) == 16761, "specs")
    (DIR / "baseline.json").write_text(pack(records), encoding="utf8")


def scan():
    refs = p.references()
    mapping = b.load_mapping(Path("mappings/komachine.yaml"), strict=True)
    counts = Counter()
    DIR.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=DIR) as tmp:
        target = Path(tmp) / "companies.jsonl"
        with target.open("w", encoding="utf8") as out, p.m.PACKETS.open(encoding="utf8") as stream:
            for row in map(json.loads, stream):
                k = p.version(row["source"])[0]
                s = p.batch.fetch(p.batch.INPUT, refs[k])
                src = s["source"]
                require(
                    not s["block"]
                    and s["restored"]
                    and all(src[a] == v for a, v in row["source"].items()),
                    k,
                )
                counts[src["mall"]] += 1
                if src["mall"] != "komachine":
                    continue
                h = src["sha256"]
                links = {k: [{"분류": "page", "SHA256": h, "URL": src["url"]}]}
                docs = list(
                    b.documents(
                        p.unified.recall.RAW, links, {h: {"경로": src["path"]}}, k, "komachine"
                    )
                )
                require(
                    b.digest(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode())
                    == src["revision"],
                    k,
                )
                l1 = b.parse_l1(mapping, docs, listing_id=k, strict=True)
                require(str(l1["listing"]["source_listing_key"]) == src["listing_id"], k)
                names = json.loads(b.sales_result(l1, src["revision"]))["company_names"]
                evidence = [e for e in l1["evidence"] if e["rule_id"].startswith("company_")]
                out.write(
                    pack(
                        dict(
                            listing=k,
                            sha256=h,
                            revision=src["revision"],
                            mapping=l1["source"],
                            names=names,
                            evidence=evidence,
                        )
                    )
                    + "\n"
                )
                if counts["komachine"] % 200 == 0:
                    print(counts, flush=True)
        require(sum(counts.values()) == 3500 and counts["komachine"] == 1090, "population")
        target.replace(DIR / target.name)
    print(counts)


def prepare():
    index = defaultdict(list)
    torque = []
    for x in read(DIR / "baseline.json"):
        identity = (
            x["source_name"] + ":" + x["source_listing_key"],
            x["raw_model_name"],
            x["raw_item_name"],
            x["raw_configuration"],
        )
        index[identity]
        if x["product_spec_id"]:
            index[identity].append(x)
            if x["spec_name"] == "BasicTorque(kg·cm)":
                spec = p.te.product_spec(x["spec_name"], x["raw_value"])
                require(
                    x["spec_data"] == dict(kind="text", value=x["raw_value"])
                    and spec["spec_type"] == "numeric",
                    "torque conflict",
                )
                torque.append(
                    dict(
                        id=x["product_spec_id"],
                        raw=x["raw_value"],
                        data=dict(kind="numeric", **spec["spec_data"]),
                    )
                )
    require(len(index) == 6018 and len(torque) == 53, "baseline")
    refs, decisions = p.references(), p.archived_decisions()
    rows, report = [], {}
    with p.m.PACKETS.open(encoding="utf8") as stream:
        for row in map(json.loads, stream):
            k = p.version(row["source"])[0]
            s = p.batch.fetch(p.batch.INPUT, refs[k])
            require(
                k not in report
                and not s["block"]
                and s["restored"]
                and all(s["source"][a] == value for a, value in row["source"].items()),
                k,
            )
            items = row["items"]
            before = len(items)
            sizes = {}
            for i in items:
                old = index.pop(
                    (k, i["raw_model_name"], i["raw_item_name"], i["raw_configuration"])
                )
                i["specs"] = [dict(product_spec=x) for x in old]
                sizes[i["item_ref"]] = len(old), len(i["suppliers"])
            stats = p.complete_archive(row, s, decisions.get(k, ()))
            left = {p.te.key(x["raw_model_name"]) for x in items}
            missing = [
                v["text"]
                for v in s["sources"].values()
                if v["kind"] == "stock_entry" and p.te.key(v["text"]) not in left
            ]
            report[k] = dict(before=before, after=len(items), remaining=missing, stats=stats)
            delta = []
            for i in items:
                n, m = sizes.get(i["item_ref"], (0, 0))
                i["specs"] = i["specs"][n:]
                i["suppliers"] = i["suppliers"][m:]
                if not i["specs"] and not i["suppliers"] and i["item_ref"] in sizes:
                    continue
                use = {x["evidence_ref"] for x in [i, *i["specs"], *i["suppliers"]]}
                i["evidence"] = [e for e in i["evidence"] if e["ref"] in use]
                delta.append(i)
            if delta:
                rows.append(dict(row, items=delta))
    require(not index and len(report) == 3500, "not all items processed")
    (DIR / "coverage.json").write_text(pack(report), encoding="utf8")
    counts = Counter()
    for entry in report.values():
        counts.update(entry["stats"])
    print("Changes", len(rows), counts, flush=True)
    return rows, report, torque


LOAD = (
    base.HEADER
    + r"""
const db = new PGlite()
try {
  await db.exec(ddl56)
  await importSql(db, usage.seed)
  // Resolve the entire population again after loading new items into this private DB.
  await db.exec(`
    UPDATE venfit.listing_item SET product_id=NULL;
    UPDATE venfit.supply_relation SET vendor_id=NULL;
    UPDATE venfit.source_vendor SET vendor_id=NULL;
    DELETE FROM venfit.product;
    DELETE FROM venfit.vendor;`)
  const patched = await db.query(`UPDATE venfit.product_spec p
    SET spec_type='수치', spec_data=t.data
    FROM jsonb_to_recordset($1::jsonb) AS t(id bigint,raw text,data jsonb)
    WHERE p.product_spec_id=t.id AND p.spec_name='BasicTorque(kg·cm)' AND p.raw_value=t.raw
    AND p.spec_type='범주' AND p.spec_data=jsonb_build_object('kind','text','value',t.raw)
    RETURNING p.product_spec_id`,[JSON.stringify(usage.torque)])
  assert.equal(patched.rows.length,usage.torque.length)
  const prefix = await snapshot(db)
  let first, inserted
  for (const input of [jsonl,reverse]) {
    const result = await load(db,input,manifest)
    if(!first) {
      inserted = result.counts
      for (const [name,n] of Object.entries(usage.expected)) assert.equal(inserted[name].inserted,n,name)
      await db.query('UPDATE venfit.processing_run SET llm_call_count=0,llm_cost_usd=0 WHERE manifest_uri=$1',[manifest.manifest_uri])
    } else for(const x of Object.values(result.counts)) assert.equal(x.inserted,0)
    const state = await snapshot(db,{prefix})
    if(first) assert.deepEqual(state,first)
    first=state
  }
  const links = await verify(db)
  const [stats] = await query(db,`SELECT count(*) AS specs, count(distinct listing_id) AS listings,
    count(*)-count(distinct (listing_item_id,spec_name)) AS duplicates,
    count(*) filter(where spec_name='BasicTorque(kg·cm)') AS torque,
    count(*) filter(where spec_name='BasicTorque(kg·cm)' and spec_type='수치' and spec_data->>'unit'='kg·cm'
      and (spec_data->>'value')::numeric=replace(raw_value,',','')::numeric) AS converted
    FROM venfit.product_spec JOIN venfit.listing_item USING(listing_item_id)`)
  assert.equal(stats.duplicates,0)
  assert.equal(stats.torque,stats.converted)
  const target=await query(db,`SELECT i.raw_model_name, count(p.product_spec_id) AS specs,
    count(distinct r.supply_relation_id) AS manufacturers
    FROM venfit.listing_item i JOIN venfit.listing l USING(listing_id)
    JOIN venfit.source s USING(source_id)
    JOIN venfit.product_spec p USING(listing_item_id)
    JOIN venfit.supply_relation r ON r.listing_item_id=i.listing_item_id
    JOIN venfit.source_vendor sv ON sv.source_vendor_id=r.source_vendor_id
    WHERE s.source_name='komachine' AND l.source_listing_key='139014'
    AND r.role_code='manufacturer' AND sv.raw_vendor_name='현대산업기계(주)' GROUP BY 1`)
  assert.equal(target.length,18)
  assert(target.every(x=>x.specs===15 && x.manufacturers===1))
  await dump(db,await columns(db),file)
  console.log(JSON.stringify({inserted,stats,target,verified_links:links.length,snapshot:hash(first)}))
} finally {await db.close()}
"""
)


def build():
    started = p.v.now()
    rows, report, torque = prepare()
    companies = {
        x["listing"]: x
        for x in map(json.loads, (DIR / "companies.jsonl").read_text(encoding="utf8").splitlines())
    }
    require(
        companies.keys() == {k for k in report if k.startswith("komachine:")}, "company coverage"
    )
    require(
        report["komachine:139014"]["stats"]["added_suppliers"] == 18, "manufacturer verification"
    )
    expected = dict(
        listing_item=sum(r["after"] - r["before"] for r in report.values()),
        product_spec=sum(len(i["specs"]) for row in rows for i in row["items"]),
        supply_relation=18,
        listing=0,
        processing_run=1,
    )
    run = dict(
        stage="L4",
        started_at=started,
        finished_at=p.v.now(),
        manifest_uri=p.v.DEV + "v8/" + p.v.digest([rows, torque]) + "/manifest.json",
        result_uri=p.v.DEV + "validation/v5.6_final_er_v8/results.json",
    )
    for row in rows:
        row["run"] = run
    manifest = dict(
        manifest_uri=run["manifest_uri"], input_sha256=p.v.prior.old.preflight(rows)["input_sha256"]
    )
    jsonl = "".join(pack(r) + "\n" for r in rows)
    (DIR / "delta.jsonl").write_text(jsonl, encoding="utf8")
    OUT.mkdir(parents=True, exist_ok=True)
    final = OUT / SEED.name
    require(not final.exists(), "v8 already published")
    with TemporaryDirectory(dir=OUT) as tmp:
        seed, output = Path(tmp) / p.er.SEED.name, Path(tmp) / SEED.name
        phase = base.node(
            LOAD,
            dict(
                ddl56=p.er.DDL.read_text(encoding="utf8"),
                file=str(seed),
                jsonl=jsonl,
                manifest=manifest,
                usage=dict(seed=str(SEED), expected=expected, torque=torque),
            ),
            p.node_env(),
        )
        print(phase["stats"], flush=True)
        er = p.er.build(seed, output, env=p.node_env(), expected_sha256=filehash(seed))
        check = er["validation"]
        require(
            check["imported"] == check["replay"]
            and check["conflict_blocked"]
            and not any(check["errors"].values())
            and check["replay_added"] == 0,
            "ER check",
        )
        require(filehash(SEED) == PIN, "source drift")
        result = dict(
            phase6=phase,
            er=er,
            baseline=PIN,
            new_calls=0,
            new_usd=0,
            scanned=len(report),
            companies_with_names=sum(bool(x["names"]) for x in companies.values()),
            changed_posts=len(rows),
            remaining_posts=sum(bool(x["remaining"]) for x in report.values()),
            remaining_entries=sum(x["stats"]["missing_models"] for x in report.values()),
            torque_updates=torque,
        )
        (DIR / "results.json").write_text(pack(result), encoding="utf8")
        output.rename(final)
        print(check["imported"]["counts"], filehash(final))


def verify():
    result = read(DIR / "results.json")
    final = OUT / SEED.name
    require(filehash(final) == result["er"]["sha256"][final.name], "final hash")
    sql = base.BASE.replace("p.spec_name,p.spec_data", "p.spec_name,p.raw_value,p.spec_data")
    records = base.node(
        sql,
        dict(ddl56=p.er.DDL.read_text(encoding="utf8"), file=str(final), jsonl=""),
        p.node_env(),
    )

    def identity(x):
        return (
            x["source_name"] + ":" + x["source_listing_key"],
            x["raw_item_name"],
            x["raw_model_name"],
            x["raw_configuration"],
        )

    old = read(DIR / "baseline.json")
    items = {x["listing_item_id"]: identity(x) for x in old}
    specs = {x["product_spec_id"]: x for x in old if x["product_spec_id"]}
    edits = {x["id"]: x["data"] for x in result["torque_updates"]}
    final_items, final_specs = {}, {}
    for x in records:
        i, n = x["listing_item_id"], x["product_spec_id"]
        key = identity(x)
        final_items[i] = key
        if not n:
            continue
        if n in specs:
            prev = specs.pop(n)
            require(
                prev["listing_item_id"] == i
                and prev["spec_name"] == x["spec_name"]
                and prev["raw_value"] == x["raw_value"]
                and edits.get(n, prev["spec_data"]) == x["spec_data"],
                str(n),
            )
        else:
            final_specs[key, x["spec_name"]] = x
    require(not specs and items.items() <= final_items.items(), "v7 preservation")
    added = set(final_items.values()) - set(items.values())
    refs = p.references()
    counts = Counter()
    with (DIR / "delta.jsonl").open(encoding="utf8") as stream:
        for row in map(json.loads, stream):
            k = p.version(row["source"])[0]
            cells = p.batch.fetch(p.batch.INPUT, refs[k])["sources"]
            for item in row["items"]:
                model = item["raw_model_name"]
                key = (k, item["raw_item_name"], model, item["raw_configuration"])
                locs = {e["ref"]: json.loads(e["locator"]) for e in item["evidence"]}
                if key in added:
                    loc = locs[item["evidence_ref"]]
                    stock = cells[loc["stock_loc"]]
                    require(
                        stock["kind"] == "stock_entry"
                        and stock["text"] == model
                        and stock["locator"] == loc["location"],
                        k,
                    )
                    added.remove(key)
                    counts["stock_matches"] += 1
                for spec in item["specs"]:
                    x = spec["product_spec"]
                    stored = final_specs.pop((key, x["spec_name"]))
                    loc = locs[spec["evidence_ref"]]
                    cell, anchor = cells[loc["evidence_loc"]], cells[loc["model_loc"]]
                    labels = [cells[h]["text"].strip() for h in loc["header_locs"]]
                    if labels[0] == "Unit : mm":
                        require(
                            loc["header_unit"] == "mm" and stored["spec_data"].get("unit") == "mm",
                            k,
                        )
                        labels.pop(0)
                    require(
                        cell["cell"][:2] == anchor["cell"][:2]
                        and p.te.key(anchor["text"]) == p.te.key(model)
                        and cell["text"] == stored["raw_value"] == x["raw_value"]
                        and stored["spec_data"] == dict(x["spec_data"], kind=x["spec_type"])
                        and " / ".join(labels) == x["spec_name"],
                        k,
                    )
                    counts["cell_matches"] += 1
    require(not added and not final_specs, "unexplained changes")
    counts.update(
        retained_items=len(items),
        retained_specs=len({r["product_spec_id"] for r in old if r["product_spec_id"]}),
    )
    (DIR / "verified.json").write_text(pack(counts), encoding="utf8")
    print(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    require(filehash(SEED) == PIN, "v7 hash")
    if args.scan:
        scan()
    if args.baseline:
        baseline()
    if args.preview:
        rows, _, _ = prepare()
        (DIR / "preview.json").write_text(pack(rows), encoding="utf8")
    if args.build:
        build()
    if args.verify:
        verify()
