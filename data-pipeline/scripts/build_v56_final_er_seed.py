"""Offline only. Run from the handover root with python -m scripts.build_v56_final_er_seed."""

import json
import os
import sqlite3
import subprocess
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

from entity_resolution import resolve as er
from l4 import v2_media_vision as vision
from l4.v2_media_vision import compact, pack, require, same_label

SQL = Path("outputs/v5.6_final_er/venfit_dev_seed_v5.6_er.sql")
RESULT = Path("validation/v5.6_final_er/final_er_results.json")
REPORT = Path("docs/v5.6_final_er/final_er_report.md")
WORKERS = (
    Path("outputs/spec_boost_reread61/reread61_packets.jsonl"),
    Path("outputs/spec_boost_pdf_nontable/pdf_nontable_packets.jsonl"),
)
PINS = {
    WORKERS[0]: "de9a550bce3a99eb8eacd5d2ed2f319acce8d1388265e30034f4098fb13ae110",
    WORKERS[1]: "bb0bda158e744fb0da1a22cae4c7c18ad58f2b46d9f0a9331583922e4faee827",
    vision.m.PACKETS: "4c09b8d2125cf8f4522f15d19dc19b123aa19ed04cb492405aca8acc0a5e841a",
    er.SEED: er.APPROVED,
    er.SQL: "5dec815d63aa6bdd690919b0d884cd7921f963efca59c363830ef0e690482337",
    er.DDL: "8c027aac2f9ed236bc2c454635c76392d9de55bc3107d6e2a55a12f09fed0a12",
    Path(
        "outputs/phase1.sqlite"
    ): "6569946c697988a822c928ce0c1b52a557ee72728061fbd8133c5757e7111225",
    vision.m.bridge.DB: "6f9d846b73060fd2df8ea4c6d1814e1d6882a29ea3cf92e17dc3b2e34056da3c",
    vision.m.OLD: "3e296e356127371d078a1890b7f61b40b8945e829652d07727673e169db4a36a",
}


def value(spec):
    return {
        k: compact(v) if isinstance(v, str) else v
        for k, v in spec["spec_data"].items()
        if k != "kind"
    }


def merge(rows):
    # worker 0 is immutable. Compare all pairs before selecting a winner.
    groups = defaultdict(list)
    for r in rows:
        groups[r["item_id"]].append(r)
    held, kept = {}, []
    for peers in groups.values():
        peers.sort(key=lambda r: (r["worker"], r["line"]))
        pairs = [
            (a, b) for a, b in combinations(peers, 2) if same_label(a["spec_name"], b["spec_name"])
        ]
        for a, b in pairs:
            if not a["worker"] and b["worker"]:
                held[b["key"]] = (
                    "existing_duplicate" if value(a) == value(b) else "existing_conflict"
                )
        for a, b in pairs:
            if a["worker"] and value(a) != value(b):
                for row in (a, b):
                    held.setdefault(row["key"], "conflict")
        for a in peers:
            if not a["worker"] or a["key"] in held:
                continue
            if any(y is a and x["key"] not in held for x, y in pairs):
                held[a["key"]] = "duplicate"
            else:
                kept.append(a)
    return kept, held


def node(code, payload, env):
    p = subprocess.run(
        ["node", "--input-type=module", "-e", code, "{}"],
        env=env,
        input=pack(payload).encode(),
        stdout=subprocess.PIPE,
        check=True,
    )
    return json.loads(p.stdout)


# Reuse the versioned loader, snapshot, evidence-link and SQL dump helpers.
HEADER, marker, _ = vision.m.NODE.partition("async function main(){")
require(marker and "async function verify(db)" in HEADER, "Phase 6 adapter version")
BASE = (
    HEADER.split("async function run(")[0]
    + r"""
const db=new PGlite()
try {
  await db.exec(ddl56)
  await importSql(db,file)
  const rows=await query(db, 'SELECT s.source_name,l.source_listing_key,i.*,p.product_spec_id,p.spec_name,p.spec_data FROM venfit.listing_item i JOIN venfit.listing l USING(listing_id) JOIN venfit.source s USING(source_id) LEFT JOIN venfit.product_spec p USING(listing_item_id) ORDER BY i.listing_item_id,p.product_spec_id')
  console.log(JSON.stringify(rows))
} finally {await db.close()}
"""
)

PHASE6 = (
    HEADER
    + r"""
const db=new PGlite(),runs=[]
try {
  await db.exec(ddl56)
  await importSql(db,usage.seed)
  const before=await snapshot(db)
  assert.equal(hash(before),'6c3c3d8b7acc991cc0c3098e75a9cf15b863147c739be0fb975d42bc5c968c29')
  const afterLoad=()=>snapshot(db,{prefix:before})
  let initial
  for(const order of ['initial','repeat','reverse']){
    const snapshot=afterLoad
    const input=order==='reverse'?reverse:jsonl
    assert.equal(inputHash(input),manifest.input_sha256)
    const r=await load(db,input,manifest)
    const current=await snapshot(db)
    for(const t of tables){
      const delta=({processing_run:1,product_spec:usage.n,evidence:usage.n})[t]??0
      assert.equal(r.counts[t].inserted,initial?0:delta,t)
      assert.equal(current[t].length,before[t].length+delta)
    }
    if(initial) assert.deepEqual(current,initial)
    else initial=current
    runs.push({order,counts:r.counts,snapshot_sha256:hash(current)})
  }
  const links=await verify(db)
  const coverage=await query(db,'SELECT run_id,count(distinct listing_id) AS posts FROM venfit.product_spec JOIN venfit.listing_item USING(listing_item_id) GROUP BY run_id ORDER BY run_id')
  const posts=(await query(db,'SELECT count(distinct listing_id)::int n FROM venfit.product_spec JOIN venfit.listing_item USING(listing_item_id)'))[0].n
  assert.equal(posts,usage.posts)
  await dump(db,await columns(db),file)
  console.log(JSON.stringify({runs,links,coverage,posts,manifest}))
} finally {await db.close()}
"""
)


def identity(source, anchor):
    return (source["mall"], source["listing_id"], *anchor[1:])


def prepare(dbrows):
    ids, rows = {}, []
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
            rows.append(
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
    require(len(ids) == 6018 and len(rows) == 2938, "baseline")
    for worker, path in enumerate(WORKERS, 1):
        lines = path.read_text(encoding="utf8").splitlines()
        require(len(lines) == (84 if worker == 1 else 100), "worker count")
        for n, line in enumerate(lines, 1):
            x = json.loads(line)
            anchor = x.get("anchor", x.get("item"))
            rows.append(
                dict(
                    worker=worker,
                    line=n,
                    item_id=ids[identity(x["source"], anchor)],
                    key=f"{worker}/{n}",
                    listing=x["listing"],
                    packet=x,
                    **x["product_spec"],
                )
            )
    return rows


def evidence(db, x, ref):
    if "reviews" in x:
        c = x["candidate"]
        reviews = x["reviews"]
        uid, frame, sha = x["uid"], x["frame"], x["image_sha256"]
        facts = [
            dict(
                field=k,
                verbatim_excerpt=c[k],
                uid=uid,
                frame=frame,
                row=c["row"],
                column=c["column"],
                request_sha256=reviews[0]["request_sha256"],
            )
            for k in ("spec_name", "raw_value", "raw_unit", "condition")
            if c[k]
        ]
    else:
        d, media = x["decision"], x["media"]
        uid, frame, sha = media["uid"], media["frame"], media["sha256"]
        facts, c, reviews = d["facts"], d["candidate"], d["review_refs"]
    s = x["source"]
    hit = db.execute(
        """SELECT r.original,r.ref FROM media_observations o
        JOIN media_reference_units u ON o.id=u.observation_id JOIN media_references r ON r.id=u.reference_id
        WHERE o.uid=? AND o.sha256=? AND r.listing=? AND r.parent_sha256=? AND r.media_sha256=?
        ORDER BY r.id LIMIT 1""",
        (uid, sha, x["listing"], s["sha256"], sha),
    ).fetchone()
    require(hit is not None, "media linkage " + uid)
    captured = json.loads(hit[0])["raw"]["관측 시각"]
    locator = dict(
        facts=facts,
        reviews=[v["request_sha256"] for v in reviews],
        uid=uid,
        frame=frame,
        reference=hit[1],
        condition=c["condition"],
    )
    return dict(
        ref=ref,
        observation_id=ref,
        captured_at=captured,
        excerpt=c["raw_value"],
        s3_uri=f"s3://venfit-l4v21-development-only/{s['revision']}/{sha}",
        locator=pack(locator),
    )


def packets(kept, started):
    groups = defaultdict(list)
    for r in kept:
        groups[r["listing"]].append(r)
    result = []
    with (
        closing(sqlite3.connect(vision.m.bridge.DB.as_uri() + "?mode=ro", uri=True)) as db,
        vision.m.PACKETS.open(encoding="utf8") as stream,
    ):
        for row in map(json.loads, stream):
            source = row["source"]
            listing = source["mall"] + ":" + source["listing_id"]
            if listing not in groups:
                continue
            items = {}
            for r in groups.pop(listing):
                x = r["packet"]
                anchor = x.get("anchor", x.get("item"))
                parent = int(anchor[0])
                i = row["items"][parent]
                require(
                    source == x["source"]
                    and anchor[1:]
                    == [i["raw_model_name"], i["raw_item_name"], i["raw_configuration"]]
                    and i["item_ref"] == x.get("item_ref", i["item_ref"]),
                    "anchor",
                )
                if parent not in items:
                    base = [e for e in i["evidence"] if e["ref"] == i["evidence_ref"]]
                    require(len(base) == 1, "identity evidence")
                    items[parent] = dict(i, specs=[], suppliers=[], evidence=base)
                item = items[parent]
                ref = f"{parent}.p{len(item['specs'])}"
                item["specs"].append(
                    dict(
                        decision="confirmed",
                        evidence_ref=ref,
                        observation_id=ref,
                        product_spec=x["product_spec"],
                    )
                )
                item["evidence"].append(evidence(db, x, ref))
            result.append(dict(row, items=list(items.values())))
    require(not groups and result, "unresolved listing or empty")
    key = vision.sha256(pack([r["items"] for r in result]).encode()).hexdigest()
    run = dict(
        stage="L4",
        started_at=started,
        finished_at=datetime.now(UTC).isoformat(),
        manifest_uri=f"s3://venfit-l4v21-development-only/v56_final/{key}/manifest.json",
        result_uri=f"s3://venfit-l4v21-development-only/{RESULT.as_posix()}",
    )
    for r in result:
        r["run"] = run
    return result


def build():
    started = datetime.now(UTC).isoformat()
    modules = Path.home() / "AppData/Local/Temp/venfit-phase6-01a2a636/node_modules"
    env = dict(os.environ, NODE_PATH=os.environ.get("NODE_PATH") or str(modules))
    for f, h in PINS.items():
        require(er.digest(f) == h, str(f))
    ddl = er.DDL.read_text(encoding="utf8")
    rows = prepare(node(BASE, dict(file=str(er.SEED), ddl56=ddl, jsonl=""), env))
    kept, held = merge(rows)
    base = [r for r in rows if not r["worker"]]
    selected = base + kept
    by_item = defaultdict(list)
    for r in selected:
        by_item[r["item_id"]].append(r)
    collisions = [
        (a["key"], b["key"])
        for group in by_item.values()
        for a, b in combinations(group, 2)
        if same_label(a["spec_name"], b["spec_name"]) and value(a) == value(b)
    ]
    print("merge", len(kept), held, "duplicates", collisions, flush=True)
    require(not collisions, "duplicate labels")
    stats = []
    posts = set()
    for w in range(3):
        part = [r for r in selected if r["worker"] == w]
        new = {r["listing"] for r in part} - posts
        posts.update(new)
        stats.append(dict(worker=w, specs=len(part), new_posts=len(new), posts=len(posts)))
    batch = packets(kept, started)
    manifest = dict(
        manifest_uri=batch[0]["run"]["manifest_uri"],
        input_sha256=vision.v.prior.old.preflight(batch)["input_sha256"],
    )
    SQL.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=SQL.parent) as folder:
        seed, output = Path(folder) / er.SEED.name, Path(folder) / SQL.name
        phase = node(
            PHASE6,
            dict(
                ddl56=ddl,
                file=str(seed),
                manifest=manifest,
                jsonl="".join(pack(r) + "\n" for r in batch),
                usage=dict(seed=str(er.SEED), posts=len(posts), n=len(kept)),
            ),
            env,
        )
        print("phase6", stats, flush=True)
        result = er.build(seed, output, env=env, expected_sha256=er.digest(seed))
        v = result["validation"]
        counts = v["imported"]["counts"]
        require(
            v["conflict_blocked"]
            and counts
            == dict(
                processing_run=4,
                graph_schema_version=1,
                source=6,
                listing=3500,
                listing_item=6018,
                evidence=10413 + len(kept),
                vendor=662,
                product=6015,
                source_vendor=701,
                supply_relation=1457,
                product_spec=len(selected),
            ),
            "ER counts",
        )
        for f, h in PINS.items():
            require(er.digest(f) == h, str(f))
        result.update(
            phase6=phase,
            stats=stats,
            held=held,
            duplicates=collisions,
            protected={
                f.as_posix() if not f.is_absolute() else f.relative_to(vision.ROOT).as_posix(): h
                for f, h in PINS.items()
            },
            new_calls=0,
            new_usd=0,
            accepted=[{k: r[k] for k in ("key", "listing", "item_id", "spec_name")} for r in kept],
        )
        RESULT.parent.mkdir(parents=True, exist_ok=True)
        RESULT.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8", newline="\n"
        )
        output.replace(SQL)
        print(counts, result["sha256"], er.digest(RESULT))


if __name__ == "__main__":
    build()
