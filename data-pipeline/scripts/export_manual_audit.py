"""Run with Python 3 and Node.js. Set NODE_PATH to the local PGlite node_modules."""

import csv
import json
import re
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DDL = ROOT.parent / "DB_v5.6/01_중앙DB_v5.6.sql"
SEED = ROOT / "outputs/v5.6_final_er/venfit_dev_seed_v5.6_er.sql"
OUT = ROOT / "outputs/manual_audit_view/product_specs_audit"

# Aggregate at item level before joining. A 3-B UID proves media for the post only.
QUERY = """
WITH vendors AS (
    SELECT r.listing_item_id,
           string_agg(v.vendor_name || ' (' || r.role_code || ')', ' · '
                      ORDER BY r.supply_relation_id) AS vendor_names
    FROM supply_relation r JOIN vendor v USING (vendor_id)
    GROUP BY r.listing_item_id
), specs AS (
    SELECT listing_item_id, count(*) AS spec_count,
           json_agg(json_build_array(spec_name, raw_value, spec_data::text)
                    ORDER BY product_spec_id) AS specs
    FROM product_spec GROUP BY listing_item_id
), media AS (
    SELECT DISTINCT listing_id FROM evidence JOIN listing_item USING (listing_item_id)
    WHERE locator LIKE '%"uid":"3B-%'
)
SELECT source_name AS mall, source_listing_key AS listing_key, listing_url AS source_url,
       i.listing_item_id, i.product_id, i.raw_model_name AS model_name,
       i.raw_item_name AS item_name, i.raw_configuration AS configuration,
       v.vendor_names, coalesce(s.spec_count, 0) AS spec_count, s.specs,
       CASE WHEN m.listing_id IS NOT NULL THEN '확인' ELSE '미확인' END AS has_media
FROM listing_item i JOIN listing l USING (listing_id) JOIN source USING (source_id)
LEFT JOIN vendors v USING (listing_item_id)
LEFT JOIN specs s USING (listing_item_id)
LEFT JOIN media m USING (listing_id)
ORDER BY i.listing_item_id
"""

RESTORE = """
const { PGlite } = require('@electric-sql/pglite')
const fs = require('node:fs')
async function run() {
  const db = new PGlite('memory://')
  try {
    for (const file of process.argv.slice(1)) await db.exec(fs.readFileSync(file, 'utf8'))
    await db.exec('BEGIN READ ONLY; SET LOCAL search_path = venfit, pg_catalog;')
    const result = await db.query(fs.readFileSync(0, 'utf8'))
    await db.exec('COMMIT')
    process.stdout.write(JSON.stringify(result.rows))
  } finally {
    await db.close()
  }
}
run().catch(e => { console.error(e.message, e.position); process.exitCode = 1 })
"""


def describe(name, raw, data):
    # The seed can store 0.2 kW as 200 W. Never append a converted unit to raw.
    d = json.loads(data, parse_float=str)
    value = raw.strip()
    unit = d.get("unit") or ""
    match d["kind"]:
        case "text":
            standard = d["value"].strip()
        case "numeric" | "bound":
            standard = f"{d.get('op', '')}{d['value']} {unit}"
        case "range":
            standard = f"{d['min']}~{d['max']} {unit}"
        case "dimension":
            standard = " × ".join(map(str, d["dims"])) + " " + unit
        case "tolerance":
            if d["tol_kind"] == "relative":
                standard = f"{d['base']} {unit} ± {d['tol_value']}%"
            else:
                standard = f"{d['base']} ± {d['tol_value']} {unit}"
        case _:
            raise ValueError(data)
    if "".join(standard.split()) != "".join(value.split()):
        value += f" [표준값 {standard.strip()}]"
    if d.get("condition"):
        value += f" [조건 {d['condition']}]"
    return " ".join(f"{name}: {value}".splitlines())


def extract():
    result = subprocess.run(
        ["node", "-e", RESTORE, DDL, SEED],
        cwd=ROOT,
        check=True,
        input=QUERY.encode(),
        stdout=subprocess.PIPE,
    )
    rows = json.loads(result.stdout)
    for row in rows:
        url = urlsplit(row["source_url"])
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError(row["source_url"])
        specs = row.pop("specs") or []
        assert len(specs) == row["spec_count"]
        row["specs_summary"] = "\n".join(describe(*spec) for spec in specs)
    assert len(rows) == len({r["listing_item_id"] for r in rows}) == 6018
    assert len({r["product_id"] for r in rows if r["product_id"]}) == 6015
    assert len({(r["mall"], r["listing_key"]) for r in rows}) == 3500
    assert len({r["source_url"] for r in rows if r["spec_count"]}) == 1049
    assert sum(r["spec_count"] for r in rows) == 3122
    return rows


def excel_cell(value):
    if isinstance(value, str) and re.match(r"^\s*[=+@-]", value):
        return "'" + value
    return value


def main():
    rows = extract()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(rows[0])
        writer.writerows([excel_cell(v) for v in row.values()] for row in rows)
    data = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    OUT.with_suffix(".html").write_text(HTML.replace("__ROWS__", data), encoding="utf-8")
    totals = Counter((r["mall"], bool(r["spec_count"])) for r in rows)
    print("mall\t0건\t1건 이상")
    for mall in sorted({r["mall"] for r in rows}):
        print(mall, totals[mall, False], totals[mall, True], sep="\t")


HTML = r"""<!doctype html>
<html lang="ko">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta http-equiv="x-dns-prefetch-control" content="off">
<title>제품 규격 대조 · Venfit ER v5.6</title>
<style>
*{box-sizing:border-box}
:root{--ink:#162f43;--muted:#54697b;--line:#d9e3e8;--teal:#00695e}
body{margin:0;background:#f4f7f9;color:var(--ink);font:14px/1.5 "Segoe UI","Malgun Gothic",sans-serif}
main{max-width:1560px;margin:auto;padding:28px 3vw}
header,.tools,nav,.pages,.brand{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
header,nav{justify-content:space-between}
.brand{color:var(--teal);font-size:13px;letter-spacing:.08em;font-weight:750}
.brand svg{width:22px}
h1{font-size:28px;letter-spacing:-.05em;margin:8px 0 0}
p{margin:5px 0;color:var(--muted)}
details{margin:12px 0;font-size:13px}
summary{cursor:pointer;width:fit-content;color:var(--teal);font-weight:650}
button,select,input,a{font:inherit;color:inherit;background:white;border:1px solid #cbd7de;border-radius:7px;padding:9px 13px}
button,select,a{cursor:pointer;font-weight:600;white-space:nowrap}
button:hover:enabled,select:hover,a:hover{background:#eef6f6;border-color:var(--teal)}
button:disabled{opacity:.45;cursor:default}
:focus-visible{outline:3px solid #2788bc;outline-offset:2px}
#sample{background:var(--teal);color:white;border-color:var(--teal);display:flex;align-items:center;gap:8px}
#sample:hover:enabled{background:#004f49}
.panel{margin-top:20px;background:white;border:1px solid var(--line);border-radius:12px;box-shadow:0 3px 12px #142e4506}
.tools{padding:16px;border-bottom:1px solid var(--line)}
input{min-width:230px;flex:1;height:42px}
select{height:42px}
.options{display:flex;gap:3px;background:#eff3f6;padding:3px;border-radius:8px}
.options button{background:none;border:none;padding:7px 10px;color:var(--muted);font-size:13px}
.options button[aria-pressed=true]{background:white;box-shadow:0 1px 4px #192c4626;color:var(--teal)}
.options span{font-variant-numeric:tabular-nums;margin-left:4px}
nav{padding:11px 16px;font-size:13px}
.pages{gap:8px;color:var(--muted);font-variant-numeric:tabular-nums}
.pages button{padding:4px 10px}
table{width:100%;border-collapse:separate;border-spacing:0;table-layout:fixed;text-align:left}
td,th{padding:15px 12px;vertical-align:top;overflow-wrap:anywhere;border-bottom:1px solid var(--line)}
th{position:sticky;top:0;background:#edf3f6;font-size:12px;color:var(--muted);padding-block:10px}
td:first-child,th:first-child{padding-left:17px}
tbody tr:hover{background:#f8fbfc}
small{display:block;color:var(--muted);font-size:12px;margin-top:5px}
.tag{font-size:12px;display:inline-block;font-weight:700;border-radius:5px;background:#e0f5ef;color:var(--teal);padding:3px 8px}
.zero{background:#fff1de;color:#89500a}
.specs{margin-top:6px;white-space:pre-line;line-height:1.7}
a{display:inline-block;text-decoration:none;color:var(--teal);font-size:13px;padding:7px 10px}
a:visited{color:#705593}
#empty{text-align:center;padding:50px 8px}
details table{max-width:550px;background:white;margin-top:8px}
details td,details th{padding:6px 10px;position:static}
footer{font-size:12px;margin:14px 2px}
@media(max-width:950px){
 .tools input{flex-basis:100%;order:-1}
 .results,.results tbody,.results tr,.results td{display:block;width:100%}
 .results thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
 .results tr{border-bottom:1px solid var(--line);position:relative;padding:12px 16px}
 .results td{border:0;padding:4px 0}
 .results td:first-child{padding-right:95px}
 .results td:first-child small{display:inline;margin-left:7px}
 .results td:last-child{position:absolute;right:15px;top:10px;width:auto}
 .results td:nth-child(3):before{content:"공급업체 · ";color:var(--muted)}
}
@media(max-width:520px){
 main{padding:16px 10px}.tools{padding:10px}.options{width:100%;order:1}
 .options button{padding:7px 3px;flex:1;font-size:12px}.options span{display:block}
 h1{font-size:24px}header{gap:6px}details td,details th{padding:6px 4px}
}
</style>
<main>
 <header>
  <div>
   <div class="brand"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2"><path d="M2 6l10-4 10 4-10 4zM2 11l10 4 10-4M2 16l10 5 10-5"/></svg> VENFIT · ER v5.6</div>
   <h1>제품 규격 대조</h1>
   <p>게시물 3,500개 · 품목 6,018개 · 추출 규격 3,122건</p>
  </div>
  <button id="sample"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M3 6h4l10 12h5m-4-4 4 4-4 4M3 18h4l3-4m4-5 3-3h5m-4-4 4 4-4 4"/></svg>무작위 20건 뽑기</button>
 </header>
 <details><summary>몰별 규격 보유 현황</summary>
  <table aria-label="몰별 전체 품목 집계"><thead><tr><th>몰</th><th>전체 품목</th><th>규격 0건</th><th>1건 이상</th></tr></thead><tbody id="totals"></tbody></table>
 </details>
 <p>원본을 새 탭에서 열고 같은 모델의 규격명과 값·단위를 비교하세요. 0건은 해당 품목에 저장된 규격이 없다는 뜻입니다.</p>
 <section class="panel" aria-label="품목 점검">
  <div class="tools">
   <select aria-label="출처 몰" id="mall"><option value="">전체 몰</option></select>
   <div class="options" role="group" aria-label="규격 유무">
    <button aria-pressed="true">전체 <span></span></button>
    <button aria-pressed="false">0건만 <span></span></button>
    <button aria-pressed="false">1건 이상 <span></span></button>
   </div>
   <input type="search" id="query" aria-label="키워드 검색" placeholder="모델명, 품목명, 업체, 규격, ID 검색">
   <button id="reset">초기화</button>
  </div>
  <nav aria-label="검색 결과">
   <strong id="status" role="status"></strong>
   <button id="back" hidden>샘플 해제</button>
   <div class="pages"><button id="prev">이전</button><span id="page"></span><button id="next">다음</button></div>
  </nav>
  <table class="results" aria-label="품목별 추출 규격">
   <thead><tr><th style="width:14%">몰 / 게시물 키</th><th style="width:26%">모델 · 품목명</th><th style="width:17%">공급업체 · 역할</th><th>추출 규격</th><th style="width:105px">원본 사이트</th></tr></thead>
   <tbody id="items"></tbody>
  </table>
  <p id="empty" hidden>일치하는 품목이 없습니다. 검색어 또는 필터를 바꿔 보세요.</p>
  <nav aria-label="페이지 이동"><button id="top">맨 위로 ↑</button><button id="more">다음 페이지 →</button></nav>
 </section>
 <footer>
  <p>표준값은 시드의 정규화된 값입니다. 공급 역할은 manufacturer 제조사, seller 판매사, brand 브랜드, supplier 공급사입니다.</p>
  <p>매체는 게시물의 Phase 3-B 근거로 확인했습니다. 미확인 게시물에도 이미지나 PDF가 있을 수 있습니다. 원본 열기에만 인터넷 연결이 필요합니다.</p>
 </footer>
</main>
<script type="application/json" id="data">__ROWS__</script>
<script>
const $ = id => document.getElementById(id)
const rows = JSON.parse($('data').textContent)
const search = rows.map(r => Object.values(r).join(' ').toLowerCase())
const options = [...document.querySelectorAll('.options button')]
const fmt = n => n.toLocaleString('ko-KR')
const size = 50
let mode = 0, page = 0, matches = [], sample = null

function add(parent, tag, text) {
  const el = document.createElement(tag)
  el.textContent = text
  parent.append(el)
  return el
}
for (const mall of [...new Set(rows.map(r => r.mall))].sort()) {
  $('mall').add(new Option(mall, mall))
  const group = rows.filter(r => r.mall === mall)
  const n = group.filter(r => r.spec_count).length
  const tr = $('totals').insertRow()
  for (const value of [mall, fmt(group.length), fmt(group.length-n), fmt(n)]) add(tr,'td',value)
}

function filter() {
  const mall = $('mall').value, q = $('query').value.trim().toLowerCase()
  const group = rows.filter((r,i) => (!mall || r.mall === mall) && search[i].includes(q))
  const n = group.filter(r => r.spec_count).length
  options.forEach((btn,i) => {
    btn.setAttribute('aria-pressed', i === mode)
    btn.querySelector('span').textContent = fmt([group.length, group.length-n, n][i])
  })
  matches = group.filter(r => !mode || (mode === 1 ? !r.spec_count : r.spec_count))
  sample = null
  render(0)
}

function render(index) {
  page = index
  const list = sample || matches, start = page * size
  const visible = list.slice(start, start + size)
  $('status').textContent = sample ? fmt(matches.length)+'개 중 무작위 '+sample.length+'개' :
    '검색 결과 '+fmt(list.length)+'개' + (list.length ? '  ·  '+fmt(start+1)+'–'+fmt(start+visible.length)+' 표시' : '')
  $('back').hidden = !sample
  $('sample').disabled = !matches.length
  $('page').textContent = (list.length ? page+1 : 0)+' / '+Math.ceil(list.length/size)
  $('prev').disabled = !page
  $('more').disabled = $('next').disabled = start+size >= list.length
  $('empty').hidden = !!list.length
  $('items').replaceChildren()
  for (const r of visible) {
    const tr = $('items').insertRow()
    const mall = tr.insertCell(), product = tr.insertCell()
    add(mall,'b',r.mall)
    add(mall,'small',r.listing_key)
    add(mall,'small','매체 '+r.has_media)
    add(product,'strong',r.model_name || r.item_name)
    if (r.model_name && r.item_name) add(product,'div',r.item_name)
    if (r.configuration) add(product,'div','구성 · '+r.configuration)
    add(product,'small','품목 ID '+r.listing_item_id+'  ·  제품 ID '+r.product_id)
    add(tr,'td',r.vendor_names || '—')
    const specs = tr.insertCell()
    add(specs,'span',r.spec_count+'건').className = r.spec_count ? 'tag' : 'tag zero'
    if (r.spec_count) add(specs,'div',r.specs_summary).className = 'specs'
    const link = add(tr.insertCell(),'a','원본 ↗')
    link.href = link.title = r.source_url
    link.target = '_blank'
    link.rel = 'noopener noreferrer'
    link.setAttribute('aria-label', (r.model_name || r.item_name)+' 원본 새 탭에서 열기')
  }
}
$('sample').onclick = () => {
  const pool = [...matches]
  sample = []
  while (pool.length && sample.length < 20)
    sample.push(pool.splice(Math.floor(Math.random()*pool.length),1)[0])
  render(0)
}
$('back').onclick = filter
$('mall').onchange = $('query').oninput = filter
options.forEach((btn,i) => btn.onclick = () => { mode = i; filter() })
$('reset').onclick = () => { $('mall').value = $('query').value = ''; mode = 0; filter() }
$('top').onclick = () => window.scrollTo(0,0)
$('prev').onclick = () => render(page-1)
$('more').onclick = $('next').onclick = () => { render(page+1); window.scrollTo(0,0) }
filter()
</script>
</html>"""


if __name__ == "__main__":
    main()
