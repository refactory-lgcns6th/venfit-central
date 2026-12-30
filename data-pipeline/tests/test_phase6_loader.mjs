import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { createHash } from 'node:crypto'
import { readFileSync, readdirSync, mkdirSync, writeFileSync } from 'node:fs'
import { load, inputHash, tables } from '../db_loader/load.mjs'

const { PGlite } = createRequire(import.meta.url)('@electric-sql/pglite')
const sqlPath = '../중앙DB_v5.5.sql'
const packetPath = 'validation/phase5a/phase5a_results.json'
const sha = path => createHash('sha256').update(readFileSync(path)).digest('hex')
const prior = JSON.parse(readFileSync(packetPath, 'utf8'))
const jsonl = rows => rows.map(r => JSON.stringify(r)).join('\n') + '\n'
const manifest = rows => ({manifest_uri: rows[0].run.manifest_uri, input_sha256: inputHash(jsonl(rows))})
const submit = (db, rows, m = manifest(rows)) => load(db, jsonl(rows), m)

function protectedFiles() {
  const files = new Set(['validation/phase5/phase5_results.json', packetPath,
    'docs/phase5/phase5_report.md', 'docs/phase5a/phase5a_report.md', 'requirements.txt'])
  for (const dir of ['scripts','tests','media_l1','parsers','l2','mappings','schemas']) {
    for (const path of readdirSync(dir, {recursive: true})) {
      if (/\.(py|json|yaml)$/.test(path)) files.add(dir + '/' + path)
    }
  }
  const local = Object.fromEntries([...files].map(p => [p, sha(p)]))
  const baseline = Object.entries(prior.protection.after)
  for (const [p, expected] of baseline) assert.equal(sha(p), expected, p)
  return {phase5a_baseline: baseline.length, local}
}

function sample(id) {
  return prior.sample.find(s => s.source.listing === id)
}

function fixture(id, model, runName = 'run-1') {
  const {mall, listing_id, url, revision, sha256} = sample(id).source
  const root = `s3://phase6-test/${runName}`
  const row = {
    schema_version: 'phase6-l4-1.0',
    run: {stage: 'L4', manifest_uri: root + '/manifest.json', result_uri: root + '/result.jsonl',
      started_at: '2026-12-24T01:00:00Z', finished_at: '2026-12-24T01:05:00Z'},
    source: {mall, listing_id, url, revision, sha256}, graph_version_tag: 'phase6-test-v1',
    validation: {status: 'validated', unresolved_holds: [], unresolved_conflicts: []},
    items: [{item_ref: 'item-1', decision: 'confirmed', raw_model_name: model,
      raw_item_name: '합성 품목 ' + model, raw_configuration: null, evidence_ref: 'model',
      evidence: [], specs: [], suppliers: []}]
  }
  cite(row, 'model', model, id === 'daara:1003160' ? 'body:ce3' : 'test:model')
  return row
}

function cite(row, ref, excerpt, observation_id, locator = 'test:' + ref, file = 'page.html') {
  row.items[0].evidence.push({ref, observation_id, locator, excerpt,
    s3_uri: `s3://phase6-test/${row.source.revision}/${file}`, captured_at: '2026-12-23T03:00:00Z'})
}

function spec(row, p, obs, locator, file) {
  cite(row, obs, p.raw_value, obs, locator, file)
  row.items[0].specs.push({decision: 'confirmed', observation_id: obs, evidence_ref: obs, product_spec: p})
}

function examples() {
  const a = fixture('SsangyongTMS:5919', 'TEST-A')
  const b = fixture('SsangyongTMS:5882', 'TEST-B')
  const daara = sample('daara:1003160').comparison
  const c = fixture('daara:1003160', daara.find(x => x.id === 'body:ce3').raw_value)
  const n = prior.example.observations.find(x => x.observation_id === 'U04601.T001:3')
  const src = n.l1.source
  assert.equal(prior.example.source.revision, a.source.revision)
  assert.equal(n.product_spec.raw_value, n.l1.raw_value)
  spec(a, n.product_spec, n.observation_id, JSON.stringify({
    table: src.table, frame: src.frame, refs: src.refs, cells: src.cells, coordinate: src.coordinate
  }), src.path)
  const r = sample('SsangyongTMS:5882').comparison.find(x => x.id === 'U04574.T001:3')
  spec(b, {spec_name: r.result.name, raw_value: r.raw_value, spec_type: r.result.spec_type,
    spec_data: r.result.spec_data}, r.id, r.id, 'U04574.png')
  const party = daara.find(x => x.id === 'body:ce7')
  cite(c, 'manufacturer', party.raw_value, party.id)
  c.items[0].suppliers.push({decision: 'confirmed', raw_vendor_name: party.raw_value,
    vendor_name: party.result.value, raw_registration_no: null, role_code: party.result.role,
    evidence_ref: 'manufacturer'})
  for (const [spec_name, raw_value, spec_type, spec_data] of [
    ['소재','스테인리스','text',{value:'스테인리스'}],
    ['한계전압','3.5V 이하 (25℃)','bound',{op:'<=', value:3.5, unit:'V', condition:'25 °C'}],
    ['허용전압','100V ±10%','tolerance',{base:100, tol_value:10, tol_kind:'relative', unit:'V'}],
    ['치수','30 × 10 × 20 mm','dimension',{dims:[30,10,20], unit:'mm'}]
  ]) spec(c, {spec_name, raw_value, spec_type, spec_data}, 'test:' + spec_type)
  return [a,b,c]
}

async function snapshot(db) {
  const out = {}
  for (const t of tables) out[t] = (await db.query(`SELECT * FROM venfit.${t} ORDER BY 1`)).rows
  return out
}

function readback(data, rows) {
  const [run] = data.processing_run
  assert.equal(run.stage, 'L4')
  for (const k of ['manifest_uri','result_uri']) assert.equal(run[k], rows[0].run[k])
  for (const k of ['started_at','finished_at']) assert.equal(+run[k], Date.parse(rows[0].run[k]))
  const specs = []
  for (const {source, items, graph_version_tag} of rows) {
    const {source_id} = data.source.find(s => s.source_name === source.mall)
    const listing = data.listing.find(l => l.source_id === source_id && l.source_listing_key === source.listing_id)
    assert.equal(listing.listing_url, source.url)
    assert.deepEqual(listing.category_paths, [])
    for (const i of items) {
      const item = data.listing_item.find(x => x.listing_id === listing.listing_id && x.raw_model_name === i.raw_model_name)
      assert.equal(item.product_id, null)
      assert.equal(item.raw_item_name, i.raw_item_name)
      assert.equal(item.raw_configuration, i.raw_configuration)
      const evidence = new Map()
      for (const e of i.evidence) {
        const actual = data.evidence.find(x => x.listing_item_id === item.listing_item_id &&
          x.s3_uri === e.s3_uri && x.locator === e.locator)
        assert.equal(actual.source_id, source_id)
        assert.equal(actual.source_url, source.url)
        assert.equal(+actual.captured_at, Date.parse(e.captured_at))
        assert.equal(actual.excerpt, e.excerpt)
        evidence.set(e.ref, actual.evidence_id)
      }
      for (const {product_spec: p, evidence_ref} of i.specs) {
        const actual = data.product_spec.find(x => x.listing_item_id === item.listing_item_id && x.spec_name === p.spec_name)
        assert.equal(actual.run_id, run.run_id)
        assert.equal(actual.graph_schema_version_id, data.graph_schema_version.find(g => g.version_tag === graph_version_tag).graph_schema_version_id)
        assert.equal(actual.evidence_id, evidence.get(evidence_ref))
        assert.equal(actual.raw_value, p.raw_value)
        assert.equal(actual.spec_type, p.spec_type === 'text' ? '범주' : '수치')
        assert.deepEqual(actual.spec_data, {kind:p.spec_type, ...p.spec_data})
        specs.push({spec_name:p.spec_name, raw_value:actual.raw_value, spec_type:actual.spec_type, spec_data:actual.spec_data})
      }
      for (const rel of i.suppliers) {
        const [vendor] = data.vendor, [sv] = data.source_vendor, [link] = data.supply_relation
        assert.equal(vendor.vendor_name, rel.vendor_name)
        assert.equal(vendor.evidence_id, evidence.get(rel.evidence_ref))
        assert.equal(vendor.run_id, run.run_id)
        assert.equal(sv.source_id, source_id)
        assert.equal(sv.raw_vendor_name, rel.raw_vendor_name)
        assert.equal(sv.vendor_id, vendor.vendor_id)
        assert.deepEqual(link, {supply_relation_id: link.supply_relation_id, run_id:run.run_id,
          source_id, listing_id:listing.listing_id, listing_item_id:item.listing_item_id,
          evidence_id:vendor.evidence_id, role_code:rel.role_code, vendor_id:vendor.vendor_id,
          site_id:null, source_vendor_id:sv.source_vendor_id})
      }
    }
  }
  return specs
}

async function rejectInputs(db, rows, original) {
  const blocked = {}
  const originalManifest = manifest(rows)
  const cases = [
    ['unverified', r => r.validation.status = 'pending', /unverified/],
    ['held', r => r.validation.unresolved_holds = sample('GobizKOREA:GS2025010245548').holds, /held/],
    ['conflict', r => r.validation.unresolved_conflicts.push('model'), /held/],
    ['candidate_item', (_,i) => i.decision = 'candidate', /item identity/],
    ['duplicate_item', (r,i) => r.items.push({...i,item_ref:'item-2'}), /duplicate item identity/],
    ['held_spec', (_,i) => i.specs[0].decision = 'held', /spec decision/],
    ['pending_supplier', (_,i,s,all) => all[2].items[0].suppliers[0].decision = 'pending', /supplier/],
    ['missing_locator', (_,i) => delete i.evidence[1].locator, /invalid evidence/],
    ['missing_uri', (_,i) => delete i.evidence[0].s3_uri, /invalid evidence/],
    ['missing_item_evidence', (_,i) => i.evidence_ref = 'absent', /missing item/],
    ['wrong_item_ref', (_,i) => i.specs[0].evidence_ref = 'U04574.T001:3', /spec evidence/],
    ['wrong_observation', (_,i) => i.specs[0].observation_id = 'unrelated', /spec evidence/],
    ['invalid_type', (_,i,s) => s.spec_type = 'unknown', /spec_type/],
    ['missing_data', (_,i,s) => delete s.spec_data, /spec_data/],
    ['null_data', (_,i,s) => s.spec_data = null, /spec_data/],
    ['array_data', (_,i,s) => s.spec_data = [], /spec_data/],
    ['string_number', (_,i,s) => s.spec_data.value = '10000', /numeric/],
    ['forged_kind', (_,i,s) => s.spec_data.kind = 'text', /spec_data/],
    ['reversed_range', (_,i,s,all) => all[1].items[0].specs[0].product_spec.spec_data.min = 51, /range/],
    ['invalid_inclusive', (_,i,s,all) => all[1].items[0].specs[0].product_spec.spec_data.inclusive = [1,0], /range/],
    ['invalid_text', (_,i,s,all) => all[2].items[0].specs[0].product_spec.spec_data.value = 3, /text/],
    ['invalid_op', (_,i,s,all) => all[2].items[0].specs[1].product_spec.spec_data.op = '=', /bound/],
    ['invalid_tolerance', (_,i,s,all) => all[2].items[0].specs[2].product_spec.spec_data.tol_value = -1, /tolerance/],
    ['invalid_dims', (_,i,s,all) => all[2].items[0].specs[3].product_spec.spec_data.dims = [1], /dimension/],
    ['manifest_revision', r => r.source.revision = 'a'.repeat(64), /manifest mismatch/],
    ['manifest_subset', (_,i,s,all) => all.pop(), /manifest mismatch/],
    ['unknown_graph', r => r.graph_version_tag = 'missing', /missing graph_schema_version/],
    ['changed_model_label', (_,i) => i.raw_item_name += '!', /conflict listing_item/],
    ['changed_url', r => r.source.url += 'changed', /conflict listing/],
    ['changed_excerpt', (_,i) => i.evidence[1].excerpt = '12m', /conflict evidence/],
    ['changed_evidence_id', (_,i) => {
      i.evidence.pop()
      i.specs[0].evidence_ref = i.evidence[0].ref
      i.specs[0].observation_id = i.evidence[0].observation_id
    }, /conflict product_spec/],
    ['changed_spec', (_,i,s) => s.spec_data.value = 12000, /conflict product_spec/],
    ['changed_raw_value', (_,i,s) => s.raw_value = '10 m', /conflict product_spec/],
    ['changed_vendor', (_,i,s,all) => all[2].items[0].suppliers[0].vendor_name = 'OTHER', /conflict vendor/],
    ['new_role_in_replay', (_,i,s,all) => all[2].items[0].suppliers[0].role_code = 'seller', /missing supply_relation/],
    ['changed_run', (_,i,s,all) => all.forEach(x => x.run.finished_at = '2026-12-24T01:06:00Z'), /conflict processing_run/]
  ]
  for (const [name, mutate, expected] of cases) {
    const copy = structuredClone(rows)
    const i = copy[0].items[0]
    mutate(copy[0], i, i.specs[0].product_spec, copy)
    // Re-sign mutated fixtures to exercise row comparisons independently of manifest checks.
    await assert.rejects(submit(db, copy, name.startsWith('manifest_') ? originalManifest : manifest(copy)), expected, name)
    blocked[name] = expected.source
  }
  await assert.rejects(load(db, jsonl(rows).replace('"value":10000','"value":10000.00000000000001'), originalManifest), /numeric precision/)
  blocked.precision = 'numeric precision'
  await assert.rejects(load(db, '{', originalManifest), SyntaxError)
  blocked.invalid_json = 'SyntaxError'
  for (const input of [prior.example, ...prior.sample]) {
    await assert.rejects(load(db, jsonl([input]), originalManifest), /run/)
  }
  assert.deepEqual(await snapshot(db), original)
  return blocked
}

async function dbChecks(db, baseline) {
  const [a,b] = baseline.product_spec
  assert.notEqual(a.listing_item_id, b.listing_item_id)
  const sql = `INSERT INTO venfit.product_spec
    (listing_item_id,graph_schema_version_id,spec_name,raw_value,spec_type,spec_data,run_id,evidence_id)
    VALUES ($1,$2,$3,$4,$5,$6,$7,$8)`
  const args = [a.listing_item_id,a.graph_schema_version_id,a.spec_name,a.raw_value,
    a.spec_type,JSON.stringify(a.spec_data),a.run_id,a.evidence_id]
  const blocked = {}
  for (const [label,index,value,code] of [
    ['spec_type',4,'numeric','23514'], ['sql_null',5,null,'23502'], ['json_null',5,'null','23514'],
    ['malformed_json',5,'{','22P02'], ['other_item_evidence',7,b.evidence_id,'23503'],
    ['missing_graph',1,-1,'23503'], ['same_spec',5,args[5],'23505']
  ]) {
    const probe = label === 'same_spec' ? args : args.with(2, 'probe-' + label)
    await assert.rejects(db.query(sql, probe.with(index, value)), e => {
      blocked[label] = {sqlstate:e.code, constraint:e.constraint}
      return e.code === code
    })
  }
  // Prove the need for the application checks without retaining probe rows.
  await assert.rejects(db.transaction(async tx => {
    for (const data of ['[]', JSON.stringify({...a.spec_data, value:12000})]) {
      await tx.query(sql, args.with(5, data))
    }
    throw new Error('probe rollback')
  }), /probe rollback/)
  assert.deepEqual(await snapshot(db), baseline)
  return blocked
}

async function recovery(db, baseline) {
  const row = fixture('SsangyongTMS:5919', 'TEST-A', 'run-2')
  row.source.revision = 'e'.repeat(64)
  row.source.sha256 = 'f'.repeat(64)
  row.items[0].evidence[0].s3_uri = `s3://phase6-test/${row.source.revision}/page.html`
  spec(row, {spec_name:'검출거리', raw_value:'12m', spec_type:'numeric',
    spec_data:{value:12000,unit:'mm'}}, 'test:rev2')
  const broken = structuredClone(row)
  const conflict = structuredClone(broken.items[0].specs[0])
  conflict.product_spec.spec_data.value = 13000
  broken.items[0].specs.push(conflict)
  const earlier = examples()[2]
  earlier.run = row.run
  await assert.rejects(submit(db, [earlier,broken]), /conflict product_spec/)
  assert.deepEqual(await snapshot(db), baseline)
  const retry = await submit(db, [earlier,row])
  const after = await snapshot(db)
  const retry_inserted = {processing_run:1,evidence:2,product_spec:5,supply_relation:1}
  for (const t of tables) {
    assert.deepEqual(after[t].slice(0,baseline[t].length), baseline[t])
    const expected = retry_inserted[t] ?? 0
    assert.equal(after[t].length - baseline[t].length, expected)
  }
  assert.equal(after.product_spec.at(-1).spec_data.value, 12000)
  assert.equal(after.product_spec.at(-1).run_id, retry.run_id)
  assert.equal(after.product_spec.at(-1).listing_item_id, baseline.product_spec[0].listing_item_id)
  return {failure:'conflict product_spec on second listing after five spec inserts', partial_rows:0,
    retry_inserted, previous_rows_unchanged:true}
}

test('Phase 6 · central v5.5 / memory only', async () => {
  const before = sha(sqlPath)
  assert.equal(before,'8809ca24c8fed0fa1f06d17b8e6fc83c8d0ffe282a2ec12826353aab5886ab13')
  assert.equal(sha(packetPath),'8f234cd72269b06cdbde5f2dbdc2113835a5f68f73230ef64e5a0da811217b20')
  const protectedBefore = protectedFiles()
  const db = new PGlite()
  const result = {sql:{before}, environment:{node:process.version, storage:'memory'}}
  try {
    await db.exec(readFileSync(sqlPath, 'utf8'))
    result.environment.engine = (await db.query('SELECT version() AS v')).rows[0].v
    const catalog = (await db.query(`SELECT table_schema,table_name,table_type
      FROM information_schema.tables WHERE table_schema IN ('venfit','c02_stage','c02_wire')
      ORDER BY 1,2`)).rows
    const central = catalog.filter(x => x.table_schema === 'venfit' && x.table_type === 'BASE TABLE')
    const indexes = (await db.query(`SELECT indexname FROM pg_indexes WHERE schemaname='venfit'`)).rows
    for (const t of tables) assert.ok(central.some(x => x.table_name === t))
    for (const name of ['listing_item_identity_uq','source_vendor_identity_uq','product_spec_run_uq','supply_relation_run_uq']) {
      assert.ok(indexes.some(x => x.indexname === name))
    }
    result.sql.catalog = {venfit_tables:central.length, venfit_indexes:indexes.length,
      constraints:(await db.query(`SELECT contype,count(*)::int AS n FROM pg_constraint
        WHERE connamespace='venfit'::regnamespace GROUP BY contype ORDER BY contype`)).rows,
      columns:(await db.query(`SELECT count(*)::int AS n FROM information_schema.columns
        WHERE table_schema='venfit' AND table_name=ANY($1::text[])`, [tables])).rows[0].n}
    await db.query('INSERT INTO venfit.graph_schema_version (version_tag,schema_data) VALUES ($1,$2)',
      ['phase6-test-v1', JSON.stringify({synthetic:true})])
    const initial = await snapshot(db)
    const rows = examples()
    assert.equal(prior.sample.length, 9)
    assert.ok(prior.sample.every(s => s.processing === 'partial'))
    result.sample = {phase5a:prior.sample.map(s => ({listing:s.source.listing, revision:s.source.revision,
      processing:s.processing, used_in_fixture:rows.some(r => r.source.revision === s.source.revision)})),
      real_observations:['U04601.T001:3','U04574.T001:3','daara:1003160/body:ce3','daara:1003160/body:ce7'],
      synthetic:['L4 decisions and item ownership','run and graph','S3 URIs and captured_at',
        'item names and TEST models','body locators','text, bound, tolerance, dimension','revision 2'],
      rejected_unvalidated:{summaries:9,full_packet:1}}
    const m = manifest(rows)
    const first = await submit(db, rows, m)
    const baseline = await snapshot(db)
    result.jsonb_readback = readback(baseline, rows)
    const second = await submit(db, rows, m)
    assert.deepEqual(await snapshot(db), baseline)
    const reverse = structuredClone(rows).reverse()
    for (const r of reverse) {
      r.items[0].evidence.reverse()
      r.items[0].specs.reverse()
    }
    const third = await submit(db, reverse, m)
    assert.deepEqual(await snapshot(db), baseline)
    assert.equal(first.run_id, second.run_id)
    assert.deepEqual(second, third)
    result.input_sha256 = first.input_sha256
    result.counts = {}
    const expected = {processing_run:1,graph_schema_version:0,source:2,listing:3,listing_item:3,
      evidence:10,vendor:1,source_vendor:1,supply_relation:1,product_spec:6}
    for (const t of tables) {
      const n = baseline[t].length - initial[t].length
      assert.equal(n, expected[t], t)
      assert.equal(n, first.counts[t].inserted)
      assert.equal(second.counts[t].inserted, 0)
      result.counts[t] = {seed:initial[t].length,first:n,rerun:second.counts[t].inserted,
        reversed:third.counts[t].inserted,net:n,total:baseline[t].length}
    }
    result.replay = {same_ids_and_content:true, reordered_equal:true, total_increase:0}
    result.blocked_by_loader = await rejectInputs(db, rows, baseline)
    result.blocked_by_db = await dbChecks(db, baseline)
    result.db_accepted_then_rolled_back = ['array spec_data','changed value under same logical key']
    result.recovery = await recovery(db, baseline)
    const others = catalog.filter(x => x.table_type === 'BASE TABLE' &&
      (x.table_schema !== 'venfit' || !tables.includes(x.table_name)))
    for (const x of others) {
      assert.equal((await db.query(`SELECT 1 FROM ${x.table_schema}.${x.table_name} LIMIT 1`)).rows.length, 0)
    }
    result.untouched = {empty_other_tables:others.length,
      stage_tables:others.filter(x => x.table_schema === 'c02_stage').length,
      wire_views:catalog.filter(x => x.table_schema === 'c02_wire' && x.table_type === 'VIEW').length}
  } finally {
    await db.close()
    result.sql.after = sha(sqlPath)
    assert.equal(result.sql.after, before)
    assert.deepEqual(protectedFiles(), protectedBefore)
  }
  result.protection = {phase5a_files_checked_against_record:protectedBefore.phase5a_baseline,
    local_files_checked:Object.keys(protectedBefore.local).length, changed:0,
    phase5:protectedBefore.local['validation/phase5/phase5_results.json'],phase5a:protectedBefore.local[packetPath]}
  mkdirSync('validation/phase6', {recursive:true})
  writeFileSync('validation/phase6/phase6_results.json', JSON.stringify(result,null,2)+'\n')
})
