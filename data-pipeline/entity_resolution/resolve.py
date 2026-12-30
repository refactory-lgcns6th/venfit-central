"""Offline ER for the approved v5.6 media seed. Run from the handover directory."""

import json
import re
import subprocess
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from hashlib import file_digest
from pathlib import Path

DDL = Path("../DB_v5.6/01_중앙DB_v5.6.sql")
SEED = Path("outputs/l4v2_media_vision/venfit_dev_seed_v5.6.sql")
SQL = Path("outputs/entity_resolution/venfit_dev_seed_v5.6_er.sql")
RESULT = Path("validation/entity_resolution/er_stage1_results.json")
APPROVED = "691e1367654fdfa1a8d72bdb195fb4f69d1d04f828e2684b453aca55af12f757"
TABLES = (
    "processing_run",
    "graph_schema_version",
    "source",
    "listing",
    "product",
    "listing_item",
    "evidence",
    "vendor",
    "source_vendor",
    "supply_relation",
    "product_spec",
)

KR = r"(?:\(\s*[주유]\s*\)|주식회사|유한회사)"
LEGAL = re.compile(
    r"(?:^" + KR + r"|" + KR + r"$|(?:^|[\s.,(]+)"
    r"(?:(?:co[\s.,]+)?(?:ltd|limited)|inc(?:orporated)?|corp(?:oration)?|"
    r"co|gmbh|l\.?\s*l\.?\s*c|k\.\s*k)[.,)]*$)",
    re.I,
)
GENERIC = set(
    """한국 대한 삼성 현대 한국산업 대한민국 코리아 china korea samsung hyundai
모터 밸브 케이블 폐전선탈피기 종합기계 산업기계 베어링 오링 oring multi motor valve cable
유압프레스기코아분리기 overheadspringmount inertiabase wedgehead 미상 기타 unknown""".split()
)


def core(name):
    s = unicodedata.normalize("NFKC", name).lower().strip(" \t\n.,")
    s = LEGAL.sub("", s)
    return "".join(c for c in s if c.isalnum())


def distinct_name(key):
    return (
        len(key) >= (4 if key.isascii() else 3)
        and key not in GENERIC
        and any(c.isalpha() for c in key)
    )


# Review hints only. Never substitute these into either merge key.
ALIASES = """오토닉스 Autonics
미르파츠 Mirparts
미쓰비시 Mitsubishi
두산 Doosan
현대 Hyundai
하이젠 Higen
화낙 Fanuc
아트라스콥코 AtlasCopco
메트테크 MetTech
센츄리에어 CenturyAir
미쓰도요 Mitutoyo
우성오토마 WooSungAutoma
키쿠스이회사 Kikusui
래쇼날 Rational
파워뱅크 Powerbank
유일시스템 YouilSystem
소코 SocoMachinery
지케이GK솔루션즈 GK솔루션즈
지이티오토지이티리더스 GETAuto
오리엔탈 OrientalMotor
제일 Jeil
휘파랑습도보정미세먼지측정기 Whiparang"""


def registration_numbers(rows):
    return {re.sub(r"[\s-]", "", row["reg"]) for row in rows if row.get("reg")}


def vendor_candidates(groups, stats=None):
    # A ratio >= .8 needs m >= .4*(len(a)+len(b)) matched characters.
    # At most len(a)+len(b)-2m+1 runs, so at least 3m-len(a)-len(b)-1 shared bigrams.
    pairs = {}
    for line in ALIASES.splitlines():
        a, b = sorted(map(core, line.split()))
        if a in groups and b in groups:
            pairs[a, b] = "transliteration"

    index = defaultdict(dict)
    registrations = defaultdict(set)
    comparisons = 0
    for key in sorted(groups):
        if len(key) < 3 or key in GENERIC:
            continue
        candidates = set()
        for n in range(3, len(key)):
            if key[:n] in groups:
                candidates.add(key[:n])
            if not key.isascii() and key[-n:] in groups:
                candidates.add(key[-n:])
        for number in registration_numbers(groups[key]):
            candidates.update(registrations[number])
            registrations[number].add(key)
        # Posting bitmaps count shared occurrences without enumerating a common prefix bucket.
        grams = Counter(key[i : i + 2] for i in range(len(key) - 1))
        tokens = [(pair, i) for pair, count in grams.items() for i in range(count)]
        lengths = index[key[0]]
        for length, (names, postings) in lengths.items():
            size = length + len(key)
            needed = (2 * size + 4) // 5
            if min(length, len(key)) < needed:
                continue
            threshold = 3 * needed - size - 1
            levels = [-1] + [0] * threshold
            for token in tokens:
                bits = postings.get(token)
                if bits:
                    for k in range(threshold, 0, -1):
                        levels[k] |= levels[k - 1] & bits
            hits = levels[-1]
            while hits:
                pos = hits.bit_length() - 1
                candidates.add(names[pos])
                hits ^= 1 << pos
        names, postings = lengths.setdefault(len(key), ([], defaultdict(int)))
        bit = 1 << len(names)
        names.append(key)
        for token in tokens:
            postings[token] |= bit
        for other in candidates:
            a, b = sorted((other, key))
            if (a, b) in pairs or other in GENERIC:
                continue
            comparisons += 1
            if (
                b.startswith(a)
                or (a.endswith(b) and not a.isascii())
                or (b.endswith(a) and not b.isascii())
            ):
                pairs[a, b] = "contained_name"
            elif a[0] == b[0] and SequenceMatcher(None, a, b).ratio() >= 0.8:
                pairs[a, b] = "similar_spelling"
    if stats is not None:
        stats["comparisons"] = comparisons
    for a, b in sorted(pairs):
        yield a, b, pairs[a, b]


def model_key(raw):
    return re.sub(r"[\s\-‐‑]", "", raw or "").upper()


def clear_code(raw):
    # A repeated steel grade or a split number (SL-6-1 vs SL-61) is not a model identity.
    raw = (raw or "").strip()
    return bool(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9\s\-‐‑]*[A-Za-z0-9]", raw)
        and re.search(r"[0-9]", raw)
        and len(model_key(raw)) >= 4
        and not re.match(r"(?i)(motor|valve|cable|model|type)\b", raw)
        and not re.search(r"\d[\s\-‐‑]+\d", raw)
    )


def load_aliases(path):
    def normalize(pairs):
        aliases = {}
        for raw, target in pairs:
            if not isinstance(target, str):
                raise ValueError("vendor alias must map names to names")
            key, canonical = core(raw), core(target)
            if not distinct_name(key) or not distinct_name(canonical):
                raise ValueError("generic or short vendor alias")
            if key in aliases:
                raise ValueError("duplicate vendor alias")
            aliases[key] = canonical
        if aliases.keys() & set(aliases.values()):
            raise ValueError("vendor aliases must point directly to canonical names")
        return aliases

    aliases = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=normalize)
    if not isinstance(aliases, dict):
        raise ValueError("expected vendor alias JSON object")
    return aliases


def resolve(vendors, items, aliases=None):
    aliases = aliases or {}
    groups = defaultdict(list)
    by_id = {}
    for v in sorted(vendors, key=lambda row: row["id"]):
        key = core(v["name"])
        groups[aliases.get(key, key)].append(v)
        by_id[v["id"]] = v
    reviews = []
    for key, rows in groups.items():
        registrations = registration_numbers(rows)
        safe = distinct_name(key) and len(registrations) <= 1
        for v in rows:
            v["master"] = rows[0]["id"] if safe else v["id"]
            v["usable"] = safe
        if not safe and (len(rows) > 1 or key in GENERIC):
            reviews.append(
                dict(
                    keys=[key],
                    reason="registration_conflict"
                    if len(registrations) > 1
                    else "generic_or_short",
                    members=rows,
                )
            )
    for a, b, reason in vendor_candidates(groups):
        reviews.append(dict(keys=[a, b], reason=reason, members=groups[a] + groups[b]))

    models = defaultdict(list)
    for i in sorted(items, key=lambda row: row["id"]):
        i["master"] = i["id"]
        if i["model"]:
            models[model_key(i["model"])].append(i)
    pending = []
    for key, rows in models.items():
        if len(rows) < 2:
            continue
        reasons = set()
        matches = defaultdict(list)
        for i in rows:
            owners = {
                by_id[vid]["master"]
                for role, vid in i["roles"]
                if role in ("manufacturer", "brand")
            }
            if not clear_code(i["model"]):
                reasons.add("weak_code_or_number_boundary")
            elif not owners or any(not by_id[v]["usable"] for v in owners):
                reasons.add("unknown_maker_or_brand")
            elif len(owners) != 1:
                reasons.add("conflicting_roles")
            else:
                matches[next(iter(owners)), i["config"]].append(i)
        if len({v for v, _ in matches}) > 1:
            reasons.add("different_maker_or_brand")
        if len({i["config"] for i in rows}) > 1:
            reasons.add("different_configuration")
        for batch in matches.values():
            for i in batch:
                i["master"] = batch[0]["id"]
        for i in rows:
            i["suppliers"] = [[role, vid, by_id[vid]["name"]] for role, vid in i["roles"]]
        if reasons:
            pending.append(dict(key=key, reasons=sorted(reasons), members=rows))
    return {"vendor": reviews, "product": pending}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["master"]].append(row)
    merged = [g for _, g in sorted(groups.items()) if len(g) > 1]
    cross = [g for g in merged if len({r["mall"] for r in g}) > 1]
    pairs = sum(
        (len(g) ** 2 - sum(n * n for n in Counter(r["mall"] for r in g).values())) // 2
        for g in cross
    )
    compression = round(100 * (1 - len(groups) / len(rows)), 4) if rows else 0
    return dict(
        before=len(rows),
        after=len(groups),
        compression_pct=compression,
        cross_mall_groups=len(cross),
        cross_mall_pairs=pairs,
        merged=merged,
    )


def assignment(rows, column):
    changes = [f"WHEN {r['id']} THEN {r['master']}" for r in rows if r["id"] != r["master"]]
    return f"CASE {column} {' '.join(changes)} ELSE {column} END" if changes else column


def make_sql(seed, vendors, items, out):
    parts = [
        "-- Venfit v5.6 ER stage 1 | empty target or exact replay only",
        "BEGIN;",
        "SET LOCAL standard_conforming_strings = on;",
        "SET LOCAL search_path = pg_catalog;",
        "SET LOCAL TIME ZONE 'UTC';",
        "LOCK TABLE " + ", ".join("venfit." + t for t in TABLES) + " IN SHARE ROW EXCLUSIVE MODE;",
    ]
    parts.extend(f"CREATE TEMP TABLE {t} (LIKE venfit.{t}) ON COMMIT DROP;" for t in TABLES)
    out.write("\n".join(parts) + "\n")
    starts, inserted = {}, set()
    quoted = False
    with seed.open(encoding="utf8", newline="") as stream:
        for line in stream:
            if not quoted:
                if line.startswith("ALTER TABLE venfit."):
                    fields = line.split()
                    starts[fields[2].split(".")[1]] = int(fields[-1].rstrip(";"))
                    continue
                if line.startswith("INSERT INTO venfit."):
                    inserted.add(line.split()[2].split(".")[1])
                    line = line.replace("INSERT INTO venfit.", "INSERT INTO pg_temp.", 1)
                    line = line.replace(" OVERRIDING SYSTEM VALUE VALUES", " VALUES")
                elif line.strip() == "COMMIT;":
                    break
                elif not inserted:
                    continue
            # quote_nullable doubles embedded quotes, including in E strings.
            quoted ^= bool(line.count("'") % 2)
            out.write(line)
        else:
            raise ValueError("incomplete Phase 6 seed")
    parts = [
        "",
        f"""
UPDATE pg_temp.source_vendor SET vendor_id = {assignment(vendors, "source_vendor_id")};
UPDATE pg_temp.supply_relation r SET vendor_id = v.vendor_id
FROM pg_temp.source_vendor v WHERE v.source_vendor_id = r.source_vendor_id;
INSERT INTO pg_temp.vendor (vendor_id, vendor_name, run_id, evidence_id)
SELECT DISTINCT ON (v.vendor_id) v.vendor_id, v.raw_vendor_name, r.run_id, r.evidence_id
FROM pg_temp.source_vendor v JOIN pg_temp.supply_relation r USING (source_vendor_id)
ORDER BY v.vendor_id, v.source_vendor_id, r.supply_relation_id;
UPDATE pg_temp.listing_item SET product_id = {assignment(items, "listing_item_id")};
INSERT INTO pg_temp.product SELECT DISTINCT product_id FROM pg_temp.listing_item;

DO $er$
BEGIN
  IF """
        + " OR\n     ".join(f"EXISTS (TABLE venfit.{t})" for t in TABLES)
        + " THEN",
    ]
    for t in TABLES:
        parts.append(f"""    IF (SELECT count(*) FROM venfit.{t}) <> (SELECT count(*) FROM pg_temp.{t})
       OR EXISTS (TABLE venfit.{t} EXCEPT ALL TABLE pg_temp.{t}) THEN
      RAISE EXCEPTION 'ER target differs: {t}';
    END IF;""")
    parts.append("  ELSE")
    for t in TABLES:
        pk = "run_id" if t == "processing_run" else t + "_id"
        start = {
            "vendor": starts.get("source_vendor", 1),
            "product": starts.get("listing_item", 1),
        }.get(t)
        if not start:
            if t not in inserted:
                continue
            if t not in starts:
                raise ValueError(f"missing sequence: {t}")
            start = starts[t]
        parts.append(f"    INSERT INTO venfit.{t} OVERRIDING SYSTEM VALUE TABLE pg_temp.{t};")
        parts.append(f"    ALTER TABLE venfit.{t} ALTER COLUMN {pk} RESTART WITH {start};")
    out.write("\n".join(parts + ["  END IF;", "END $er$;", "COMMIT;", ""]))


# Let PostgreSQL parse the approved seed and compare database values, including JSON and timestamps.
PGLITE = r"""
const { PGlite } = require('@electric-sql/pglite')
const fs = require('node:fs')
const {createHash} = require('node:crypto')
const {importSql,pages,identities,snapshot:streamSnapshot} = require('./db_loader/load.mjs')
const [ddl, file, ...tables] = process.argv.slice(1)
const db = new PGlite()
const query = async sql => (await db.query(sql)).rows
const run = path => importSql(db,path)
async function snapshot() {
  const counts = {}, original = {}, full = {}, sequences = {}
  const state = await streamSnapshot(db,{names:tables,er:true})
  for (const t of tables) {
    const pk = t === 'processing_run' ? 'run_id' : t+'_id'
    counts[t] = state[t].length
    full[t] = state[t].sha256
    if (t !== 'vendor' && t !== 'product') {
      const fk = {listing_item:'product_id',source_vendor:'vendor_id',supply_relation:'vendor_id'}[t]
      if (!fk) original[t] = full[t]
      else {
        const hash = createHash('sha256').update('[')
        let n = 0
        for await (const rows of pages(db,t,"(to_jsonb(x)-'"+fk+"')::text AS data")) {
          for (const {data} of rows) hash.update((n++ ? ',' : '')+JSON.stringify({data}))
        }
        original[t] = hash.update(']').digest('hex')
      }
    }
    const [{seq}] = await query("SELECT pg_get_serial_sequence('venfit."+t+"','"+pk+"') seq")
    const [sequence] = await query('SELECT last_value, is_called FROM '+seq)
    sequences[t] = sequence
  }
  const [constraints] = await query(`
    SELECT count(*) AS total, count(*) FILTER (WHERE convalidated AND conenforced) AS valid
    FROM pg_constraint WHERE connamespace='venfit'::regnamespace`)
  return {counts, original, full, sequences, constraints}
}
async function main() {
  await db.exec(fs.readFileSync(ddl,'utf8'))
  await db.exec("SET search_path = venfit,pg_catalog; SET TIME ZONE 'UTC'")
  await run(file)
  const first = await snapshot()
  if (!first.counts.vendor && !first.counts.product) {
    const {vendors,items} = await identities(db)
    const [links] = await query(`
      SELECT (SELECT count(vendor_id) FROM source_vendor)+(SELECT count(vendor_id) FROM supply_relation)
             +(SELECT count(product_id) FROM listing_item) n`)
    return {first, vendors, items, links:links.n}
  }
  const vendor = (await query("SELECT vendor_id FROM source_vendor ORDER BY source_vendor_id")).map(x=>x.vendor_id)
  const product = (await query("SELECT product_id FROM listing_item ORDER BY listing_item_id")).map(x=>x.product_id)
  const [bad] = await query(`
    SELECT (SELECT count(*) FROM source_vendor WHERE vendor_id IS NULL) source_vendor_null,
           (SELECT count(*) FROM supply_relation WHERE vendor_id IS NULL) supply_relation_null,
           (SELECT count(*) FROM listing_item WHERE product_id IS NULL) listing_item_null,
           (SELECT count(*) FROM supply_relation r LEFT JOIN source_vendor v USING(source_vendor_id)
            WHERE r.vendor_id IS DISTINCT FROM v.vendor_id) relations,
           (SELECT count(*) FROM vendor v WHERE NOT EXISTS
             (SELECT FROM supply_relation r JOIN source_vendor s USING(source_vendor_id)
              WHERE s.source_vendor_id=v.vendor_id AND s.raw_vendor_name=v.vendor_name
                AND r.run_id=v.run_id AND r.evidence_id=v.evidence_id)) provenance`)
  await run(file)
  const replay = await snapshot()
  const table = vendor.length ? 'vendor' : 'listing_item'
  const change = vendor.length ? "vendor_name='ER conflict test'" : 'product_id=NULL'
  const condition = ' WHERE '+table+'_id=(SELECT min('+table+'_id) FROM '+table+')'
  await db.exec('UPDATE '+table+' SET '+change+condition)
  let conflictBlocked = false
  try { await run(file) } catch (e) {
    if (e.message !== 'ER target differs: '+table) throw e
    await db.exec('ROLLBACK')
    const [row] = await query('SELECT * FROM '+table+condition)
    conflictBlocked = vendor.length ? row.vendor_name === 'ER conflict test' : row.product_id === null
  }
  if (!conflictBlocked) throw Error('unexpected overwrite')
  return {first, vendor, product, bad, replay, conflictBlocked, version:(await query('SELECT version() v'))[0].v}
}
main().then(async data=>{
  for (const [key,rows] of Object.entries(data)) {
    if (!Array.isArray(rows)) continue
    data[key]=[]
    for (let i=0;i<rows.length;i+=256) {
      if (!process.stdout.write(JSON.stringify([key,rows.slice(i,i+256)])+'\n'))
        await require('node:events').once(process.stdout,'drain')
    }
  }
  process.stdout.write(JSON.stringify([null,data])+'\n')
}).catch(e=>{
  console.error(e.message, e.position, e.where); process.exitCode=1
}).finally(()=>db.close())
"""


def import_seed(path, env=None):
    batches = defaultdict(list)
    with subprocess.Popen(
        ["node", "-e", PGLITE, DDL, path, *TABLES], stdout=subprocess.PIPE, env=env
    ) as proc:
        result = None
        for line in proc.stdout:
            key, data = json.loads(line)
            if key is None:
                result = data
            else:
                batches[key].extend(data)
        if proc.wait() or result is None:
            raise ValueError("ER import failed")
    return {**result, **batches}


def verify(original, db, vendors, items, *, approved=True):
    first = db["first"]
    counts = first["counts"]
    fixed = {
        "listing": 3500,
        "listing_item": 6018,
        "product_spec": 2938,
        "supply_relation": 1457,
        "source_vendor": 701,
    }
    if approved and (
        sum(original["counts"].values()) != 25037
        or any(original["counts"][t] != n for t, n in fixed.items())
    ):
        raise ValueError("unexpected approved seed counts")
    if first["original"] != original["original"]:
        raise ValueError("original data changed")
    expected = original["counts"].copy()
    for t, rows in (("vendor", vendors), ("product", items)):
        if db[t] != [r["master"] for r in rows]:
            raise ValueError(f"{t} linkage")
        expected[t] = len(set(db[t]))
    if any(counts[t] != n for t, n in expected.items()) or any(db["bad"].values()):
        raise ValueError("counts or vendor provenance")
    if first["constraints"] != {"total": 262, "valid": 262}:
        raise ValueError(first["constraints"])
    for t, seq in first["sequences"].items():
        largest = max(db[t], default=0) if t in ("product", "vendor") else counts[t]
        if seq["is_called"] or seq["last_value"] <= largest:
            raise ValueError(f"sequence: {t}")
    if first != db["replay"]:
        raise ValueError("replay differs")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def build(seed, sql, *, aliases=None, env=None, expected_sha256=APPROVED):
    if digest(seed) != expected_sha256:
        raise ValueError("unapproved seed")
    source = import_seed(seed, env)
    if source.get("links") != 0:
        raise ValueError("expected unresolved source")
    vendors, items = source["vendors"], source["items"]
    candidates = resolve(vendors, items, aliases)
    sql.parent.mkdir(parents=True, exist_ok=True)
    tmp = sql.with_suffix(".tmp")
    with tmp.open("w", encoding="utf8", newline="\n") as out:
        make_sql(seed, vendors, items, out)
    db = import_seed(tmp, env)
    verify(source["first"], db, vendors, items, approved=expected_sha256 == APPROVED)
    if digest(seed) != expected_sha256:
        raise ValueError("seed changed during ER")
    tmp.replace(sql)
    return dict(
        sha256={DDL.name: digest(DDL), seed.name: expected_sha256, sql.name: digest(sql)},
        vendor=summarize(vendors),
        product=summarize(items),
        ambiguous=candidates,
        validation=dict(
            version=db["version"],
            baseline=source["first"],
            imported=db["first"],
            replay=db["replay"],
            errors=db["bad"],
            replay_added=0,
            conflict_blocked=db["conflictBlocked"],
        ),
    )


def incremental():
    import sys

    aliases = json.loads(sys.stdin.readline())
    vendors, items = [], []
    for line in sys.stdin:
        row = json.loads(line)
        (items if "roles" in row else vendors).append(row)
    resolve(vendors, items, aliases)
    for kind, rows in (("vendor", vendors), ("product", items)):
        for row in rows:
            print(kind, row["id"], row["master"])


def main():
    result = build(SEED, SQL)
    RESULT.parent.mkdir(parents=True, exist_ok=True)
    RESULT.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8", newline="\n"
    )
    for t, candidates in result["ambiguous"].items():
        print(t, result[t]["after"], len(result[t]["merged"]), "ambiguous", len(candidates))
    print(result["sha256"], digest(RESULT))


if __name__ == "__main__":
    main()
