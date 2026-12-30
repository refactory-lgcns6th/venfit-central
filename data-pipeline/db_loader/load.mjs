import { createHash } from 'node:crypto'
import { createReadStream, openSync, closeSync, writeSync } from 'node:fs'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createInterface } from 'node:readline'
import { createRequire } from 'node:module'

function check(ok, message) {
  if (!ok) throw new Error(message)
}

const text = v => typeof v === 'string' && v.trim().length > 0
const object = v => v !== null && typeof v === 'object' && !Array.isArray(v)
const hash = v => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v)
const uri = v => text(v) && /^s3:\/\/[^/\s?#]+\/[^\s?#]+$/.test(v)
const empty = v => Array.isArray(v) && !v.length

function fields(obj, allowed, name) {
  check(object(obj) && Object.keys(obj).every(k => allowed.split(' ').includes(k)), name)
}

function timestamp(v) {
  return text(v) && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]\d\d:\d\d)$/.test(v)
    && Number.isFinite(Date.parse(v))
}

// Compare decimal significands and exponents before accepting a JS number.
function decimal(s) {
  const [mantissa, power = 0] = s.toLowerCase().split('e')
  const digits = mantissa.replace(/[-.]/g, '').replace(/^0+/, '')
  if (!digits) return '0'
  const significant = digits.replace(/0+$/, '')
  return significant + 'e' + (+power - (mantissa.split('.')[1]?.length ?? 0)
    + digits.length - significant.length)
}

function parse(jsonl) {
  check(typeof jsonl === 'string' && jsonl.trim(), 'empty JSONL')
  return jsonl.trim().split(/\r?\n/).map(line => JSON.parse(line, (_, v, ctx) => {
    if (typeof v === 'number') {
      check(Number.isFinite(v) && (!Number.isInteger(v) || Number.isSafeInteger(v))
        && decimal(ctx.source) === decimal(String(v)), 'numeric precision')
    }
    return v
  }))
}

function canonical(key, v) {
  if (object(v)) return Object.fromEntries(Object.keys(v).sort().map(k => [k, v[k]]))
  if (['items', 'evidence', 'specs', 'suppliers'].includes(key) && Array.isArray(v)) {
    return v.map(x => JSON.stringify(x, canonical)).sort().map(x => JSON.parse(x))
  }
  return v
}

function digest(rows) {
  const lines = rows.map(row => JSON.stringify(row, canonical)).sort()
  const hash = createHash('sha256')
  lines.forEach((line,i) => hash.update((i ? '\n' : '')+line))
  return hash.digest('hex')
}

export const inputHash = jsonl => digest(parse(jsonl))

const shapes = {
  numeric: 'value',
  range: 'min max inclusive',
  bound: 'op value',
  tolerance: 'base tol_value tol_kind',
  dimension: 'dims',
  text: 'value'
}

function mapSpec(p) {
  fields(p, 'spec_name raw_value spec_type spec_data', 'product_spec')
  const {spec_name, raw_value, spec_type: kind, spec_data: d} = p
  check(text(spec_name) && text(raw_value), 'spec_name/raw_value')
  check(text(kind) && Object.hasOwn(shapes, kind), 'spec_type')
  fields(d, shapes[kind] + (kind === 'text' ? '' : ' unit condition'), 'spec_data')
  for (const key of ['unit', 'condition']) check(!(key in d) || text(d[key]), key)
  const num = Number.isFinite
  switch (kind) {
    case 'numeric': check(num(d.value), kind); break
    case 'text': check(text(d.value), kind); break
    case 'range':
      check(num(d.min) && num(d.max) && d.min <= d.max && Array.isArray(d.inclusive)
        && d.inclusive.length === 2 && d.inclusive.every(x => x === null || typeof x === 'boolean'), kind)
      break
    case 'bound':
      check(num(d.value) && ['<','>','<=','>='].includes(d.op), kind)
      break
    case 'tolerance':
      check(num(d.base) && num(d.tol_value) && d.tol_value >= 0
        && ['absolute','relative'].includes(d.tol_kind), kind)
      break
    case 'dimension':
      check(text(d.unit) && Array.isArray(d.dims) && [2,3].includes(d.dims.length)
        && d.dims.every(num), kind)
  }
  return {spec_name, raw_value, spec_type: kind === 'text' ? '범주' : '수치',
    spec_data: JSON.stringify({kind, ...d})}
}

function validate(rows) {
  const listings = new Set()
  const run = rows[0]?.run
  fields(run, 'stage manifest_uri result_uri started_at finished_at', 'run')
  check(run.stage === 'L4' && uri(run.manifest_uri) && (run.result_uri == null || uri(run.result_uri))
    && timestamp(run.started_at) && timestamp(run.finished_at)
    && Date.parse(run.started_at) <= Date.parse(run.finished_at), 'L4 run')
  for (const row of rows) {
    fields(row, 'schema_version run source graph_version_tag validation items', 'packet')
    const {source: s, validation: v, items} = row
    check(row.schema_version === 'phase6-l4-1.0' &&
      JSON.stringify(row.run, canonical) === JSON.stringify(run, canonical), 'mixed run')
    fields(v, 'status unresolved_holds unresolved_conflicts', 'validation')
    check(v.status === 'validated' && empty(v.unresolved_holds) && empty(v.unresolved_conflicts), 'unverified or held')
    fields(s, 'mall listing_id url revision sha256', 'source')
    check(text(s.mall) && text(s.listing_id) && text(s.url) && /^https?:\/\/\S+$/i.test(s.url)
      && URL.canParse(s.url) && hash(s.revision) && hash(s.sha256), 'source identity')
    const key = JSON.stringify([s.mall, s.listing_id])
    check(!listings.has(key), 'duplicate listing or new revision needs separate run')
    listings.add(key)
    check(Array.isArray(items) && items.length, 'items')
    const refs = new Set()
    const identities = new Set()
    for (const item of items) {
      fields(item, 'item_ref decision raw_item_name raw_model_name raw_configuration evidence_ref evidence specs suppliers', 'item')
      const {raw_model_name: model, raw_item_name: name, raw_configuration: config} = item
      check(text(item.item_ref) && !refs.has(item.item_ref) && item.decision === 'confirmed'
        && [model,name,config].every(x => x == null || text(x)) && (text(model) || text(name)), 'item identity or decision')
      refs.add(item.item_ref)
      const identity = JSON.stringify([model ?? null, config ?? null, model == null ? name : null])
      check(!identities.has(identity), 'duplicate item identity')
      identities.add(identity)
      check([item.evidence, item.specs, item.suppliers].every(Array.isArray), 'item arrays')
      const evidence = new Map()
      for (const e of item.evidence) {
        fields(e, 'ref observation_id s3_uri captured_at locator excerpt', 'evidence')
        check(text(e.ref) && !evidence.has(e.ref) && text(e.observation_id) && uri(e.s3_uri)
          && timestamp(e.captured_at) && text(e.locator) && (e.excerpt == null || text(e.excerpt)), 'invalid evidence')
        evidence.set(e.ref, e)
      }
      check(evidence.has(item.evidence_ref), 'missing item evidence')
      const used = new Set([item.evidence_ref])
      for (const spec of item.specs) {
        fields(spec, 'decision observation_id evidence_ref product_spec', 'spec')
        check(spec.decision === 'confirmed' && text(row.graph_version_tag), 'spec decision/version')
        const e = evidence.get(spec.evidence_ref)
        check(e && e.observation_id === spec.observation_id, 'spec evidence mismatch')
        used.add(spec.evidence_ref)
        spec.product_spec = mapSpec(spec.product_spec)
      }
      for (const rel of item.suppliers) {
        fields(rel, 'decision raw_vendor_name vendor_name raw_registration_no role_code evidence_ref', 'supplier')
        check(rel.decision === 'confirmed' && text(rel.role_code) && text(rel.raw_vendor_name)
          && (rel.vendor_name == null || text(rel.vendor_name))
          && (rel.raw_registration_no == null || text(rel.raw_registration_no))
          && evidence.has(rel.evidence_ref), 'supplier decision or evidence')
        used.add(rel.evidence_ref)
      }
      check(used.size === evidence.size, 'unreferenced evidence')
    }
  }
  return run
}

export const tables = ['processing_run', 'graph_schema_version', 'source', 'listing',
  'listing_item', 'evidence', 'vendor', 'source_vendor', 'supply_relation', 'product_spec']

// All SQL identifiers below come from fixed column lists. Only values are bound.
export async function load(db, jsonl, manifest) {
  return loadRows(db,parse(jsonl),manifest)
}

async function loadRows(db, rows, manifest, delta) {
  const input_sha256 = digest(rows)
  const run = validate(rows)
  check(manifest?.manifest_uri === run.manifest_uri && manifest.input_sha256 === input_sha256,
    'manifest mismatch')
  const counts = Object.fromEntries(tables.map(t => [t, {inserted: 0, reused: 0}]))
  return db.transaction(async tx => {
    // Serialize participating writers even when an identity has no unique index.
    await tx.query('LOCK TABLE venfit.processing_run IN SHARE ROW EXCLUSIVE MODE')
    let replay = false
    async function record(table, key, extra = {}, mode = 'write') {
      const data = {...key, ...extra}
      const cols = Object.keys(data)
      const values = Object.values(data)
      const params = cols.map((_, i) => `$${i + 1}`)
      const lookup = []
      const predicate = c => {
        if (table === 'evidence' && Object.hasOwn(key, c)) {
          if (key[c] == null) return `${c} IS NULL`
          return `${c} = $${lookup.push(key[c])}`
        }
        return `${c} IS NOT DISTINCT FROM $${lookup.push(data[c])}`
      }
      const where = Object.keys(key).map(predicate).join(' AND ')
      const {rows: found} = await tx.query(
        `SELECT *, (${Object.keys(extra).map(predicate).join(' AND ') || 'TRUE'}) AS matches
           FROM venfit.${table} WHERE ${where} LIMIT 2`, lookup)
      check(found.length <= 1, `ambiguous ${table}`)
      if (found.length) {
        check(found[0].matches, `conflict ${table}`)
        counts[table].reused++
        return found[0]
      }
      if (mode === 'find') return null
      check(mode !== 'required' && !replay, `missing ${table}`)
      const result = await tx.query(
        `INSERT INTO venfit.${table} (${cols.join()}) VALUES (${params.join()}) RETURNING *`, values)
      counts[table].inserted++
      return result.rows[0]
    }

    const {run_id} = await record('processing_run', {stage: 'L4', manifest_uri: run.manifest_uri},
      {started_at: run.started_at, finished_at: run.finished_at, result_uri: run.result_uri ?? null})
    replay = !counts.processing_run.inserted
    for (const {source: s, items, graph_version_tag} of rows) {
      const graph = items.some(i => i.specs.length)
        ? await record('graph_schema_version', {version_tag: graph_version_tag}, {}, 'required') : null
      const {source_id} = await record('source', {source_name: s.mall})
      const {listing_id} = await record('listing', {source_id, source_listing_key: s.listing_id},
        {listing_url: s.url})
      for (const item of items) {
        const key = {listing_id, raw_model_name: item.raw_model_name ?? null,
          raw_configuration: item.raw_configuration ?? null}
        const name = {raw_item_name: item.raw_item_name ?? null}
        const {listing_item_id} = key.raw_model_name === null
          ? await record('listing_item', {...key, ...name})
          : await record('listing_item', key, name)
        const ids = new Map()
        for (const e of item.evidence) {
          const {evidence_id} = await record('evidence',
            {source_id, listing_item_id, s3_uri: e.s3_uri, locator: e.locator},
            {source_url: s.url, captured_at: e.captured_at, excerpt: e.excerpt ?? null})
          ids.set(e.ref, evidence_id)
        }
        for (const rel of item.suppliers) {
          const evidence_id = ids.get(rel.evidence_ref)
          const identity = {source_id, raw_vendor_name: rel.raw_vendor_name,
            raw_registration_no: rel.raw_registration_no ?? null}
          let sv = await record('source_vendor', identity, {}, 'find')
          if (sv) {
            check((sv.vendor_id == null) === (rel.vendor_name == null), 'conflict source_vendor')
            if (sv.vendor_id != null) {
              await record('vendor', {vendor_id: sv.vendor_id}, {vendor_name: rel.vendor_name}, 'required')
            }
          } else {
            const vendor = rel.vendor_name == null ? null :
              await record('vendor', {run_id, evidence_id, vendor_name: rel.vendor_name})
            sv = await record('source_vendor', identity, {vendor_id: vendor?.vendor_id ?? null})
          }
          if (delta && !delta.changed) {
            const {rows} = await tx.query(
              'SELECT 1 FROM venfit.supply_relation WHERE listing_item_id=$1 AND source_vendor_id=$2 AND role_code=$3 LIMIT 1',
              [listing_item_id,sv.source_vendor_id,rel.role_code])
            if (!rows.length) delta.changed = true
          }
          await record('supply_relation',
            {listing_item_id, run_id, source_vendor_id: sv.source_vendor_id, role_code: rel.role_code, site_id: null},
            {source_id, listing_id, vendor_id: sv.vendor_id, evidence_id})
        }
        for (const spec of item.specs) {
          const {spec_name, spec_type, spec_data, raw_value} = spec.product_spec
          await record('product_spec',
            {listing_item_id, run_id, graph_schema_version_id: graph.graph_schema_version_id, spec_name},
            {spec_type, spec_data, raw_value, evidence_id: ids.get(spec.evidence_ref)})
        }
      }
    }
    return {run_id, input_sha256, counts}
  })
}

const pageSize = 256
const pk = t => t === 'processing_run' ? 'run_id' : t + '_id'

export async function* pages(db, t, projection) {
  check(tables.includes(t) || t === 'product', 'unknown table')
  const id = pk(t)
  let last
  for (;;) {
    const {rows} = await db.query(`SELECT ${id} AS pk, ${projection} FROM venfit.${t} x
      ${last == null ? '' : 'WHERE '+id+' > $1'} ORDER BY ${id} LIMIT ${pageSize}`,
      last == null ? [] : [last])
    if (rows.length) yield rows
    if (rows.length < pageSize) break
    last = rows.at(-1).pk
  }
}

// Preserve JSON.stringify's delimiters, table insertion order and escaping, including empty arrays.
export async function snapshot(db, {names=tables, legacy=false, prefix, er=false}={}) {
  const whole = createHash('sha256').update('{')
  const result = {}
  for (const t of names) {
    const part = createHash('sha256').update('[')
    const expr = legacy && t === 'processing_run' ? "to_jsonb(x)-'llm_call_count'-'llm_cost_usd'" : 'to_jsonb(x)'
    let length = 0
    whole.update((t === names[0] ? '' : ',') + JSON.stringify(t) + ':[')
    for await (const rows of pages(db,t,`${expr}::text AS line`)) {
      for (const {line} of rows) {
        const data = (length ? ',' : '') + JSON.stringify(er ? {data:line} : line)
        whole.update(data)
        part.update(data)
        if (++length === prefix?.[t].length) {
          check(part.copy().update(']').digest('hex') === prefix[t].sha256, 'changed prefix '+t)
        }
      }
    }
    check(!prefix || length >= prefix[t].length, 'short prefix '+t)
    result[t] = {length, sha256:part.update(']').digest('hex')}
    whole.update(']')
  }
  return Object.defineProperty(result,'sha256',{value:whole.update('}').digest('hex')})
}

export async function fileHash(path) {
  const hash = createHash('sha256')
  for await (const chunk of createReadStream(path)) hash.update(chunk)
  return hash.digest('hex')
}

// Only Venfit-generated seeds. quote_nullable doubles quotes and escapes backslashes.
// Split oversized historical INSERTs at complete tuple boundaries, never inside evidence.
export async function importSql(db, path, stats={}) {
  let rest = '', header = '', sql = '', quoted = false, block = false, n = 0, committed = false
  async function exec(statement) {
    stats.maxStatement = Math.max(stats.maxStatement || 0, statement.length)
    check(!committed,'unexpected SQL after commit')
    await db.exec(statement)
    committed = statement.trim() === 'COMMIT;'
  }
  for await (const chunk of createReadStream(path, {encoding:'utf8'})) {
    const lines = (rest + chunk).split('\n')
    rest = lines.pop()
    for (const line of lines) {
      if (!sql && !header && (!line.trim() || line.startsWith('--'))) continue
      if (!sql && !header && line.startsWith('INSERT INTO ') && line.endsWith(' VALUES')) {
        header = line+'\n'
        continue
      }
      if (!sql && line === 'DO $er$') block = true
      sql += line+'\n'
      if (block && line !== 'END $er$;') continue
      block = false
      for (let i = line.indexOf("'"); i >= 0; i = line.indexOf("'",i+1)) quoted = !quoted
      if (quoted) continue
      if (header && line.endsWith('),') && ++n === pageSize) {
        await exec(header + sql.slice(0,-2)+';')
        sql = ''
        n = 0
      } else if (line.endsWith(';')) {
        await exec(header + sql)
        sql = header = ''
        n = 0
      }
    }
  }
  check(!header && !sql && (!rest || rest === 'COMMIT;'), 'incomplete seed')
  if (rest) await exec(rest)
  check(committed,'missing commit')
}

export async function dump(db,cols,file,{label='L4-E',seed=label,empty=false,verify=false,chunked=false,names=tables}={}){
  const digest = createHash('sha256')
  const fd = verify ? null : openSync(file,'w')
  function emit(chunk){
    if(label !== 'L4-E') check(!/(\b[A-Za-z]:[\\/]|Bearer |sk-proj-|\bTRUNCATE\b|\bDROP TABLE\b)/i.test(chunk),'unsafe dump')
    const bytes = Buffer.from(chunk)
    digest.update(bytes)
    if(fd !== null) {
      let written = 0
      while(written < bytes.length) written += writeSync(fd,bytes,written)
    }
  }
  try {
    const sql=['-- Venfit L4-E | data only | fresh central v5.6 | UTF-8 | psql -X -v ON_ERROR_STOP=1',
      ...(empty?['-- Zero confirmed items. Empty result, no INSERT statements or sequence changes.']:[]),
      'BEGIN;', "SET LOCAL standard_conforming_strings = on;", "SET LOCAL search_path = pg_catalog;",
      "SET LOCAL TIME ZONE 'UTC';",
      'SELECT llm_call_count, llm_cost_usd FROM venfit.processing_run LIMIT 0;',
      'LOCK TABLE '+names.map(t=>'venfit.'+t).join(', ')+' IN SHARE ROW EXCLUSIVE MODE;',
      'DO $seed$ BEGIN IF '+names.map(t=>'EXISTS (SELECT FROM venfit.'+t+')').join(' OR ')+
      " THEN RAISE EXCEPTION 'L4-E seed requires empty target tables'; END IF; END $seed$;"]
    emit(sql.join('\n').replace('-- Venfit L4-E','-- Venfit '+label).replace('L4-E seed',seed+' seed')+'\n')
    for(const t of names){
      const fields=cols.filter(c=>c.table_name===t)
      const id=fields[0].column_name
      check(fields[0].identity_generation==='ALWAYS','expected identity')
      const columns=fields.map(c=>'"'+c.column_name.replaceAll('"','""')+'"')
      const literals=columns.map(n=>'quote_nullable('+n+')').join(',')
      let last
      for await (const rows of pages(db,t,`concat_ws(', ',${literals}) AS vals`)) {
        if(chunked && last != null) emit(';\n')
        emit(chunked || last == null ? `INSERT INTO venfit.${t} (${columns.join(', ')}) OVERRIDING SYSTEM VALUE VALUES\n` : ',\n')
        emit(rows.map(r=>'('+r.vals+')').join(',\n'))
        last = rows.at(-1).pk
      }
      if(last != null) emit(`;\nALTER TABLE venfit.${t} ALTER COLUMN ${id} RESTART WITH ${BigInt(last)+1n};\n`)
    }
    emit('COMMIT;\n')
  } finally {
    if(fd !== null) closeSync(fd)
  }
  const hash = digest.digest('hex')
  check(await fileHash(file) === hash,'SQL disk mismatch')
  return hash
}

export async function identities(db) {
    const query = async sql => (await db.query(sql)).rows
    const vendors = await query(`
      SELECT source_vendor_id id, source_name mall, raw_vendor_name name, raw_registration_no reg,
        (SELECT evidence_id FROM venfit.supply_relation r WHERE r.source_vendor_id=v.source_vendor_id
         ORDER BY supply_relation_id LIMIT 1) evidence_id
      FROM venfit.source_vendor v JOIN venfit.source USING(source_id) ORDER BY id`)
    const items = await query(`
      SELECT listing_item_id id, source_name mall, source_listing_key listing, raw_item_name name,
        raw_model_name model, raw_configuration config,
        coalesce((SELECT json_agg(json_build_array(role_code,source_vendor_id) ORDER BY supply_relation_id)
                  FROM venfit.supply_relation r WHERE r.listing_item_id=i.listing_item_id),'[]') roles
      FROM venfit.listing_item i JOIN venfit.listing USING(listing_id) JOIN venfit.source USING(source_id) ORDER BY id`)
    return {vendors,items}
}

async function refreshLinks(tx, python, aliases) {
  const {vendors,items} = await identities(tx)
  const child = spawn(python,['-B','-X','utf8','-c',
    'from entity_resolution.resolve import incremental; incremental()'],{stdio:['pipe','pipe','inherit']})
  const closed = once(child,'close')
  for (const group of [[aliases],vendors,items]) {
    for (const row of group) {
      if (!child.stdin.write(JSON.stringify(row)+'\n')) await once(child.stdin,'drain')
    }
  }
  child.stdin.end()
  let count = 0, batch = []
  async function insert() {
    await tx.query(`INSERT INTO continuous.links
      SELECT kind,id,master FROM jsonb_to_recordset($1::jsonb) AS x(kind text,id bigint,master bigint)`,
      [JSON.stringify(batch)])
    batch = []
  }
  for await (const line of createInterface({input:child.stdout})) {
    const [kind,id,master] = line.split(' ')
    batch.push({kind,id,master})
    count++
    if (batch.length === pageSize) await insert()
  }
  if (batch.length) await insert()
  check((await closed)[0] === 0 && count === vendors.length+items.length, 'ER incomplete')
}

// Side tables keep the raw Phase 6 target replayable. No derived FK is written into a source row.
export async function incremental(tx, lines, opts) {
  await tx.query('LOCK TABLE venfit.processing_run IN SHARE ROW EXCLUSIVE MODE')
  if (!(await tx.query("SELECT to_regclass('continuous.state') AS name")).rows[0].name) await tx.exec(`CREATE SCHEMA IF NOT EXISTS continuous;
    CREATE TABLE IF NOT EXISTS continuous.packet (
      fingerprint text PRIMARY KEY, run_id bigint REFERENCES venfit.processing_run, position int NOT NULL, packet text NOT NULL);
    CREATE INDEX IF NOT EXISTS packet_run ON continuous.packet(run_id);
    CREATE TABLE IF NOT EXISTS continuous.links (
      kind text, id bigint, master bigint NOT NULL, PRIMARY KEY(kind,id));
    CREATE TABLE IF NOT EXISTS continuous.state (id int PRIMARY KEY, aliases text, calls int, cost numeric, counts jsonb);
  `)
  const {rows:[prior]} = await tx.query('SELECT * FROM continuous.state WHERE id=1')
  const rows = [], keys = []
  let skipped = 0
  for await (const line of lines) {
    const [row] = parse(line)
    const key = digest([{...row,run:null}])
    const hit = await tx.query('SELECT 1 FROM continuous.packet WHERE fingerprint=$1',[key])
    if (hit.rows.length) skipped++
    else {
      keys.push(key)
      rows.push(row)
    }
  }
  const db = {transaction:fn=>fn(tx)}
  const delta = {changed:false}
  const runs = []
  if (rows.length) {
    check(!opts.offline,'uncommitted packets')
    const run = rows[0].run
    check(uri(run.manifest_uri),'invalid run')
    const original = run.manifest_uri
    const manifest_uri = original.slice(0,original.lastIndexOf('/',original.lastIndexOf('/')-1)+1)+
      digest(keys)+'/manifest.json'
    const packets = rows.map(row=>{
      check(JSON.stringify(row.run,canonical) === JSON.stringify(run,canonical),'mixed run')
      row.run = {...run,manifest_uri}
      return JSON.stringify(row)
    })
    const result = await loadRows(db,rows,{manifest_uri,input_sha256:digest(rows)},delta)
    check(result.counts.processing_run.inserted,'unexpected existing run')
    runs.push(result)
    delta.changed ||= !!(result.counts.listing_item.inserted || result.counts.source_vendor.inserted)
    for (let i=0;i<keys.length;i++) {
      await tx.query('INSERT INTO continuous.packet VALUES ($1,$2,$3,$4)',[keys[i],result.run_id,i,packets[i]])
    }
    await tx.query('UPDATE venfit.processing_run SET llm_call_count=$1,llm_cost_usd=$2 WHERE run_id=$3',
      [opts.usage.calls-(prior?.calls??0),opts.usage.cost-(prior?.cost??0),result.run_id])
  }
  const aliases = JSON.stringify(opts.aliases)
  const dirty = delta.changed || (opts.resolve && aliases !== prior?.aliases)
  if (dirty) {
    check(!opts.offline,'stale ER')
    await tx.query('DELETE FROM continuous.links')
    if (opts.resolve) await refreshLinks(tx,opts.python,opts.aliases)
  }
  const counts = prior?.counts ?? {}
  for (const t of tables) {
    if (!prior) counts[t] = Number((await tx.query('SELECT count(*) n FROM venfit.'+t)).rows[0].n)
    else if (runs.length) counts[t] += runs[0].counts[t].inserted
  }
  if (dirty || rows.length) {
    await tx.query(`INSERT INTO continuous.state VALUES (1,$1,$2,$3,$4)
      ON CONFLICT(id) DO UPDATE SET aliases=excluded.aliases,calls=excluded.calls,cost=excluded.cost,counts=excluded.counts`,
      [dirty ? (opts.resolve ? aliases : null) : prior?.aliases,
       rows.length ? opts.usage.calls : prior?.calls, rows.length ? opts.usage.cost : prior?.cost, JSON.stringify(counts)])
  }
  return {primary:{counts,runs},packets:rows.length,skipped,
    er:opts.resolve ? (dirty ? 'rebuilt':'reused') : 'disabled'}
}

export async function reverseReplay(tx) {
  const db = {transaction:fn=>fn(tx)}
  const {rows:runs} = await tx.query('SELECT DISTINCT run_id FROM continuous.packet ORDER BY run_id DESC')
  for (const {run_id} of runs) {
    const {rows} = await tx.query('SELECT packet FROM continuous.packet WHERE run_id=$1 ORDER BY position DESC',[run_id])
    const data = rows.map(({packet})=>parse(packet)[0])
    const result = await loadRows(db,data,{manifest_uri:data[0].run.manifest_uri,input_sha256:digest(data)})
    check(Object.values(result.counts).every(c=>!c.inserted),'reverse replay added rows')
  }
}

export async function continuous() {
  const input = createInterface({input:process.stdin,crlfDelay:Infinity})[Symbol.asyncIterator]()
  const opts = JSON.parse((await input.next()).value)
  const require = createRequire(import.meta.url)
  const {PGlite} = require('@electric-sql/pglite')
  const remote = !!opts.pg
  const db = remote ? new (require('pg').Client)({connectionString:opts.pg}) : new PGlite(opts.dir)
  if (remote) {
    db.setTypeParser(20, text => {
      const value = Number(text)
      check(Number.isSafeInteger(value),'unsafe bigint')
      return value
    })
    await db.connect()
    db.exec = sql=>db.query(sql)
  }
  try {
    const exists = (await db.query("SELECT to_regclass('venfit.processing_run') AS name")).rows[0].name
    if (!exists) {
      check(!remote && !opts.offline,'missing v5.6 schema')
      await db.exec(opts.ddl)
    }
    await db.exec("BEGIN; SET LOCAL TIME ZONE 'UTC'")
    if (!remote && !opts.offline) {
      await db.query(`INSERT INTO venfit.graph_schema_version(version_tag,schema_data)
        SELECT $1,'{"isolated_test_only":true}' WHERE NOT EXISTS
        (SELECT FROM venfit.graph_schema_version WHERE version_tag=$1)`,[opts.graph])
    }
    const result = await incremental(db,input,opts)
    if (opts.release) {
      const cols = (await db.query(`SELECT table_name,column_name,identity_generation
        FROM information_schema.columns WHERE table_schema='venfit' ORDER BY table_name,ordinal_position`)).rows
      const before = await snapshot(db)
      for (const t of tables) check(before[t].length === result.primary.counts[t],'unexpected count '+t)
      result.snapshot_sha256 = before.sha256
      result.dump_sha256 = await dump(db,cols,opts.file,{label:'L4 v2',chunked:true})
      if (opts.verify) {
        await reverseReplay(db)
        check((await snapshot(db)).sha256 === before.sha256,'reverse mismatch')
        const fresh = new PGlite()
        try {
          await fresh.exec(opts.ddl)
          await importSql(fresh,opts.file)
          check((await snapshot(fresh)).sha256 === before.sha256,'restore mismatch')
          result.verified = true
        } finally {await fresh.close()}
      }
    }
    await db.exec(opts.offline ? 'ROLLBACK':'COMMIT')
    console.log(JSON.stringify(result))
  } catch (e) {
    await db.exec('ROLLBACK')
    throw e
  } finally {
    if (remote) await db.end()
    else await db.close()
  }
}
