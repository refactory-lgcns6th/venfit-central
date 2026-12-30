"""Build the offline, additive v9 seed from the approved v8 and frozen HTML inputs."""

import argparse
import json
import re
import subprocess
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from l4 import table_extractor as te
from l4.v2 import require
from pipeline import run_continuous as p
from pipeline import unified
from scripts.run_l0_to_l2 import read_original

from scripts import build_v56_final_er_seed as base
from scripts import run_batch as batch

PIN = "9bf2309a69efa444648bd0626bad418b9f7d8145f908961f7a3b7e9e57df4dc3"
SEED = Path("outputs/v5.6_final_er_v8") / p.er.SQL.name
TABLES = ("processing_run", "evidence", "product_spec")
TECHNICAL = re.compile(
    r"압력|온도|전압|전류|출력|소비전력|주파수|회전|속도|유량|용량|하중|토크|치수|길이|폭|높이|"
    r"두께|직경|내경|외경|중량|무게|스트로크|행정|정밀도|정확도|"
    r"pressure|temperature|voltage|current|power|frequency|speed|flow|capacity|load|torque|"
    r"dimension|length|width|height|thickness|diameter|weight|stroke|accuracy",
    re.I,
)
NON_PRODUCT = re.compile(
    r"배송|운송|포장|가격|판매가|재고|최소주문|비고|부속|호환|비교|별매|옵션|"
    r"shipping|delivery|package|packing|price|stock|accessor|compatible|option|comparison|remark|FOB|MOQ",
    re.I,
)

BASE = (
    base.HEADER.split("async function run(")[0]
    + r"""
const db = new PGlite()
try {
  await db.exec(ddl56)
  await importSql(db, file)
  const items = await query(db, `
    WITH anchors AS (
      SELECT DISTINCT ON (e.listing_item_id) e.listing_item_id, jsonb_build_object(
        's3_uri',e.s3_uri,'locator',e.locator,'excerpt',e.excerpt,'captured_at',e.captured_at) anchor
      FROM venfit.evidence e JOIN venfit.listing_item i USING(listing_item_id)
      JOIN venfit.listing l USING(listing_id)
      WHERE e.excerpt IS NOT NULL AND e.source_url=l.listing_url
      AND NOT EXISTS(SELECT FROM venfit.product_spec p WHERE p.evidence_id=e.evidence_id)
      AND NOT EXISTS(SELECT FROM venfit.supply_relation r WHERE r.evidence_id=e.evidence_id)
      ORDER BY e.listing_item_id,e.evidence_id
    ), specs AS (
      SELECT listing_item_id, json_agg(jsonb_build_object('spec_name',spec_name,'spec_data',spec_data,
        'raw_value',raw_value) ORDER BY product_spec_id) specs
      FROM venfit.product_spec GROUP BY listing_item_id
    )
    SELECT s.source_name,l.source_listing_key,l.listing_id,l.listing_url,i.listing_item_id,
    i.raw_model_name,i.raw_item_name,i.raw_configuration,anchors.anchor,coalesce(specs.specs,'[]'::json) specs
    FROM venfit.listing_item i JOIN venfit.listing l USING(listing_id)
    JOIN venfit.source s USING(source_id) LEFT JOIN anchors USING(listing_item_id)
    LEFT JOIN specs USING(listing_item_id) ORDER BY i.listing_item_id`)
  console.log(JSON.stringify(items))
} finally { await db.close() }
"""
)

LOAD = (
    base.HEADER
    + r"""
const db = new PGlite()
const names = usage.names
try {
  await db.exec(ddl56)
  await importSql(db,usage.seed)
  const before = await snapshot(db,{names,er:true})
  const beforeMax = {}
  for(const t of usage.delta){
    const pk = t === 'processing_run' ? 'run_id' : t+'_id'
    beforeMax[t] = (await query(db,'SELECT max('+pk+') AS n FROM venfit.'+t))[0].n
  }
  let initial
  for(const input of [jsonl,reverse]){
    const result = await load(db,input,manifest)
    for(const t of Object.keys(result.counts))
      assert.equal(result.counts[t].inserted, initial ? 0 : (usage.expected[t]??0), t)
    if(!initial) await db.query('UPDATE venfit.processing_run SET llm_call_count=0,llm_cost_usd=0 WHERE manifest_uri=$1',[manifest.manifest_uri])
    const state = await snapshot(db,{names,er:true,prefix:before})
    for(const t of names) assert.equal(state[t].length,before[t].length+(usage.expected[t]??0),t)
    if(initial) assert.deepEqual(state,initial)
    else initial=state
  }
  const newLinks = await verify(db)
  assert.equal(newLinks.length,usage.anchors+usage.expected.product_spec)
  const [dupes] = await query(db,'SELECT count(*) - count(DISTINCT (listing_item_id,spec_name)) AS n FROM venfit.product_spec')
  assert.equal(dupes.n,0)
  const cols = await columns(db)
  const statements = {}
  const restarts = {}
  for(const t of usage.delta){
    const fields=cols.filter(c=>c.table_name===t)
    const pk=fields[0].column_name
    const identifiers=fields.map(c=>'"'+c.column_name+'"')
    const values=identifiers.map(n=>'quote_nullable('+n+')').join(',')
    const rows=(await db.query('SELECT '+pk+' AS id,concat_ws('+"', '"+','+values+') vals FROM venfit.'+t+
        ' WHERE '+pk+'>$1 ORDER BY '+pk,[beforeMax[t]])).rows
    assert.equal(rows.length,usage.expected[t])
    statements[t]='INSERT INTO pg_temp.'+t+' ('+identifiers.join(', ')+') VALUES\n'+rows.map(x=>'('+x.vals+')').join(',\n')+';\n'
    restarts[t]=Number(rows.at(-1).id)+1
  }
  console.log(JSON.stringify({statements,restarts,counts:Object.fromEntries(names.map(t=>[t,initial[t].length])),
                              hashes:Object.fromEntries(names.map(t=>[t,initial[t].sha256])), verified_links:newLinks.length}))
} finally { await db.close() }
"""
)


def frame_cells(docs):
    if not docs:
        return {}
    ev = {
        str(i): dict(
            rule_id="detail_frame_html",
            raw_value=d["data"]["html"],
            document_id=d["document_id"],
            locator={"path": "/html"},
        )
        for i, d in enumerate(docs)
    }
    case = SimpleNamespace(
        engine=SimpleNamespace(ev=ev, commercial=set()),
        links=[],
        packet={"source": {"path": "detail.html"}, "observations": []},
    )
    sources, _ = p.v.sources(case, "<html><body></body></html>", [])
    for info in sources.values():
        if "cell" in info:
            info["cell"] = ["frame-" + info["cell"][0], *info["cell"][1:]]
    return {"frame-" + loc: info for loc, info in sources.items()}


def archived_holds():
    holds = defaultdict(list)
    for directory in (p.m.BASE, p.batch.DIR):
        manifest = p.v.read(directory / "manifest.json")
        audit = directory / "audit_holds.json"
        notes = p.v.read(audit) if audit.exists() else {}
        with (directory / manifest.get("decisions", "decisions.jsonl")).open(
            encoding="utf8"
        ) as stream:
            for record in map(json.loads, stream):
                p.batch.apply_holds(record, notes)
                for d in record["decisions"]:
                    if d["candidate"]["kind"] == "spec" and d["status"] != "confirmed":
                        name = p.v.fields(d["candidate"]).get("spec_name")
                        if name:
                            holds[record["listing"]].append(name)
    return holds


def guard(candidate, item, sources, holds):
    if not item["raw_model_name"] or not candidate["model_loc"]:
        return "unknown_model_scope"
    cell, model = (sources.get(candidate[key], {}) for key in ("evidence_loc", "model_loc"))
    if (
        "cell" not in cell
        or "cell" not in model
        or te.key(model["text"]) != te.key(item["raw_model_name"])
    ):
        return "unverified_cell_scope"
    t, r, col, rs, cs = cell["cell"]
    mt, mr, mc, mrs, mcs = model["cell"]
    if (
        t != mt
        or (mrs, mcs) != (1, 1)
        or not (
            cs == 1
            and r <= mr < r + rs
            and mc != col
            or rs == 1
            and col <= mc < col + cs
            and mr != r
        )
    ):
        return "unverified_cell_scope"
    labels = [sources[h]["text"] for h in candidate["header_locs"]]
    name = candidate["spec_name"]
    if not TECHNICAL.search(name) or any(NON_PRODUCT.search(h) or te.commercial(h) for h in labels):
        return "unverified_product_field"
    if not candidate["spec_data"].get("unit") or candidate["spec_type"] == "text":
        return "unit_or_expression_unverified"
    if any(unified.recall.equivalent(name, other) for other in holds):
        return "historical_hold"
    if not item["evidence"]:
        return "missing_v8_item_anchor"
    return ""


def fingerprint(candidate):
    return (
        candidate["item_id"],
        candidate["spec_name"],
        candidate["raw_value"],
        candidate["evidence_loc"],
    )


def prepare(root, baseline):
    products, links, files = batch.index(root, include_details=True)
    refs, reviews = p.references(), archived_holds()
    by_listing = defaultdict(dict)
    for record in baseline:
        k = record["source_name"] + ":" + record["source_listing_key"]
        by_listing[k][record["listing_item_id"]] = record
    require(
        len(by_listing) == 3500
        and len(baseline) == 6305
        and sum(len(x["specs"]) for x in baseline) == 17460,
        "v8 baseline",
    )
    packets, listing_report = [], []
    counts = Counter()
    for k, records in sorted(by_listing.items()):
        sample = p.batch.fetch(p.batch.INPUT, refs[k])
        source = sample["source"]
        source_key = {x: source[x] for x in ("mall", "listing_id", "url", "revision", "sha256")}
        require(
            p.version(source)[0] == k
            and k in products
            and sample["restored"]
            and not sample["block"],
            "archived identity",
        )
        primary = next(
            (
                r
                for r in links[k]
                if r["분류"] not in batch.DETAIL_KINDS
                and r["SHA256"] == source["sha256"]
                and r["URL"] == source["url"]
                and r.get("상태") == "확보"
            ),
            None,
        )
        require(primary is not None, "missing pinned main document")
        details = batch.detail_refs(primary, links[k], files)
        counts["scanned"] += 1
        if counts["scanned"] % 700 == 0:
            print("scanned", counts["scanned"], flush=True)
        model_counts = Counter(
            te.key(r["raw_model_name"]) for r in records.values() if r["raw_model_name"]
        )
        if not details and len(model_counts) < 2:
            continue
        docs = []
        for ref in details:
            path, markup = read_original(root, files, ref)
            require(not ref.get("통합경로") or ref["통합경로"] == path, "detail path")
            if markup.strip():
                docs.append(
                    dict(document_id="detail-frame-" + ref["SHA256"], data={"html": markup})
                )
        captures = {"detail-frame-" + r["SHA256"]: r.get("관측 시각") for r in details}
        extra = frame_cells(docs)
        counts["detail_documents"] += len(docs)
        counts["detail_listings"] += bool(docs)

        items = []
        for key, r in records.items():
            require(r["listing_url"] == source["url"], "v8 URL differs")
            anchor = r["anchor"]
            evidence = [dict(anchor, ref="anchor", observation_id="anchor")] if anchor else []
            item = {x: r[x] for x in ("raw_model_name", "raw_item_name", "raw_configuration")}
            items.append(
                dict(
                    item,
                    item_ref=str(key),
                    decision="confirmed",
                    evidence_ref="anchor",
                    evidence=evidence,
                    suppliers=[],
                    specs=[{"product_spec": x} for x in r["specs"]],
                )
            )
        row = dict(source=source_key, items=items)
        mapped = dict(sample, sources=sample["sources"] | extra)
        with patch.object(unified.recall, "RAW", root):
            with patch.object(te, "shared_model_pairs", return_value=()):
                before = unified.tables(sample, row, [])["accepted"]
            after = unified.tables(mapped, row, [])["accepted"]
        seen = {fingerprint(x) for x in before}
        candidates = [x for x in after if fingerprint(x) not in seen]
        counts["baseline_candidates_removed"] += len(seen - {fingerprint(x) for x in after})
        counts["added_candidates"] += len(candidates)
        held, accepted = Counter(), []
        for x in candidates:
            item = items[x["item_id"]]
            reason = guard(x, item, mapped["sources"], reviews.get(k, ()))
            if not reason and model_counts[te.key(item["raw_model_name"])] != 1:
                reason = "v8_model_configuration_ambiguous"
            loc = mapped["sources"].get(x["evidence_loc"], {}).get("locator", {})
            document = loc.get("document", "")
            if not reason and document in captures:
                captured = captures[document]
                try:
                    valid = captured and datetime.fromisoformat(captured).utcoffset() is not None
                except ValueError:
                    valid = False
                if not valid:
                    reason = "frame_capture_unverified"
            if reason:
                held[reason] += 1
            else:
                accepted.append(x)
                counts[
                    "accepted_mapping"
                    if x["evidence_loc"].startswith("frame-")
                    else "accepted_python"
                ] += 1
        if accepted:
            for item in items:
                item["specs"] = []
            unified.attach(row, sample["capture"], "v9", {"accepted": accepted})
            for j, x in enumerate(accepted):
                document = mapped["sources"][x["evidence_loc"]]["locator"].get("document", "")
                if document in captures:
                    item = items[x["item_id"]]
                    (e,) = [e for e in item["evidence"] if e["ref"] == f"v9.{j}"]
                    frame_hash = document.removeprefix("detail-frame-")
                    locator = json.loads(e["locator"])
                    locator.update(
                        detail_sha256=frame_hash,
                        parent_sha256=source["sha256"],
                        detail_l0_path=files[frame_hash]["경로"],
                    )
                    e.update(
                        locator=p.pack(locator),
                        captured_at=captures[document],
                        s3_uri=p.v.DEV + "v9/" + source["revision"] + "/" + frame_hash,
                    )
            packets.append(
                dict(
                    row,
                    schema_version="phase6-l4-1.0",
                    graph_version_tag=p.v.GRAPH,
                    validation=dict(
                        status="validated", unresolved_holds=[], unresolved_conflicts=[]
                    ),
                    items=[i for i in items if i["specs"]],
                )
            )
        if docs or candidates:
            listing_report.append(
                dict(
                    listing_id=next(iter(records.values()))["listing_id"],
                    detail_documents=len(docs),
                    added_candidates=len(candidates),
                    accepted=len(accepted),
                    held=dict(held),
                )
            )
    return packets, counts, listing_report


def write_seed(source, target, result):
    # Extend the existing ER staging seed so its empty-target and exact-replay guards stay intact.
    sql = source.read_bytes().decode("utf8")
    marker = "\nDO $er$\n"
    require(sql.count(marker) == 1, "unexpected ER staging seed")
    sql = sql.replace(marker, "\n" + "".join(result["statements"][t] for t in TABLES) + marker, 1)
    for t, restart in result["restarts"].items():
        pk = "run_id" if t == "processing_run" else t + "_id"
        pattern = rf"(ALTER TABLE venfit\.{t} ALTER COLUMN {pk} RESTART WITH )\d+;"
        sql, count = re.subn(pattern, lambda m, restart=restart: f"{m[1]}{restart};", sql)
        require(count == 1, "unexpected sequence statement")
    with target.open("x", encoding="utf8", newline="\n") as stream:
        stream.write(sql)


def build(root, output):
    require(p.er.digest(SEED) == PIN and not output.exists(), "source hash or output exists")
    started = datetime.now(UTC).isoformat()
    env = p.node_env()
    ddl = p.er.DDL.read_text(encoding="utf8")
    payload = dict(ddl56=ddl, file=str(SEED), jsonl="")
    baseline = base.node(BASE, payload, env)
    print("v8 items", len(baseline), flush=True)
    packets, counts, listings = prepare(root, baseline)
    expected_specs = counts["accepted_mapping"] + counts["accepted_python"]
    require(expected_specs and packets and counts["scanned"] == 3500, "empty or incomplete v9")
    manifest_uri = p.v.DEV + "v9/" + p.v.digest(packets) + "/manifest.json"
    run = dict(
        stage="L4",
        started_at=started,
        finished_at=datetime.now(UTC).isoformat(),
        manifest_uri=manifest_uri,
        result_uri=p.v.DEV + "validation/v9/results.json",
    )
    for row in packets:
        row["run"] = run
    manifest = dict(
        manifest_uri=manifest_uri, input_sha256=p.v.prior.old.preflight(packets)["input_sha256"]
    )
    jsonl = "".join(p.pack(row) + "\n" for row in packets)
    usage = dict(
        seed=str(SEED),
        names=p.er.TABLES,
        delta=TABLES,
        expected=dict(processing_run=1, evidence=expected_specs, product_spec=expected_specs),
        anchors=sum(len(row["items"]) for row in packets),
    )
    print("offline additions", expected_specs, "postings", len(packets), flush=True)
    with TemporaryDirectory(dir=output.parent, prefix=".v9-") as temp:
        work = Path(temp)
        final = work / SEED.name
        result = base.node(LOAD, dict(payload, jsonl=jsonl, manifest=manifest, usage=usage), env)
        write_seed(SEED, final, result)
        restored = p.er.import_seed(final, env)
        require(
            restored["first"] == restored["replay"]
            and restored["conflictBlocked"]
            and not any(restored["bad"].values()),
            "restore and replay",
        )
        require(
            restored["first"]["counts"] == result["counts"]
            and restored["first"]["full"] == result["hashes"],
            "restore counts or data",
        )
        require(
            restored["first"]["constraints"] == {"total": 262, "valid": 262}, "database constraints"
        )
        require(p.er.digest(SEED) == PIN, "v8 changed")
        combined_holds = Counter()
        for listing in listings:
            combined_holds.update(listing["held"])
        report = dict(
            baseline_sha256=PIN,
            sha256=p.er.digest(final),
            counts=result["counts"],
            reprocessed=dict(counts),
            holds=dict(combined_holds),
            changed_listings=len(packets),
            verified_links=result["verified_links"],
            idempotent_seed_replay=True,
            conflict_blocked=True,
            constraints=restored["first"]["constraints"],
            new_llm_calls=0,
            new_llm_cost_usd=0,
        )
        (work / "results.json").write_text(p.pack(report) + "\n", encoding="utf8")
        (work / "listing_review.jsonl").write_text(
            "".join(p.pack(r) + "\n" for r in listings), encoding="utf8"
        )
        output.mkdir()
        for item in (final, work / "results.json", work / "listing_review.jsonl"):
            item.rename(output / item.name)
        print(p.pack(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("outputs/v5.6_final_er_v9"))
    args = parser.parse_args()
    try:
        build(args.root, args.output)
    except (KeyError, ValueError, subprocess.CalledProcessError, AssertionError) as error:
        # Parser exceptions can contain an entire source page.
        import traceback

        traceback.print_tb(error.__traceback__)
        raise SystemExit(type(error).__name__) from None
