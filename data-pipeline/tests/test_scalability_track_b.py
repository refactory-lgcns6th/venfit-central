"""Track B. Local SQL and generated keys only, no credentials or transport."""

import json
import random
import subprocess
import unittest
from copy import deepcopy
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from entity_resolution import resolve as er
from pipeline import run_continuous as p
from pipeline.archive_profile import archive_only


def exhaustive(groups):
    aliases = {frozenset(map(er.core, line.split())) for line in er.ALIASES.splitlines()}
    for a, b in combinations(sorted(groups), 2):
        if frozenset((a, b)) in aliases:
            yield a, b, "transliteration"
        elif a in er.GENERIC or b in er.GENERIC or len(a) < 3 or len(b) < 3:
            continue
        elif (
            b.startswith(a)
            or (a.endswith(b) and not a.isascii())
            or (b.endswith(a) and not b.isascii())
        ):
            yield a, b, "contained_name"
        elif a[0] == b[0] and SequenceMatcher(None, a, b).ratio() >= 0.8:
            yield a, b, "similar_spelling"


def node(code, *args):
    script = (
        r"""
import {createRequire} from 'node:module'
import {readFileSync} from 'node:fs'
import assert from 'node:assert/strict'
import {snapshot,dump,importSql,identities,pages,tables,incremental} from './db_loader/load.mjs'
const {PGlite} = createRequire(import.meta.url)('@electric-sql/pglite')
const [ddl,...args] = process.argv.slice(1)
"""
        + code
    )
    return json.loads(
        subprocess.check_output(
            ["node", "--input-type=module", "-e", script, er.DDL, *args],
            cwd=p.ROOT,
            env=p.node_env(),
        )
    )


class Scalability(unittest.TestCase):
    def test_blocking(self):
        keys = {"", "현대", "hyundai", "abc", "abcz", "가abc", "가abcdef", "def", "나가abc"}
        rng = random.Random(42)
        for _ in range(300):
            keys.add("a" + "".join(rng.choices("abcd", k=rng.randrange(2, 11))))
        groups = {key: [dict(reg="123-45" if key in ("abc", "def") else None)] for key in keys}
        groups["abc"].append(dict(reg="12345"))
        self.assertEqual(list(exhaustive(groups)), list(er.vendor_candidates(groups)))

    def test_scale(self):
        for n in (6600, 66000):
            rng = random.Random(42)
            keys = {rng.randbytes(8).hex(): [] for _ in range(n)}
            self.assertEqual(len(keys), n)
            stats = {}
            start = perf_counter()
            matches = list(er.vendor_candidates(keys, stats))
            print(
                "blocking",
                n,
                stats,
                "matches",
                len(matches),
                "seconds",
                round(perf_counter() - start, 3),
            )
            self.assertLess(stats["comparisons"], n * (n - 1) // 200)

    def test_stream_limit(self):
        result = node(r"""
let peak = 0
const fake = {async query(sql,[last=0]) {
  const n = Math.min(256, 66000-last)
  assert(sql.includes('ORDER BY evidence_id LIMIT 256'))
  assert(!last || sql.includes('evidence_id > $1'))
  peak = Math.max(peak,process.memoryUsage().heapUsed)
  return {rows:Array.from({length:n},(_,i)=>({pk:last+i+1,line:'x'.repeat(8192)}))}
}}
const result=await snapshot(fake,{names:['evidence']})
assert.equal(result.evidence.length,66000)
console.log(JSON.stringify({peak,sha:result.sha256}))
""")
        print("synthetic snapshot", result)
        self.assertLess(result["peak"], 256 * 1024 * 1024)

    @archive_only
    def test_v7(self):
        approved = p.v.read(p.ROOT / "validation/v5.6_final_er_v7/final_er_v7_results.json")
        seed = p.ROOT / "outputs/v5.6_final_er_v7" / er.SQL.name
        with TemporaryDirectory() as tmp:
            phase = Path(tmp) / er.SEED.name
            result = node(
                r"""
const [file,target]=args, stats={}, db=new PGlite()
await db.exec(readFileSync(ddl,'utf8'))
await importSql(db,file,stats)
const full=await snapshot(db,{names:[...tables,'product']})
const rows=Object.values(full).reduce((sum,t)=>sum+t.length,0)
await db.exec(`UPDATE venfit.listing_item SET product_id=NULL;
 UPDATE venfit.supply_relation SET vendor_id=NULL; UPDATE venfit.source_vendor SET vendor_id=NULL;
 DELETE FROM venfit.vendor; DELETE FROM venfit.product;`)
const raw=await snapshot(db)
const cols=(await db.query(`SELECT * FROM information_schema.columns
 WHERE table_schema='venfit' ORDER BY table_name,ordinal_position`)).rows
const hash=await dump(db,cols,target)
const chunked=await dump(db,cols,target+'.chunks',{chunked:true})
await db.close()
const fresh=new PGlite()
await fresh.exec(readFileSync(ddl,'utf8'))
await importSql(fresh,target+'.chunks',stats)
assert.equal((await snapshot(fresh)).sha256,raw.sha256)
const {vendors,items}=await identities(fresh)
console.log(JSON.stringify({stats,rows,chunked,full:full.sha256,raw:raw.sha256,hash,vendors,items}))
await fresh.close()
""",
                seed,
                phase,
            )
            vendors, items = result.pop("vendors"), result.pop("items")
            print("v7", result)
            self.assertEqual(result["rows"], 59367)
            self.assertEqual(result["full"], approved["comparison"]["final_sha256"])
            self.assertEqual(result["raw"], approved["phase6"]["runs"][0]["snapshot_sha256"])
            self.assertEqual(result["hash"], approved["sha256"][phase.name])
            self.assertEqual((len(vendors), len(items)), (701, 6018))
            old_v, old_i = deepcopy(vendors), deepcopy(items)
            with patch.object(er, "vendor_candidates", exhaustive):
                old = er.resolve(old_v, old_i)
            stats = {}
            blocked = er.vendor_candidates

            def measure(groups):
                stats["keys"] = len(groups)
                return blocked(groups, stats)

            with patch.object(er, "vendor_candidates", measure):
                self.assertEqual(er.resolve(vendors, items), old)
            print("v7 candidates", stats)
            self.assertEqual((vendors, items), (old_v, old_i))
            for name, group, count in (("vendor", vendors, 662), ("product", items, 6015)):
                self.assertEqual(er.summarize(group)["after"], count)
                self.assertEqual(er.summarize(group), approved[name])
            regenerated = Path(tmp) / er.SQL.name
            with regenerated.open("w", encoding="utf8", newline="\n") as out:
                er.make_sql(phase, vendors, items, out)
            self.assertEqual(er.digest(regenerated), er.digest(seed))

    @archive_only
    def test_incremental(self):
        with p.m.PACKETS.open(encoding="utf8") as stream:
            first = json.loads(next(stream))
        item = first["items"][0]
        first["items"] = [item]
        proof = next(e for e in item["evidence"] if e["ref"] == item["evidence_ref"])
        proof["excerpt"] = "quote ' and backslash \\\r\n); \nINSERT INTO venfit.bad\n끝"
        item.update(
            evidence=[proof],
            specs=[],
            raw_model_name="ABC-123",
            suppliers=[
                dict(
                    raw_vendor_name="Venfit Inc.",
                    decision="confirmed",
                    evidence_ref=proof["ref"],
                    role_code="manufacturer",
                )
            ],
        )
        changed = deepcopy(first)
        changed["source"].update(revision="a" * 64, sha256="b" * 64)
        extra = dict(proof, ref="more", observation_id="more", locator="more", excerpt="blue")
        changed["items"][0]["evidence"].append(extra)
        changed["items"][0]["specs"].append(
            dict(
                decision="confirmed",
                evidence_ref="more",
                observation_id="more",
                product_spec=dict(
                    spec_name="Color",
                    raw_value="blue",
                    spec_type="text",
                    spec_data=dict(value="blue"),
                ),
            )
        )
        new = deepcopy(first)
        new["source"].update(listing_id="another", url="https://example.test/another")
        args = SimpleNamespace(
            pilot20=False,
            pg_url=None,
            release_dump=False,
            verify=False,
            offline_verify=False,
            resolve_entities=True,
            aliases=None,
        )
        ledger = SimpleNamespace(args=args, total=0, nano=0)
        with TemporaryDirectory() as tmp:
            seed = Path(tmp) / er.SEED.name

            def submit(*rows):
                return p.database(rows, seed, ledger)

            initial = submit(first)
            self.assertEqual(initial["er"], "rebuilt")
            self.assertFalse(seed.exists())
            repeat = submit(first)
            self.assertEqual(repeat["primary"]["counts"], initial["primary"]["counts"])
            self.assertEqual(
                (repeat["packets"], repeat["primary"]["runs"], repeat["er"]), (0, [], "reused")
            )
            updated = submit(changed)
            self.assertEqual(updated["er"], "reused")
            self.assertEqual(updated["primary"]["counts"]["product_spec"], 1)
            conflict = deepcopy(first)
            conflict["items"][0]["evidence"][0]["excerpt"] = "conflict"
            args.verify = True
            final = submit(changed, new)
            self.assertEqual((final["packets"], final["skipped"], final["er"]), (1, 1, "rebuilt"))
            self.assertTrue(final["verified"])
            self.assertEqual(final["primary"]["counts"]["processing_run"], 3)
            self.assertEqual(final["primary"]["counts"]["listing_item"], 2)
            third = deepcopy(new)
            third["source"]["listing_id"] = "third"
            with self.assertRaisesRegex(ValueError, "incremental load"):
                submit(third, conflict)
            result = node(
                r"""
const db = new PGlite(args[0])
const {rows:links}=await db.query('SELECT * FROM continuous.links ORDER BY kind,id')
const {rows:packets}=await db.query('SELECT * FROM continuous.packet ORDER BY run_id,position')
const before=await snapshot(db)
const fresh=new PGlite()
await fresh.exec(readFileSync(ddl,'utf8'))
await fresh.query('INSERT INTO venfit.graph_schema_version(version_tag,schema_data) VALUES ($1,$2)',
 [JSON.parse(packets[0].packet).graph_version_tag,'{"isolated_test_only":true}'])
const {load,inputHash}=await import('./db_loader/load.mjs')
for (const {packet} of packets) {
  const {run}=JSON.parse(packet)
  await load(fresh,packet,{manifest_uri:run.manifest_uri,input_sha256:inputHash(packet)})
  await fresh.query('UPDATE venfit.processing_run SET llm_cost_usd=0')
}
assert.equal((await snapshot(fresh)).sha256,before.sha256)
console.log(JSON.stringify({links,...await identities(fresh)}))
await fresh.close()
await db.close()
""",
                str(seed.parent / "pglite"),
            )
            er.resolve(result["vendors"], result["items"])
            expected = [
                dict(kind=kind, id=x["id"], master=x["master"])
                for kind, group in (("product", "items"), ("vendor", "vendors"))
                for x in result[group]
            ]
            self.assertEqual(result["links"], expected)
            print("incremental", final["snapshot_sha256"], final["dump_sha256"], expected)
