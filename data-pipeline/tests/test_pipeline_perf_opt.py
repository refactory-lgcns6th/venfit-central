"""Offline parity checks against the handoff snapshots."""

import json
import random
import sqlite3
import subprocess
import time
import unittest
from collections import Counter, defaultdict
from types import SimpleNamespace
from unittest.mock import patch

from pipeline import run_continuous as p
from pipeline.archive_profile import archive_only


class Evidence(unittest.TestCase):
    @archive_only
    def test_pglite(self):
        with p.m.PACKETS.open(encoding="utf8") as stream:
            row = json.loads(next(stream))
        item = row["items"][0]
        item.update(specs=[], suppliers=[])
        item["evidence"] = [e for e in item["evidence"] if e["ref"] == item["evidence_ref"]]
        row["items"] = [item]
        row["source"]["mall"] = "offline-test"
        row["run"]["manifest_uri"] = "s3://offline/manifest.json"
        node = r"""
import {createRequire} from 'node:module'
import {readFileSync} from 'node:fs'
import {createHash} from 'node:crypto'
import assert from 'node:assert/strict'
import {load,inputHash,tables} from './db_loader/load.mjs'
const {PGlite} = createRequire(import.meta.url)('@electric-sql/pglite')
const db = new PGlite()
const read = file => readFileSync(file,'utf8')
const hash = rows => createHash('sha256').update(JSON.stringify(rows)).digest('hex')
const query = async sql => (await db.query(sql)).rows
const row = JSON.parse(read(0))
const evidence = row.items[0].evidence[0]
const keys = ['source_id','listing_item_id','s3_uri','locator']
const fields = [...keys,'source_url','captured_at','excerpt']
const old = sql => sql.replaceAll(' = $',' IS NOT DISTINCT FROM $')
let lookup
function submit(legacy, nullItem=false) {
  const jsonl = JSON.stringify(row)+'\n'
  const wrapper = {transaction: fn => db.transaction(tx => fn({async query(sql,values) {
    if (sql.includes('FROM venfit.evidence WHERE')) {
      if (nullItem) assert.ok(sql.includes('listing_item_id IS NULL AND s3_uri = $2'))
      else lookup = sql
      if (legacy) sql = old(sql)
    }
    const result = await tx.query(sql,values)
    // A real listing item always has an ID. Exercise the nullable lookup explicitly.
    if (nullItem && sql.includes('FROM venfit.listing_item WHERE')) result.rows[0].listing_item_id = null
    return result
  }}))}
  return load(wrapper,jsonl,{manifest_uri:row.run.manifest_uri,input_sha256:inputHash(jsonl)})
}
async function snapshot() {
  const data = {}
  for (const t of tables) data[t] = await query('SELECT * FROM venfit.'+t+' ORDER BY 1')
  return hash(data)
}
const ddl = read(process.argv[1])
await db.exec(ddl)
const hashes = []
for (const legacy of [true,false]) {
  await db.exec('TRUNCATE '+tables.map(t=>'venfit.'+t).join(',')+' RESTART IDENTITY CASCADE')
  evidence.excerpt = null
  assert.equal((await submit(legacy)).counts.evidence.inserted,1)
  const initial = await snapshot()
  const {counts} = await submit(legacy)
  assert.equal(counts.evidence.reused,1)
  assert.ok(Object.values(counts).every(x=>!x.inserted))
  evidence.excerpt = 'conflict'
  await assert.rejects(submit(legacy),/conflict evidence/)
  assert.equal(await snapshot(),initial)
  hashes.push(initial)
  evidence.excerpt = null
  await db.exec('INSERT INTO venfit.evidence ('+fields+') SELECT '+fields+' FROM venfit.evidence')
  await assert.rejects(submit(legacy),/ambiguous evidence/)
}
assert.equal(hashes[0],hashes[1])
assert.ok(lookup.includes(keys.map((k,i)=>k+' = $'+(i+1)).join(' AND ')))
await db.exec('UPDATE venfit.evidence SET listing_item_id=NULL WHERE evidence_id=1')
assert.equal((await submit(false,true)).counts.evidence.reused,1)
await db.exec('TRUNCATE '+tables.map(t=>'venfit.'+t).join(',')+' RESTART IDENTITY CASCADE')
await db.exec(read('outputs/v5.6_final_er_v7/venfit_dev_seed_v5.6_er.sql'))
await db.exec('ANALYZE venfit.evidence')
const sample = await query('SELECT * FROM venfit.evidence ORDER BY evidence_id DESC LIMIT 100')
for (const sql of [old(lookup),lookup]) {
  const plan = await db.query('EXPLAIN '+sql, fields.map(k=>sample[0][k]))
  console.log(plan.rows.slice(0,2))
}
async function bench(sql) {
  const start = performance.now()
  const rows = await db.transaction(async tx => {
    const out = []
    for (const r of sample) out.push((await tx.query(sql,fields.map(k=>r[k]))).rows)
    return out
  })
  console.log('evidence ms',performance.now()-start,hash(rows))
  assert.equal(rows.length,100)
  return rows
}
assert.deepEqual(await bench(old(lookup)),await bench(lookup))
// Compare every key as a self-join. The redundant NOT NULL locator equality
// gives the legacy query a hash-join key without excluding any matches.
async function all(sql) {
  const join = sql.split(' WHERE ')[1].split(' LIMIT')[0]
    .replace(/\$(\d+)/g,(_,i)=>'a.'+fields[i-1])
    .replace(/(^| AND )(\w+)/g,'$1b.$2')
  return query(`SELECT a.evidence_id AS probe,b.*,
    (b.source_url IS NOT DISTINCT FROM a.source_url AND b.captured_at IS NOT DISTINCT FROM a.captured_at
     AND b.excerpt IS NOT DISTINCT FROM a.excerpt) AS matches
    FROM venfit.evidence a JOIN venfit.evidence b ON a.locator=b.locator AND ${join}
    ORDER BY a.evidence_id,b.evidence_id`)
}
const before = await all(old(lookup)), after = await all(lookup)
assert.equal(new Set(before.map(x=>x.probe)).size,24236)
assert.equal(hash(before),hash(after))
console.log('v7',after.length,hash(after),'reload',hashes[0])
await db.close()
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node, str(p.v.prior.DDL)],
            cwd=p.ROOT,
            env=p.node_env(),
            input=p.encode(row),
            stderr=subprocess.PIPE,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf8", "replace")[-1800:])


bridge = p.m.bridge
LEGACY = """
SELECT r.snapshot,r.listing,r.parent_sha256,json_extract(r.candidates,'$[0].url') AS url,
       r.candidates,r.ref,r.id,r.media_sha256,u.observation_id,json_extract(r.classification,'$.area')
FROM media_references r JOIN media_reference_units u ON r.id=u.reference_id
WHERE r.link_state='단일 후보' AND json_array_length(r.candidates)=1
  AND json_extract(r.candidates,'$[0].listing')=r.listing
  AND json_extract(r.candidates,'$[0].sha256')=r.parent_sha256
  AND r.parent_sha256<>'' AND json_extract(r.candidates,'$[0].url') IS NOT NULL
  AND (:listing IS NULL OR r.listing=:listing)
  AND (:sha256 IS NULL OR r.parent_sha256=:sha256)
  AND (:url IS NULL OR json_extract(r.candidates,'$[0].url')=:url)
ORDER BY r.snapshot,r.listing,r.parent_sha256,url,u.observation_id,r.id
"""


def packets():
    with p.m.PACKETS.open(encoding="utf8") as stream:
        return list(map(json.loads, stream))


class Media(unittest.TestCase):
    @archive_only
    def test_all_links_and_frames(self):
        rows = packets()
        keys = [p.version(row["source"]) for row in rows]
        self.assertEqual(len(set(keys)), 3500)
        sample = random.Random(20261226).sample(keys, 100)
        grouped = defaultdict(list)
        with bridge.media_db() as db:
            for r in db.execute(LEGACY, dict(listing=None, sha256=None, url=None)):
                grouped[r[1:4]].append(tuple(r))
            self.assertEqual(
                [tuple(r) for r in bridge.links(db)],
                [r for group in grouped.values() for r in group],
            )
        expected = [grouped.get(key, []) for key in sample]
        self.assertEqual(
            p.v.digest(expected), "7617f983d2a3f38768648afd6ac2b064f3f9bb79681f0f534179b450cfd15809"
        )
        start = time.perf_counter()
        with bridge.media_db(indexed=True) as db:
            ready = time.perf_counter()
            actual = [[tuple(r) for r in bridge.links(db, *key)] for key in sample]
            print("media index / 100 s", ready - start, time.perf_counter() - ready)
            self.assertEqual(expected, actual)
            posts = total = 0
            for key in keys:
                result = [tuple(r) for r in bridge.links(db, *key)]
                self.assertEqual(result, grouped.get(key, []))
                posts += bool(result)
                total += len(result)
            self.assertEqual((posts, total), (1117, 15250))
        start = time.perf_counter()
        with patch.object(bridge, "load_media", wraps=bridge.load_media) as load:
            index = p.media_index()
            images = [f for row in rows for f in p.frames(row, index)]
            load.assert_called_once_with()
        print("bulk frames s", time.perf_counter() - start)
        history = p.v.read(p.vision.OUT)["frames"]
        self.assertEqual(len(images), 549)
        self.assertEqual({f"{f['listing']}/{f['id']}/1": f for f in images}, history)
        with bridge.media_db(indexed=True) as db:
            for row in rows:
                self.assertEqual(list(p.frames(row, index)), list(p.frames(row, db=db)))

    def test_version_and_ambiguous_empty_group(self):
        src = dict(listing="k", sha256="s", url="u", revision="r")
        row = dict(source=src, items=[])
        ver = dict(url="u", document_revision="r")
        index = {("k", "s"): [(ver, [{"id": 1}])]}
        self.assertEqual(len(list(p.frames(row, index))), 1)
        for name in src:
            self.assertFalse(list(p.frames(dict(row, source=dict(src, **{name: "wrong"})), index)))
        index["k", "s"].append((ver, []))
        self.assertFalse(list(p.frames(row, index)))

    @archive_only
    def test_reused_before_lookup(self):
        import io

        k = next(iter(p.v.read(p.vision.OUT)["frames"].values()))["listing"]
        s = p.batch.fetch(p.batch.INPUT, p.references()[k])
        source = SimpleNamespace(open=lambda **kw: io.StringIO(p.pack(s)))
        with (
            patch.object(p, "frames", side_effect=AssertionError),
            patch.object(bridge, "media_db", side_effect=AssertionError),
        ):
            self.assertEqual(p.continuous(None, source), {})


class Vision(unittest.TestCase):
    @archive_only
    def test_history(self):
        history = p.v.read(p.vision.OUT)
        by_frame = defaultdict(list)
        for result in history["results"].values():
            for d in result["decisions"]:
                by_frame[d["frame"]].append(d)
        prior = {p.m.listing(row): p.existing(row) for row in packets()}
        for k, d in p.m.accepted(p.v.read(p.m.OUT)["results"]):
            prior[k].append((d["candidate"]["parent"], d["normalization"]["product_spec"]))
        self.assertEqual(len(history["frames"]), 549)
        self.assertEqual(sum(map(len, by_frame.values())), 7717)
        for cross in (False, True):
            ledger = SimpleNamespace(config={"cross": cross}, chunk_size=p.VISION_CHUNK)
            requests = []
            report = Counter()
            initial = 0
            for name, f in history["frames"].items():
                ds = by_frame[name]
                old = prior[f["listing"]]
                reviews = {d["candidate"]["id"]: d["review"] for d in ds}
                rows = [d["candidate"] for d in ds]
                for d in ds:
                    c, r = d["candidate"], d["review"]
                    if p.route(p.exclude(f, c, old, r) or p.gate(f, c, r)[0], cross):
                        report[name] += 1

                def mock_read(
                    ledger,
                    frame,
                    candidates,
                    stage,
                    escalate,
                    *,
                    requests=requests,
                    reviews=reviews,
                ):
                    if stage != "vision.reread":
                        self.assertTrue(escalate)
                        requests.append([c["id"] for c in candidates])
                    return {c["id"]: reviews[c["id"]] for c in reversed(candidates)}, "review"

                ledger.request = lambda *args, rows=rows: (rows, "extract")
                before = len(requests)
                with (
                    patch.object(p.vision, "request", return_value={}),
                    patch.object(p, "reread", mock_read),
                ):
                    actual = p.read_frame(ledger, f, old)
                frame = dict(
                    f,
                    multi_model=len({p.vision.compact(c["model"]) for c in rows if c["model"]}) > 1,
                )
                eligible = [c for c in rows if not p.exclude(frame, c, old)]
                initial += bool(eligible)
                pending = []
                for j, (c, d) in enumerate(zip(rows, actual, strict=True)):
                    r = reviews[c["id"]] if c in eligible else None
                    reason = p.exclude(frame, c, old, r) or p.gate(frame, c, r)[0]
                    expected = dict(
                        index=j,
                        candidate=c,
                        frame=name,
                        first="extract",
                        second="review" if eligible else None,
                        prior_review=r,
                        review=r,
                        baseline=reason,
                        reason=reason,
                        status="held",
                    )
                    if p.route(reason, cross):
                        pending.append(c["id"])
                        reason, norm = p.gate(frame, c, r)
                        expected.update(reason=reason, cross_result=reason, escalation="review")
                    if reason == "confirmed":
                        expected.update(status=reason, normalization=p.gate(frame, c, r)[1])
                    self.assertEqual(d, expected)
                self.assertEqual(
                    requests[before:], [pending[i : i + 25] for i in range(0, len(pending), 25)]
                )
            print(
                "cross / report cells, chunks / runtime cells, chunks / first reviews",
                cross,
                sum(report.values()),
                sum((n + 24) // 25 for n in report.values()),
                sum(map(len, requests)),
                len(requests),
                initial,
            )
            self.assertEqual(
                (sum(report.values()), len(report)), (3641, 229) if cross else (3082, 205)
            )
            self.assertEqual(
                (sum(map(len, requests)), len(requests)), (3645, 290) if cross else (3091, 257)
            )

    def test_partial_and_recovery(self):
        f = dict(
            listing="x",
            id=1,
            flags=dict(drawing=False, shared=False),
            anchors=[["0", "AA", "X", None]],
        )
        rows = [
            dict(
                id=str(i),
                row="Height",
                column="AA",
                parent="0",
                model="AA",
                spec_name="Height",
                raw_value="25",
                raw_unit="mm",
                component="",
                condition="",
                quantity="length",
            )
            for i in range(6)
        ]

        def review(i, verdict="confirm"):
            return dict(
                {k: rows[int(i)][k] for k in ["id", *p.vision.KEYS]},
                scope="product",
                reason="table",
                verdict=verdict,
            )

        args = SimpleNamespace(
            offline_verify=False,
            escalation_model="gpt-6.1-test",
            cross_check=True,
            pilot20=False,
            rates=[1000, 5000, 50],
            max_calls=20,
            max_usd=2,
            vision_chunk_size=4,
        )
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        trace = []

        def send(wire, key):
            req = json.loads(wire)
            payload = json.loads(req["input"][0]["content"][0]["text"])
            ids = "".join(loc["id"] for loc in payload.get("locations", []))
            high = req["model"] != p.m.MODEL
            trace.append((high, ids))
            if not ids:
                result = rows
            elif ids == "012345":
                result = [review(i, "hold" if i in "012" else "confirm") for i in ids]
            elif high and ids == "0123":
                # 0 valid, 1 missing, 2 malformed, 3 duplicated. Unknown ID must not be used.
                result = [
                    review("0"),
                    {"id": "2"},
                    review("3"),
                    review("3"),
                    dict(review("0"), id="other"),
                ]
            elif high and ids == "45":
                result = None
            else:
                result = [
                    review(i, "hold" if i == "4" or (not high and i == "1") else "confirm")
                    for i in reversed(ids)
                ]
            text = p.pack(dict(rows=result)) if result else "{"
            return "received", dict(
                model=req["model"],
                status="completed",
                usage=dict(input_tokens=30, output_tokens=50),
                output=[dict(content=[dict(type="output_text", text=text)])],
            )

        image = SimpleNamespace(suffix=".jpg", read_bytes=lambda: b"mock")
        with (
            patch.object(p, "protected", return_value={}),
            patch.object(p.vision.pilot, "original", return_value=image),
            patch.object(p.v.llm, "credentials", return_value="mock"),
            patch.object(p.v.llm, "send", send),
        ):
            actual = p.read_frame(p.Ledger(db, args), f, [])
            self.assertEqual(
                trace,
                [
                    (False, ""),
                    (False, "012345"),
                    (True, "0123"),
                    (True, "1"),
                    (True, "2"),
                    (True, "3"),
                    (True, "45"),
                    (True, "4"),
                    (True, "5"),
                    (False, "012"),
                ],
            )
            self.assertEqual(
                [d["status"] for d in actual],
                ["confirmed", "held", "confirmed", "confirmed", "held", "confirmed"],
            )
            self.assertEqual([d["index"] for d in actual if "recovery_hash" in d], [0, 1, 2])
            self.assertEqual(len({d["escalation"] for d in actual}), 6)
            args.offline_verify = True
            self.assertEqual(p.read_frame(p.Ledger(db, args), f, []), actual)
            self.assertEqual(len(trace), 10)
