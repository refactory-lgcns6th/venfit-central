"""Run from handoff root with -B -X utf8 -m scripts.run_l4e_blind offline|pilot|live|replay."""

import gzip
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from l2.engine import pack
from l2.records import require
from l4 import l4d, llm
from l4.context import p5, restore

from tests import test_l4d2_pipeline as d2

old = d2.old
b = old.b
ROOT = b.PROJECT
OUT = ROOT / "validation/l4e/l4e_results.json"
DDL = ROOT.parent / "DB_v5.6/01_중앙DB_v5.6.sql"
DUMP = ROOT / "outputs/l4e/venfit_dev_seed_v5.5.sql"
SEED = "Venfit-L4E-20261224"
QUOTA = dict(
    Daedanhae=6, DeviceMart=5, GobizKOREA=6, SsangyongTMS=5, daara=6, komachine=6, tradeKorea=6
)


def select():
    dev = (
        set(llm.LISTINGS)
        | set(llm.L4B_LISTINGS)
        | set(llm.L4C_LISTINGS)
        | set(llm.L4D_LISTINGS)
        | l4d.l4b.FROZEN
    )
    with closing(sqlite3.connect(p5.PHASE1.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT listing,sha256,path, json_extract(l2,'$.unsupported_reason') IS NULL
                             FROM versions ORDER BY listing,sha256""").fetchall()
    banned = {h for k, h, _, _ in rows if k in dev}
    counts = Counter(k for k, *_ in rows)
    supported = {k for k, _, _, ok in rows if ok}
    media = defaultdict(set)
    with gzip.open(p5.CLASSIFICATION) as f:
        for ref in map(json.loads, f):
            if ref["kind"] == "reference":
                pdf = ref["category"] == "file" and ".pdf" in ref["url"].lower()
                media[ref["product"]].add("pdf" if pdf else ref["category"])
    pool, stats, sample = defaultdict(list), defaultdict(Counter), {}
    seen = set()
    for k, h, _path, _ok in rows:
        mall = k.split(":")[0]
        st = stats[mall]
        if k in seen:
            continue
        seen.add(k)
        st["total"] += 1
        if k not in supported:
            st["unsupported"] += 1
        elif counts[k] != 1:
            st["multiple"] += 1
        elif k in dev or h in banned:
            st["development_or_clone"] += 1
        else:
            pool[mall].append(k)
            st["eligible"] += 1
            st["pdf_refs"] += int("pdf" in media[k])
            st["no_refs"] += int(not media[k])
    for mall, n in QUOTA.items():
        ordered = sorted(pool[mall], key=lambda k: sha256((SEED + "|" + k).encode()).digest())
        picks = [
            next((k for k in ordered if status(k)), None)
            for status in (lambda k: "pdf" in media[k], lambda k: not media[k])
        ]
        for k in dict.fromkeys(picks + ordered):
            if k and stats[mall]["selected"] < n:
                sample[k] = sorted(media[k])
                stats[mall]["selected"] += 1
    require(len(sample) == 40 and not dev.intersection(sample), "selection")
    return dict(
        seed=SEED,
        dev=sorted(dev),
        population=stats,
        sample=sample,
        originals={k: [h, path] for k, h, path, _ in rows if k in sample},
    )


FROZEN = "2ad780067479d615d9605816ff7f73374a81019dd50ade8fe297c0bbbff4e71f"
V55 = (
    b.SQL
    if b.SQL.exists()
    else ROOT.parents[1] / "ChatGPT/venfit 데이터 수집기/보관/DB_v5.5_20261224/중앙DB_v5.5.sql"
)


def hashes(selection):
    base = json.loads(d2.OUT.read_text("utf8"))["protected_before"]
    expected = base.pop(str(b.SQL))
    require(b.digest(V55) == expected, "v5.5 DDL")
    paths = set(map(Path, base)) | {
        V55,
        DDL,
        d2.OUT,
        ROOT / "package.json",
        ROOT / "package-lock.json",
        ROOT / "docs/l0_l2_completion_plan.md",
        ROOT / "검수/작업점검.md",
        p5.CLASSIFICATION,
        p5.L0 / "references.csv",
    }
    paths.update(p5.L0 / path for _, path in selection["originals"].values())
    paths.update((ROOT / "l4").glob("*.py"))
    result = {str(f): b.digest(f) for f in sorted(paths)}
    require(
        all(result[k] == v for k, v in base.items() if Path(k).parent.name == "l4"), "L4 code drift"
    )
    return result


def save(data):
    OUT.parent.mkdir(exist_ok=True)
    data["usage"] = {
        k: round(sum(x.get(k, 0) for x in data["calls"]), 9)
        for k in ("input_tokens", "output_tokens", "cached", "usd")
    }
    OUT.write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1) + "\n", encoding="utf8"
    )


def restore_cases(keys):
    remaining = list(keys)
    while remaining:
        try:
            for c in restore(remaining.copy()):
                k = remaining.pop(0)
                require(k == c.packet["source"]["listing"], "order")
                yield k, c, None
        except (ValueError, KeyError, TypeError, IndexError, AssertionError) as e:
            if not remaining:
                raise
            yield remaining.pop(0), None, repr(e)[:180]


def inspect_case(c):
    _, p, loc, omitted, _ = l4d.prepare(c, d2=True)
    req = llm.request_body(p)
    cid = p["candidate"]
    mock = dict(
        sale=dict(
            candidate_id=cid,
            status="hold",
            role="unknown",
            reason_codes=["mock_hold"],
            uncertainties=[],
            model_reference=None,
            citations=[],
            verbatim_excerpt=None,
        ),
        specs=[],
        vendors=[],
    )
    _, r = l4d.assess(c, p, mock)
    require(r["decisions"][0]["status"] == "held" and all(r["normalization"].values()), "mock hold")
    mock["sale"]["candidate_id"] = "foreign"
    require(l4d.assess(c, p, mock)[1].get("error") == "schema", "mock foreign")
    return dict(
        input=p,
        locators=loc,
        omitted=omitted,
        request_sha256=sha256(req).hexdigest(),
        schema=json.loads(req)["text"]["format"]["schema"],
        mock="pass",
    )


def offline():
    require(not OUT.exists() or not json.loads(OUT.read_text("utf8"))["calls"], "existing calls")
    sel = select()
    require(old.digest(sel) == FROZEN, "selection drift")
    data = dict(
        selection=sel,
        selection_sha256=FROZEN,
        started_at=b.now(),
        model=llm.MODEL,
        instructions=llm.D2_PROMPT,
        limits=dict(calls=40, usd=0.16, retries=0),
        protected_before=hashes(sel),
        calls=[],
        samples={},
    )
    for k, c, error in restore_cases(sel["sample"]):
        s = data["samples"][k] = {}
        if error:
            s["restore_error"] = error
        else:
            packet = c.packet
            s.update(
                packet_sha256=old.digest(packet),
                source=packet["source"],
                holds=packet["holds"],
                media_units=packet["media_units"],
                links=Counter(link_row["state"] for link_row in packet["media_links"]),
                observations=[o for o in packet["observations"] if o["kind"] == "spec"],
            )
            try:
                s.update(inspect_case(c))
            except (KeyError, ValueError, IndexError, TypeError, AssertionError) as e:
                s["contract_error"] = repr(e)[:180]
        print(
            k,
            s.get("mock") or s.get("restore_error") or s.get("contract_error"),
            len(s.get("media_units", [])),
            flush=True,
        )
    require(hashes(sel) == data["protected_before"], "protected changes")
    require(any(s.get("mock") for s in data["samples"].values()), "no valid requests")
    data["offline_passed"] = b.now()
    save(data)


REQUESTS = "8d45a4072fc952f84d9c1d8d9475f5c0e92a365529a41e435c198524ab006867"


def checked():
    a = json.loads(OUT.read_text("utf8"))
    sel = a["selection"]
    require(
        a["offline_passed"]
        and old.digest(sel) == FROZEN
        and a["model"] == llm.MODEL == "gpt-6-luna",
        "offline",
    )
    require(
        list(sel["sample"]) == list(a["samples"]) and hashes(sel) == a["protected_before"], "inputs"
    )
    require(
        old.digest({k: s.get("request_sha256") for k, s in a["samples"].items()}) == REQUESTS,
        "requests",
    )
    return a


def live(stage):
    a = checked()
    calls = a["calls"]
    requests = {
        k: llm.request_body(s["input"]) for k, s in a["samples"].items() if s.get("mock") == "pass"
    }
    for k, body in requests.items():
        s = a["samples"][k]
        require(
            k == s["input"]["source"]["listing"]
            and sha256(body).hexdigest() == s["request_sha256"],
            "request",
        )
    seen = {x["listing"] for x in calls}
    require(len(seen) == len(calls) and seen <= requests.keys(), "calls")
    if stage == "live":
        require(len(calls) >= 2 and all(x.get("valid") for x in calls[:2]), "pilot")
    key = llm.credentials()
    require(key, "credentials or model")
    for k, body in requests.items():
        if k in seen or stage == "pilot" and len(calls) >= 2:
            continue
        ceiling = llm.price(llm.D_INPUT, llm.D_OUTPUT)
        require(
            len(calls) < 40 and round(sum(x["usd"] for x in calls) + ceiling, 9) <= 0.16, "budget"
        )
        entry = dict(
            listing=k, attempt=len(calls) + 1, status="started", usd=ceiling, estimated=True
        )
        calls.append(entry)
        save(a)
        status, result = llm.send(body, key)
        entry.update(status=status, response=result)
        save(a)
        if status == "received":
            u = result["usage"]
            i, o = u["input_tokens"], u["output_tokens"]
            cached = u.get("input_tokens_details", {}).get("cached_tokens", 0)
            entry.update(
                status=result["status"],
                input_tokens=i,
                output_tokens=o,
                cached=cached,
                usd=llm.price(i, o, cached),
                estimated=False,
            )
            save(a)
            require(
                0 <= cached <= i <= llm.D_INPUT
                and 0 <= o <= llm.D_OUTPUT
                and result["model"].startswith(llm.MODEL),
                "usage or model",
            )
            texts = [
                p["text"]
                for msg in result["output"]
                for p in msg.get("content", [])
                if p["type"] == "output_text"
            ]
            if result["status"] == "completed" and len(texts) == 1:
                s = a["samples"][k]
                s["raw_response"] = texts[0]
                try:
                    s["response"] = json.loads(texts[0])
                    entry["valid"] = l4d.Draft202012Validator(s["schema"]).is_valid(s["response"])
                except ValueError:
                    entry["valid"] = False
        save(a)
        print(k, entry["status"], entry.get("valid"), a["usage"], flush=True)
        if status != "received" or stage == "pilot" and not entry.get("valid"):
            break
    require(hashes(a["selection"]) == a["protected_before"], "protection")


NODE = r"""
import {createRequire} from 'node:module'
import {readFileSync,mkdtempSync,rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {createHash} from 'node:crypto'
import assert from 'node:assert/strict'
import {load,tables,inputHash,snapshot,dump,importSql,pages} from './db_loader/load.mjs'
const {PGlite}=createRequire(import.meta.url)('@electric-sql/pglite')
const {jsonl,graph,manifest,ddl55,ddl56,usage,file}=JSON.parse(readFileSync(0,'utf8'))
const sha=s=>createHash('sha256').update(s).digest('hex')
const hash=o=>o.sha256 ?? sha(JSON.stringify(o))
const query=async(db,q)=>(await db.query(q)).rows
const schema=async db=>query(db,`SELECT c.relname,conname,contype,convalidated,pg_get_constraintdef(p.oid) AS def
 FROM pg_constraint p JOIN pg_class c ON c.oid=p.conrelid WHERE c.relnamespace='venfit'::regnamespace
 ORDER BY 1,2`)
const columns=async db=>query(db,`SELECT table_name,column_name,data_type,is_nullable,is_identity,identity_generation
 FROM information_schema.columns WHERE table_schema='venfit' ORDER BY table_name,ordinal_position`)
const counts=o=>Object.fromEntries(tables.map(t=>[t,o[t].length]))
const reverse=jsonl.trimEnd().split('\n').reverse().join('\n')+'\n'
async function run(db,ddl,modern){
  await db.exec(ddl)
  if(!jsonl){
    const empty=await snapshot(db), runs=[]
    for(const order of ['initial','repeat','reverse']){
      await assert.rejects(load(db,'',manifest),/empty JSONL/)
      assert.deepEqual(await snapshot(db),empty)
      runs.push({order,rejected:'empty JSONL',inserted:counts(empty),snapshot_sha256:hash(empty)})
    }
    return {before:counts(empty),counts:counts(empty),runs,common:hash(empty),snapshot_sha256:hash(empty)}
  }
  await db.query("INSERT INTO venfit.graph_schema_version(version_tag,schema_data) VALUES ($1,$2)",[graph,'{"isolated_test_only":true}'])
  const before=counts(await snapshot(db)), runs=[]
  let baseline
  for(const input of [jsonl,jsonl,reverse]){
    assert.equal(inputHash(input),manifest.input_sha256)
    const result=await load(db,input,manifest)
    if(!baseline && modern) await db.query("UPDATE venfit.processing_run SET llm_call_count=$1,llm_cost_usd=$2",[usage.calls,usage.cost])
    const current=await snapshot(db)
    if(baseline) assert.deepEqual(current,baseline)
    else baseline=current
    for(const t of tables) assert.equal(result.counts[t].inserted,runs.length?0:baseline[t].length-before[t])
    runs.push({...result,snapshot_sha256:hash(current),jsonl_sha256:sha(input)})
  }
  return {before,runs,counts:counts(baseline),common:hash(await snapshot(db,{legacy:true})),snapshot_sha256:hash(baseline)}
}
async function main(){
  const temp=file ? null : mkdtempSync(join(tmpdir(),'venfit-'))
  const target=file || join(temp,'seed.sql')
  let db=new PGlite()
  let legacy,primary,cons,cols,sql,engine
  try {legacy=await run(db,ddl55,false)} finally {await db.close()}
  db=new PGlite()
  try {
    primary=await run(db,ddl56,true)
    assert.equal(legacy.common,primary.common)
    assert.deepEqual(legacy.counts,primary.counts)
    engine=(await query(db,'select version() as v'))[0].v
    cons=await schema(db)
    cols=await columns(db)
    assert(cons.length && cons.every(c=>c.convalidated))
    for(const t of tables){
      for await (const page of pages(db,t,'x.*')){
        const rows=page.map(({pk,...row})=>row)
        if(!process.stdout.write(JSON.stringify([t,rows])+'\n'))
          await (await import('node:events')).once(process.stdout,'drain')
      }
    }
    sql=await dump(db,cols,target,{empty:!jsonl})
  } finally {await db.close()}
  db=new PGlite()
  try {
    await db.exec(ddl56)
    assert.deepEqual(await schema(db),cons)
    assert.deepEqual(await columns(db),cols)
    assert(Object.values(counts(await snapshot(db))).every(v=>v===0))
    await importSql(db,target)
    const restored=await snapshot(db)
    assert.deepEqual(counts(restored),primary.counts)
    assert.equal(hash(restored),primary.snapshot_sha256)
    assert.deepEqual(await schema(db),cons)
    assert.deepEqual(await columns(db),cols)
    const next={}
    for(const t of tables){
      if(!restored[t].length) continue
      const id=cols.find(c=>c.table_name===t).column_name
      const [r]=await query(db,`SELECT max(${id})+1 AS expected, nextval(pg_get_serial_sequence('venfit.${t}','${id}')) AS actual FROM venfit.${t}`)
      assert.equal(r.actual,r.expected)
      next[t]=r.actual
    }
    for(const [test,code] of [["INSERT INTO venfit.listing(source_id,source_listing_key) VALUES (-1,'bad')",'23503'],
                            ["INSERT INTO venfit.processing_run(stage,started_at) VALUES ('bad',now())",'23514'],
                            ["INSERT INTO venfit.source(source_id,source_name) OVERRIDING SYSTEM VALUE VALUES (-2,'a'),(-2,'b')",'23505']]){
      await assert.rejects(db.exec(test),e=>e.code===code)
    }
    assert.equal(hash(await snapshot(db)),primary.snapshot_sha256)
    console.log(JSON.stringify({engine,legacy,primary,rows:Object.fromEntries(tables.map(t=>[t,[]])),dump_sha256:sql,restore:{
      counts:counts(restored),snapshot_sha256:hash(restored),constraints:cons.length,
      constraints_sha256:hash(cons),columns_sha256:hash(cols),next,negative_tests:['23503','23514','23505']}}))
  } finally {await db.close();if(temp) rmSync(temp,{recursive:true})}
}
main().catch(e=>{console.error(e.message.slice(0,450),e.stack?.slice(0,700));process.exitCode=1})
"""


def database(rows, usage, file=None):
    require(
        json.loads((b.MODULES / "@electric-sql/pglite/package.json").read_text("utf8"))["version"]
        == "0.6.4",
        "PGlite",
    )
    manifest = (
        dict(
            manifest_uri=rows[0]["run"]["manifest_uri"],
            input_sha256=old.preflight(rows)["input_sha256"],
        )
        if rows
        else None
    )
    payload = dict(
        jsonl="".join(pack(r) + "\n" for r in rows),
        manifest=manifest,
        graph=b.GRAPH,
        usage=usage,
        ddl55=V55.read_text("utf8"),
        ddl56=DDL.read_text("utf8"),
        file=str(file) if file else None,
    )
    if file:
        file.parent.mkdir(exist_ok=True)
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", NODE],
        cwd=ROOT,
        env=dict(os.environ, NODE_PATH=str(b.MODULES)),
        input=pack(payload).encode(),
        capture_output=True,
    )
    require(proc.returncode == 0, proc.stderr.decode(errors="replace")[-1200:])
    *pages, summary = proc.stdout.splitlines()
    db = json.loads(summary)
    for page in pages:
        table, batch = json.loads(page)
        db["rows"][table].extend(batch)
    db.update(
        manifest=manifest, readback=b.readback(rows, db["rows"]) if rows else [], pglite="0.6.4"
    )
    if file:
        require(b.digest(file) == db["dump_sha256"], "SQL bytes")
    return db


def replay():
    a = checked()
    samples = a["samples"]
    calls = {x["listing"]: x for x in a["calls"]}
    require(
        len(calls) == len(a["calls"]) <= 40 and sum(x["usd"] for x in a["calls"]) <= 0.16, "limits"
    )
    cases = {}
    approved = {}
    for k, c, error in restore_cases(list(samples)):
        s = samples[k]
        require(not error and old.digest(c.packet) == s["packet_sha256"], "restoration drift")
        if k not in calls:
            continue
        entry = calls[k]
        require(sha256(llm.request_body(s["input"])).hexdigest() == s["request_sha256"], "request")
        if not entry.get("valid"):
            continue
        texts = [
            p["text"]
            for m in entry["response"]["output"]
            for p in m.get("content", [])
            if p["type"] == "output_text"
        ]
        require(texts == [s["raw_response"]] and json.loads(texts[0]) == s["response"], "response")
        try:
            sc, r = l4d.assess(c, s["input"], s["response"])
        except (ValueError, KeyError, IndexError, TypeError, AssertionError) as exc:
            r = {"error": repr(exc)[:180]}
        require(pack(s.get("result", r)) == pack(r), "decision drift")
        s["result"] = r
        if "error" in r:
            print(k, r, flush=True)
            continue
        require(all(r["normalization"].values()), "L2 drift")
        ok = [x for x in r["decisions"] if x["status"] == "confirmed"]
        require(
            all(x["type"] != "A" or x["status"] == "held" for x in r["decisions"]), "A protection"
        )
        print(k, r["counts"], [(x["target_type"], x["source_quote"]) for x in ok], flush=True)
        if ok:
            require(
                ok[0]["target_type"] == "sale"
                and all(x["parent_id"] == ok[0]["decision_id"] for x in ok[1:])
                and all(
                    x["quote_ok"] and not x["reasons"] and l4d.supported(x["proposal"]) for x in ok
                ),
                "confirmation",
            )
            cases[k] = c
            approved[k] = sc, r, ok
    a.setdefault("finished_at", b.now())
    save(a)
    base = "s3://venfit-l4e-test/run/"
    run = dict(
        stage="L4",
        started_at=a["started_at"],
        finished_at=a["finished_at"],
        manifest_uri=base + "manifest.json",
        result_uri=base + "confirmed.jsonl",
    )
    times = b.timestamps(cases)
    rows = []
    for k, (sc, r, ok) in approved.items():
        src = sc.packet["source"]
        h = src["sha256"]
        (captured,) = times[k, h]
        row = old.phase6(
            sc,
            r,
            run,
            b.GRAPH,
            {h: dict(s3_uri=base + src["revision"] + "/" + h, captured_at=captured)},
        )
        (item,) = row["items"]
        require(
            item["item_ref"] == ok[0]["decision_id"]
            and item["raw_model_name"] == ok[0]["source_quote"]
            and sorted(x["observation_id"] for x in ok[1:])
            == sorted(x["evidence_ref"] for x in item["specs"] + item["suppliers"]),
            "confirmed only",
        )
        rows.append(row)
    a["phase6_packets"] = rows
    save(a)
    cost = None if any(e["estimated"] for e in calls.values()) else a["usage"]["usd"]
    db = database(rows, dict(calls=len(calls), cost=cost), DUMP)
    if rows:
        keys = dict(
            processing_run="stage manifest_uri",
            graph_schema_version="version_tag",
            source="source_name",
            listing="source_id source_listing_key",
            listing_item="listing_id raw_model_name raw_configuration",
            evidence="source_id listing_item_id s3_uri locator",
            vendor="run_id evidence_id vendor_name",
            source_vendor="source_id raw_vendor_name raw_registration_no",
            supply_relation="listing_item_id run_id source_vendor_id role_code site_id",
            product_spec="listing_item_id run_id graph_schema_version_id spec_name",
        )
        db["duplicates"] = {
            t: len(rs) - len({tuple(x[k] for k in keys[t].split()) for x in rs})
            for t, rs in db["rows"].items()
        }
        require(
            not any(db["duplicates"].values())
            and len(db["rows"]["listing_item"]) == len(rows)
            and len(db["rows"]["evidence"]) == sum(len(ok) for _, _, ok in approved.values()),
            "load counts",
        )
    else:
        require(not any(db["primary"]["counts"].values()), "nonempty")
        db["duplicates"] = db["primary"]["counts"]
        prior = json.loads(d2.OUT.read_text("utf8"))
        control = database(
            prior["phase6_packets"], dict(calls=len(prior["calls"]), cost=prior["usage"]["usd"])
        )
        require(
            control["primary"]["counts"]
            == {t: len(rs) for t, rs in prior["database"]["rows"].items()},
            "D2 control",
        )
        a["l4d2_control_only"] = {
            k: control[k] for k in ("legacy", "primary", "restore", "dump_sha256")
        }
    a["database"] = db
    print(db["restore"])
    after = hashes(a["selection"])
    a["protected_changes"] = [k for k, v in a["protected_before"].items() if after.get(k) != v]
    save(a)
    require(not a["protected_changes"], "changes")


def ratio(n, d):
    return dict(n=n, d=d, rate=n / d if d else None)


def metrics(a, keys):
    items = [a["samples"][k] for k in keys]
    calls = [x for x in a["calls"] if x["listing"] in keys]
    n = len(keys)
    valid = [s["result"]["decisions"] for s in items if "decisions" in s.get("result", {})]
    rows = [r for group in valid for r in group]
    restored = sum("packet_sha256" in s for s in items)
    ok = sum(x.get("valid", False) for x in calls)
    confirmed = [r for r in rows if r["status"] == "confirmed"]
    summary = dict(
        selected=n,
        phase5a=ratio(restored, n),
        restore_failed=ratio(n - restored, n),
        d2_ready=ratio(sum("mock" in s for s in items), n),
        processed=ratio(len(valid), n),
        api_success=ratio(ok, len(calls)),
        api_failed=ratio(len(calls) - ok, len(calls)),
        api_coverage=ratio(ok, n),
        api_skipped=n - len(calls),
        holds=sum(bool(s.get("holds")) for s in items),
        source_A=sum(x["type"] == "A" for x in rows),
        by_target={},
    )
    for target in ("sale", "spec_assignment", "supplier"):
        rs = [r for r in rows if r["target_type"] == target]
        held = [r for r in rs if r["status"] == "held"]
        yes = [r for r in rs if r["status"] == "confirmed"]
        summary["by_target"][target] = dict(
            candidates=len(rs),
            confirmed=len(yes),
            held=len(held),
            excluded=sum(x["status"] == "excluded" for x in rs),
            rate=ratio(len(yes), len(rs)),
            proposals=Counter(x["proposal"]["status"] for x in rs),
            first=Counter(x["reasons"][0] for x in held),
            all=Counter(y for x in held for y in x["reasons"]),
            posts=sum(any(x["target_type"] == target for x in group) for group in valid),
        )
    sales = summary["by_target"]["sale"]["confirmed"]
    summary.update(sale_per_selected=ratio(sales, n), sale_per_processed=ratio(sales, len(valid)))
    for t in ("spec_assignment", "supplier"):
        summary[t + "_per_item"] = ratio(
            len({x["parent_id"] for x in confirmed if x["target_type"] == t}), sales
        )
    specs = [x for x in rows if x["target_type"] == "spec_assignment"]
    summary["unsupported_units"] = Counter(
        u
        for x in specs
        if "unsupported_unit" in x["reasons"]
        for u in x["observation"]["l2"]["raw_units"]
    )
    summary["unsupported_expressions"] = Counter(
        x["proposal"]["raw_value"] for x in specs if "unsupported_expression" in x["reasons"]
    )
    summary["load"] = dict(posts=0, items=0, counts=a["database"]["primary"]["counts"])
    return summary


def summarize(a):
    require(
        a["phase6_packets"] == [] and not any(a["database"]["primary"]["counts"].values()),
        "review scope",
    )
    a["metrics"] = {
        mall: metrics(a, [k for k in a["samples"] if mall == "total" or k.startswith(mall + ":")])
        for mall in ["total", *QUOTA]
    }
    a["confirmed_review"] = dict(
        rows=[], match=0, misattributed=0, hallucination=0, unknown=0, precision=None
    )
    a["media_summary"] = {}
    for key in ("body_checked", "l1_only"):
        groups = Counter(s["media_review"][key] for s in a["samples"].values())
        n = groups.total()
        yes = groups[3] + groups[4] + groups[5]
        a["media_summary"][key] = dict(
            counts={i: groups[i] for i in range(1, 8)},
            all=ratio(yes, n),
            known=ratio(yes, n - groups[7]),
            unknown=ratio(groups[7], n),
            bounds=[yes / n, (yes + groups[7]) / n],
        )
    a["requests_sha256"] = REQUESTS
    a["script_sha256"] = b.digest(Path(__file__))
    require(b.digest(DUMP) == a["database"]["dump_sha256"], "dump drift")
    save(a)


if __name__ == "__main__":
    stage = sys.argv[1]
    if stage == "offline":
        offline()
    elif stage in ("pilot", "live"):
        live(stage)
    elif stage == "replay":
        replay()
        data = checked()
        if all("media_review" in s for s in data["samples"].values()):
            summarize(data)
    else:
        raise SystemExit("offline | pilot | live | replay")
