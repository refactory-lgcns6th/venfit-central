"""Venfit v2.1. Only pilot, run and resume may access the transport."""

import argparse
import json
import os
import random
import re
import sqlite3
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from threading import Condition, RLock
from types import SimpleNamespace
from unittest.mock import patch

from jsonschema import Draft202012Validator
from l2.normalization import normalize as l2
from l4 import units_v2 as units
from l4 import v2 as v
from l4.v2 import ROOT, digest, filehash, llm, now, p5, pack, prior, require

NAME = "l4v2_batch2000"
DIR = ROOT / "validation" / NAME
SQL = ROOT / "outputs" / NAME / v.SQL.name
RESULT = DIR / (NAME + "_results.json")
REPORT = ROOT / "docs" / NAME / (NAME + "_report.md")
SEED = "Venfit-L4V21-BATCH2000-20261224"
LIMIT = 5500
CAP = 5_500_000_000  # nano USD
MAN = DIR / "manifest.json"
INPUT = DIR / "inputs.jsonl"
POP = DIR / "population.jsonl"
DOCS = {"l0_l2_completion_plan.md", "작업점검.md"}
CONTACT = re.compile(
    r"\S+@\S+\.\S+|(?:\+82[-. ()]*|(?<!\d)0)\d{1,2}[-. ()]*\d{3,4}[-. ]*\d{4}(?!\d)|\b\d{6}-[1-4]\d{6}\b|(?:tel|mailto):|(?:api[_-]?key|password|access_token)=",
    re.I,
)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        f.write(pack(data).encode())
        sync(f)
    os.replace(tmp, path)


def sync(f):
    f.flush()
    os.fsync(f.fileno())


def line(f, obj):
    off = f.tell()
    raw = pack(obj).encode()
    f.write(raw + b"\n")
    return [off, sha256(raw).hexdigest()]


def fetch(path, ref):
    with path.open("rb") as f:
        f.seek(ref[0])
        buf = f.readline()
    require(buf.endswith(b"\n") and sha256(buf[:-1]).hexdigest() == ref[1], "checkpoint hash")
    return json.loads(buf)


def baseline(old):
    paths = set(map(Path, old["protected_before"])) | {
        v.OUT,
        v.REPORT,
        v.SQL,
        v.TEST,
        Path(v.__file__),
        prior.DDL,
    }
    paths.update(
        p
        for p in (ROOT.parent / ".gitignore", ROOT / ".gitignore", ROOT / "requirements.txt")
        if p.exists()
    )
    hashes = {str(p): filehash(p) for p in sorted(paths)}
    for p, h in old["protected_before"].items():
        require(Path(p).name in DOCS or h == hashes[p], "prior asset drift " + p)
    require(
        hashes[str(v.SQL)] == "ffb35f8e04098fd8d940705c0990480292e1e959a2651d1a0d16c8e2030ca87d",
        "v2 seed",
    )
    require(
        hashes[str(prior.DDL)]
        == "8c027aac2f9ed236bc2c454635c76392d9de55bc3107d6e2a55a12f09fed0a12",
        "DDL",
    )
    return hashes


def check(m, offline=False):
    changes = []
    with ThreadPoolExecutor(8) as workers:
        paths = sorted(m["protected"])
        for n, (p, h) in enumerate(
            zip(paths, workers.map(filehash, map(Path, paths)), strict=False), 1
        ):
            if h != m["protected"][p]:
                require(offline and Path(p).name in DOCS, "protected_changes " + p)
                changes.append(p)
            if n % 3000 == 0:
                print("protected", n, len(paths), flush=True)
    for path in (POP, INPUT):
        require(filehash(path) == m["hashes"][path.name], "frozen input")
    with POP.open("rb") as f:
        selection = sorted(
            (r for r in map(json.loads, f) if "position" in r), key=lambda r: r["position"]
        )
    require(
        digest(selection) == m["selection_sha256"]
        and m["main"] == [r["listing"] for r in selection]
        and len(selection) == 2000
        and m["pilot"] == list(v.read(v.OUT)["samples"]),
        "fixed selection",
    )
    for r in selection:
        s = fetch(INPUT, m["refs"][r["listing"]])
        require(
            s["packet_sha256"] == r["packet"]
            and not r["exclude"]
            and not s["block"]
            and all(s["source"][a] == r[a] for a in ("listing", "revision", "sha256", "url")),
            "input drift",
        )
    return changes


def allocate(counts, total=2000):
    require(sum(counts.values()) >= total, "insufficient eligible population")
    q = {k: min(50, n) for k, n in counts.items()}
    left = total - sum(q.values())
    den = sum(counts.values()) - sum(q.values())
    require(left >= 0, "quota")
    if left:
        rem = {}
        for k, n in counts.items():
            add, rem[k] = divmod((n - q[k]) * left, den)
            q[k] += add
        for k in sorted(q, key=lambda k: (-rem[k], digest([SEED, k])))[: total - sum(q.values())]:
            q[k] += 1
    require(sum(q.values()) == total and all(q[k] <= counts[k] for k in q), "allocation")
    return q


def plan(s):
    # Keep tables intact. Segment long repeated quotes once, before extraction.
    clean = {i: r for i, r in s["sources"].items() if not CONTACT.search(r["text"])}
    alt = dict(s, sources=clean, groups=[list(clean)])
    alt = v.subdivide(alt)
    groups, skip = v.batches(alt)
    if not any(groups) or CONTACT.search(s["source"]["url"]):
        s["block"] = "no_safe_input"
        return
    s.update(
        sources=alt["sources"], groups=groups, omitted=skip + sorted(set(s["sources"]) - set(clean))
    )
    for g in groups:
        require(g and not any(CONTACT.search(s["sources"][i]["text"]) for i in g), "contact")


def population(old):
    sel = prior.select()
    require(digest(sel) == v.FROZEN, "population drift")
    pilot = old["samples"]
    banned = {s["source"]["sha256"] for s in pilot.values()}
    pool = defaultdict(list)
    with closing(sqlite3.connect(p5.PHASE1.as_uri() + "?mode=ro", uri=True)) as db:
        for k, h, path, url, rev, l1, l2_json in db.execute(
            "SELECT listing,sha256,path,url,revision,l1,l2 FROM versions ORDER BY listing,sha256"
        ):
            row, base = json.loads(l1), json.loads(l2_json)
            pool[k].append(
                dict(
                    listing=k,
                    sha256=h,
                    path=path,
                    url=url,
                    revision=rev,
                    block=v.protection(row, base, []),
                )
            )
    dev = {r["sha256"] for k in sel["dev"] for r in pool.get(k, [])}
    records = {}
    counts = Counter()
    for k, vs in pool.items():
        r = records[k] = vs[0]
        r["mall"] = k.split(":")[0]
        if all(t["block"] == "frozen" for t in vs):
            reason = "frozen"
        elif len(vs) > 1:
            reason = "multiple"
        elif k in sel["dev"] or r["sha256"] in dev:
            reason = "development_or_clone"
        else:
            counts[r["mall"]] += 1
            reason = "pilot_or_clone" if k in pilot or r["sha256"] in banned else r["block"]
        r.update(exclude=reason, versions=[(t["revision"], t["sha256"]) for t in vs])
    require(
        len(records) == 5599
        and sum(counts.values()) == 4425
        and counts == {k: x["eligible"] for k, x in sel["population"].items()},
        "population",
    )
    return records, counts


def prepare():
    require(not MAN.exists(), "manifest already fixed")
    DIR.mkdir(parents=True, exist_ok=True)
    old = v.read(v.OUT)
    started = now()
    frozen = baseline(old)
    records, counts = population(old)
    keys = [k for k, r in records.items() if not r["exclude"]]
    print("precheck", counts, len(keys), flush=True)
    times = defaultdict(dict)
    cases = {k: SimpleNamespace(packet={"source": records[k]}) for k in keys}
    for (k, h), ts in prior.b.timestamps(cases).items():
        if len(ts) == 1:
            times[k][h] = next(iter(ts))
    pilot, _ = v.restore_all()
    refs = {}
    with INPUT.open("wb") as f:
        for k, s in pilot.items():
            before = old["samples"][k]
            require(
                all(s[a] == before[a] for a in ("source", "block", "packet_sha256", "restored")),
                "pilot drift",
            )
            if not s["block"]:
                plan(s)
            refs[k] = line(f, s)
        del pilot
        seen = set()
        for start in range(0, len(keys), 300):
            for k, c, error in prior.restore_cases(keys[start : start + 300]):
                r = records[k]
                if error:
                    require("mismatch" not in error and "hash" not in error, error)
                    r["exclude"] = "restore_failed"
                    r["error"] = error[:120]
                    continue
                src = c.packet["source"]
                require(
                    all(src[a] == r[a] for a in ("listing", "revision", "url", "path", "sha256")),
                    "source drift",
                )
                h = src["sha256"]
                path = p5.L0 / src["path"]
                raw = path.read_bytes()
                require(sha256(raw).hexdigest() == h, "L0 hash")
                frozen[str(path)] = h
                if h not in times[k]:
                    r["exclude"] = "missing_capture"
                    continue
                if h in seen:
                    r["exclude"] = "duplicate_hash"
                    continue
                for u in c.packet["media_units"]:
                    frozen[str(p5.L0 / u["path"])] = u["hash"]
                s = dict(
                    group="main",
                    source=src,
                    block=None,
                    restored=True,
                    capture=times[k],
                    packet_sha256=digest(c.packet),
                )
                try:
                    s["sources"], s["protected_roles"] = v.sources(c, raw.decode("utf-8-sig"), [])
                    plan(s)
                except (UnicodeError, ValueError, TypeError, IndexError, KeyError) as ex:
                    r.update(exclude="input_error", error=type(ex).__name__)
                    continue
                if s["block"]:
                    r["exclude"] = s["block"]
                    continue
                seen.add(h)
                r.update(
                    rank=digest([SEED, r["mall"], k, r["revision"], h]),
                    parts=len(s["groups"]),
                    packet=s["packet_sha256"],
                )
                refs[k] = line(f, s)
            sync(f)
            print("restored", start, len(refs), flush=True)
    eligible = Counter(r["mall"] for r in records.values() if not r["exclude"])
    quotas = allocate({k: eligible[k] for k in counts})
    picks = []
    for mall, q in quotas.items():
        picks.extend(
            sorted(
                (k for k, r in records.items() if r["mall"] == mall and not r["exclude"]),
                key=lambda k: records[k]["rank"],
            )[:q]
        )
    picks.sort(key=lambda k: digest([SEED, "order", k]))
    require(
        len(set(picks)) == len({records[k]["sha256"] for k in picks}) == 2000
        and not set(picks) & set(old["samples"]),
        "selection",
    )
    for n, k in enumerate(picks, 1):
        records[k]["position"] = n
    with POP.open("wb") as f:
        for r in records.values():
            line(f, r)
    pilot = list(old["samples"])
    m = dict(
        started=started,
        seed=SEED,
        prior=counts,
        eligible=eligible,
        quotas=quotas,
        protected=frozen,
        pilot=pilot,
        main=picks,
        selection_sha256=digest([records[k] for k in picks]),
        refs={k: refs[k] for k in pilot + picks},
        hashes={p.name: filehash(p) for p in (INPUT, POP)},
        reasons=Counter(r["exclude"] or "eligible" for r in records.values()),
        parts=Counter(records[k]["parts"] for k in picks),
    )
    check(m)
    save(MAN, m)
    print({k: x for k, x in m.items() if k not in ("protected", "main", "refs", "pilot")})


def optional(fields):
    return {"anyOf": [llm.obj(fields), {"type": "null"}]}


def extend(schema, root, fields):
    item = schema["properties"][root]["items"]["properties"]
    return llm.obj({root: v.array(llm.obj(dict(item, unit=optional(fields))))})


kind = v.choice("quantity classification text unknown")
EXTRACT = extend(
    v.EXTRACT,
    "candidates",
    dict(
        spec_kind=kind,
        canonical_unit=llm.NULLABLE,
        quantity_kind=llm.NULLABLE,
        unit_basis=v.choice("explicit alias contextual uncertain none"),
        expression_kind=v.choice("scalar range tolerance bound dimension compound other"),
    ),
)


def review_schema(quantity):
    return extend(
        v.REVIEW,
        "reviews",
        dict(
            unit_status=v.choice("verified raw_only ambiguous invalid"),
            spec_kind=kind,
            verified_unit=llm.NULLABLE,
            verified_quantity=quantity,
            expression_preserved={"type": "boolean"},
        ),
    )


LEGACY_REVIEW = review_schema(llm.NULLABLE)
REVIEW = review_schema(dict(type=["string", "null"], enum=[*units.UNITS, None]))
FIRST = (
    v.FIRST
    + v.CLARIFY
    + """
[규격 단위] sale·vendor의 unit은 null, spec만 unit 객체다. 실제 속성명을 spec_name으로, 부호·범위·허용오차와 붙은 단위를 포함한 값 전체를 raw_value로 담고 기호 자체도 raw_unit으로 한 번 따로 인용한다. 표 헤더의 단위도 별도 인용한다. 값과 조건을 자르지 않는다.
spec은 role=product, configuration=base인 실제 기본 사양을 우선한다. 원문 기호를 교정하지 말고 해석만 canonical_unit으로 제안한다. 수치 환산 금지. quantity_kind별 허용 기호는 아래와 같다.
"""
    + pack({k: list(r) for k, (_, r) in units.UNITS.items()})
    + """
단위 없는 명시 수량·연도는 number, 기호 null, basis=none. 기준 단위가 아니라 원문 배율의 기호를 제안한다. 명시 기호 explicit, 등록 별칭 alias, 관용 해석 contextual, 불명 uncertain. 근거는 evidence로 인용한다.
저항 10K와 색온도 6500K를 문맥으로 구별한다. 파이는 지름과 mm 양쪽 근거가, 마력은 hp와 PS 중 해당 기준을 입증할 근거가 필요하다. contextual은 속성·문맥의 직접 근거를 별도 인용한다. 불명확하면 기호를 추측하지 않는다.
IP65, ISO VG 46, 산업 등급과 코드 등은 classification, 재질·통신 등 비수치 속성은 text로 구분한다. 미지원 수치 단위를 text로 바꾸지 마라. 텍스트와 분류는 기호와 물리량을 null로 둔다. 수치형과 표의 기본 사양을 빠뜨리지 마라. 조건이 여러 개이거나 복합값이면 하나로 축약하지 마라."""
)
SECOND = (
    v.SECOND
    + """
[독립 단위 검증] sale·vendor는 unit=null, spec만 unit 객체에 원문과 대조한 spec_kind, verified_unit(원문 배율의 표준 기호), verified_quantity(제안 물리량 코드), expression_preserved(표현 전체 보존 여부), unit_status를 반환한다.
숫자가 실제 기본 규격인가? 모델명, 산업 등급, 코드, 옵션, 부정, 비교·참고·구성품인가? 모델 행·열과 헤더 단위, 단위의 차원·접두사·대소문자, 부호·상하한·범위·허용오차·온도차·모든 조건을 독립적으로 검토한다. 원문과 다른 배율은 인정하지 않는다.
K가 저항 관용 표기인지 절대온도인지, 파이가 지름이며 mm 근거가 있는지, 마력이 hp 또는 PS인지 직접적인 문맥을 citations에 인용한다. 근거 없는 관행을 사용하지 않는다. 인용과 다른 단위로 수치를 바꾸지 마라.
물리량과 기호가 입증되면 verified, 명시된 분류·텍스트 등 비환산 원문은 raw_only, 모호하면 ambiguous, 틀렸으면 invalid. 분류·텍스트는 두 해석 필드를 null로 둔다. 미지원 수치를 일반 텍스트로 바꾸지 않는다. 미해결 반증·조건·단위 문제는 issues에 적고 confirm하지 않는다."""
)
LEGACY_SECOND = SECOND
SECOND += """
verified_quantity는 수치가 아니라 물리량 종류 enum이다. 1,200kg이면 verified_unit="kg", verified_quantity="mass"다. 숫자, 범위, 부등호, 단위, 번역어는 넣지 않는다. 무단위 수량은 number, 물리량 미확정은 null이다. 아래 코드와 기호를 독립적으로 대조한다.
""" + pack({k: list(r) for k, (_, r) in units.UNITS.items()})
SCHEMAS = [EXTRACT, REVIEW]
VALIDATORS = list(map(Draft202012Validator, SCHEMAS))
LEGACY_VALIDATOR = Draft202012Validator(LEGACY_REVIEW)
PROMPTS = [FIRST, SECOND]
OUTPUTS = [5400, 3400]


def request(s, ids, claims=None, *, legacy=False):
    require(not s["block"] and s["restored"] and ids in s["groups"], "protected")
    idx = int(claims is not None)
    req = json.loads(v.body(s, ids, claims))
    req.update(instructions=PROMPTS[idx], max_output_tokens=OUTPUTS[idx])
    req["text"]["format"]["schema"] = SCHEMAS[idx]
    if legacy and idx:
        req["instructions"] = LEGACY_SECOND
        req["text"]["format"]["schema"] = LEGACY_REVIEW
    require(req["model"] == "gpt-6-luna" and req["store"] is False, "transport")
    return pack(req).encode()


def checked(payload, claims):
    require(payload.get("model") == llm.MODEL, "model_mismatch")
    require(payload.get("status") == "completed", "incomplete")
    parts = [p for msg in payload["output"] for p in msg.get("content", [])]
    require(len(parts) == 1 and parts[0]["type"] == "output_text", "invalid_output")
    result = json.loads(parts[0]["text"])
    review = claims is not None
    require(VALIDATORS[review].is_valid(result), "schema")
    rows = result["reviews" if review else "candidates"]
    ids = [c["id"] for c in rows]
    require(
        len(ids) == len(set(ids)) and all(re.fullmatch(r"[\w-]{1,64}", i) for i in ids),
        "candidate_id",
    )
    if review:
        require(set(ids) == {c["id"] for c in claims}, "review_id_mismatch")
    return rows


def numeric_review(text, f, code, quantity, spec):
    """Compare the complete expression in the quoted scale, including signs and operators."""
    if not isinstance(text, str) or not re.search("[0-9]", text):
        return False
    text = re.sub(r"(?<=\d)\s*(?:to|–)\s*(?=[+-]?\d)", "~", text.strip())
    if "(" in text or ")" in text:
        return False
    raw = f["raw_value"].split("(", 1)[0]

    def numbers(s):
        return [Decimal(x.replace(",", "")) for x in re.findall(l2.N, s)]

    if numbers(text) != numbers(raw):
        return False
    # A bare value inherits only the independently matched unit, never a multiplier.
    other = l2.normalize(
        dict(raw_name=spec["spec_name"], raw_value=text, unit=code), quantity=quantity
    )
    data = other.get("spec_data", {})
    return (
        other["product_spec"] is not None
        and other["spec_type"] == spec["spec_type"]
        and data == {k: v for k, v in spec["spec_data"].items() if k != "condition"}
    )


def specification(c, r, *, legacy=False):
    u, w = c["unit"], r["unit"]
    f = v.fields(c)
    require(
        u and w and w["expression_preserved"] and u["spec_kind"] == w["spec_kind"],
        "unit_unresolved",
    )
    code, q = u["canonical_unit"], u["quantity_kind"]
    numeric = q != w["verified_quantity"]
    require(code == w["verified_unit"], "unit_disagreement")
    if numeric:
        require(
            not legacy
            and u["spec_kind"] == "quantity"
            and w["unit_status"] == "verified"
            and w["expression_preserved"] is True
            and r.get("verdict") == "confirm"
            and r.get("issues") == []
            and isinstance(w["verified_quantity"], str)
            and re.search("[0-9]", w["verified_quantity"])
            and q in units.UNITS
            and (code or "") in units.UNITS[q][1],
            "unit_disagreement",
        )
    if u["spec_kind"] in ("classification", "text"):
        raw = f["raw_value"]
        require(
            w["unit_status"] == "raw_only"
            and not code
            and not q
            and not f.get("raw_unit")
            and not f.get("condition")
            and not re.match(r"^\s*[±≥≤<>+\-]?\s*\d", raw)
            and (u["spec_kind"] == "classification" or not re.search(r"\d", raw)),
            "qualified_text",
        )
        norm = units.normalize(dict(kind="text", raw_name=f["spec_name"], raw_value=raw))
        require(norm["product_spec"], "text_contract")
        return dict(norm, route=u["spec_kind"])
    require(u["spec_kind"] == "quantity" and w["unit_status"] == "verified", "unit_unresolved")
    proof = all(
        any(f["spec_name"] in x["verbatim_excerpt"] for x in quotes)
        for quotes in (c["evidence"], r["citations"])
    )
    if u["unit_basis"] == "contextual" and f.get("raw_unit") in ("파이", "마력"):
        proof = (
            proof
            and bool(code)
            and all(
                any(code in x["verbatim_excerpt"] for x in xs)
                for xs in (c["evidence"], r["citations"])
            )
        )
    quoted = f["raw_value"]
    # Both reviews agree on kW. Only canonicalize a terminal, quoted scalar suffix for L2.
    if (
        not legacy
        and (q, code, f.get("raw_unit")) == ("power", "kW", "kw")
        and re.fullmatch(rf"{l2.N}\s*kw", quoted)
    ):
        f = dict(f, raw_unit="kW", raw_value=quoted[:-2] + "kW")
    result = units.convert(f, code, q, u["unit_basis"], proof)
    if numeric:
        require(
            numeric_review(w["verified_quantity"], f, code, q, result["product_spec"]),
            "unit_disagreement",
        )
    result["product_spec"]["raw_value"] = quoted
    shape = u["expression_kind"]
    require(
        result["product_spec"]["spec_type"] == ("numeric" if shape == "scalar" else shape),
        "expression_mismatch",
    )
    return result


def check_scope(c, s, refs):
    for x in refs:
        src = s["sources"][x["loc"]]
        if src["kind"] == "media":
            loc = src["locator"]
            require(
                not loc["risks"] and not loc["shared"] and loc["sha256"] in s["capture"],
                "media_uncertain",
            )
    if c["kind"] != "spec":
        return
    facts = {x["field"]: x for x in refs if x.get("field")}
    val = facts["raw_value"]
    vc = s["sources"][val["loc"]].get("cell")
    for field in ("condition", "raw_unit", "spec_name"):
        a = facts.get(field)
        if not a:
            continue
        cell = s["sources"][a["loc"]].get("cell")
        if cell and vc:
            require(v.aligned(vc, cell), "wrong_cell")
        if field == "raw_unit":
            inline = a["loc"] == val["loc"] and val["start"] <= a["start"] < a["end"] <= val["end"]
            require(inline or (vc and cell and vc != cell and v.aligned(vc, cell)), "unbound_unit")
    if vc:
        for x in refs:
            cell = s["sources"][x["loc"]].get("cell")
            token = units.symbol(x["verbatim_excerpt"].strip())
            if (
                cell
                and cell != vc
                and v.aligned(vc, cell)
                and token
                and any(token in t for _, t in units.UNITS.values())
            ):
                require(token == units.symbol(v.fields(c).get("raw_unit", "")), "header_conflict")


def grounding(s, ids, c, parents):
    # Both ends of the same range can repeat the identical symbol.
    facts = [x for x in c["facts"] if x["field"] != "raw_unit"]
    units_ = [x for x in c["facts"] if x["field"] == "raw_unit"]
    if (
        c["kind"] != "spec"
        or not units_
        or not any(x["field"] == "raw_value" and x["loc"] == units_[0]["loc"] for x in facts)
    ):
        return v.validate_claim(s, ids, c, parents)
    require(len(units_) == 1, "ambiguous_quote")
    u = units_[0]
    a = u["verbatim_excerpt"]
    refs = v.validate_claim(s, ids, dict(c, facts=facts), parents)
    val = next(x for x in refs if x.get("field") == "raw_value")
    require(a.strip() and u["loc"] == val["loc"], "ambiguous_quote")
    raw = val["verbatim_excerpt"]
    matches = list(re.finditer(re.escape(a), raw))
    require(
        matches and all(x.start() and raw[: x.start()].rstrip()[-1:].isdigit() for x in matches),
        "unbound_unit",
    )
    return refs + [
        dict(u, start=val["start"] + x.start(), end=val["start"] + x.end()) for x in matches
    ]


def assess(s, ids, rows, review, *, legacy=False):
    require(not s["block"], "protected")
    ds = []
    parents = {}
    accepted = {}
    claims = []
    for c in sorted(rows, key=lambda x: x["kind"] != "sale"):
        d = dict(candidate=c, status="held", reason="first_" + c["status"])
        ds.append(d)
        try:
            if c["status"] != "propose":
                if c["status"] == "exclude" and c["evidence"]:
                    d["grounding"] = v.locate(s, ids, c["facts"] + c["evidence"])
                    d["status"] = "excluded"
                continue
            refs = d["grounding"] = grounding(s, ids, c, parents)
            check_scope(c, s, refs)
            require((c["kind"] == "spec") == bool(c["unit"]), "unit_shape")
            if c["kind"] == "sale":
                parents[c["id"]] = c
            accepted[c["id"]] = d
            claims.append(
                dict(
                    id=c["id"],
                    kind=c["kind"],
                    parent=c["parent"],
                    role=c["role"],
                    configuration=c["configuration"],
                    unit=c["unit"],
                    **v.fields(c),
                    refs=[[x["loc"], x["verbatim_excerpt"]] for x in c["facts"] + c["evidence"]],
                )
            )
        except ValueError as e:
            d["reason"] = str(e)
    if not claims:
        return ds
    reviews = review(claims)
    if Counter(r["id"] for r in reviews) != Counter(accepted.keys()):
        for d in accepted.values():
            d["reason"] = "review_missing_or_invalid"
        return ds
    for r in reviews:
        d = accepted[r["id"]]
        c = d["candidate"]
        d.update(review=r, reason="review_" + r["verdict"])
        try:
            d["review_grounding"] = v.locate(s, ids, r["citations"])
            if r["verdict"] != "confirm":
                continue
            require(
                not r["issues"]
                and r["reason"].strip()
                and any(x["use"] == "support" for x in r["citations"]),
                "review_unresolved",
            )
            check_scope(c, s, d["grounding"] + d["review_grounding"])
            if c["kind"] == "spec":
                d["normalization"] = specification(c, r, legacy=legacy)
            d.update(status="confirmed", reason="confirmed")
        except ValueError as e:
            d["reason"] = str(e)
    return ds


def nano(i, o, cached=0):
    n = 100 * i - 90 * cached + 500 * o
    require(n == round(llm.price(i, o, cached) * 1e9), "price drift")
    return n


class Journal:
    """A committed line ends with LF. A trailing fragment never authorizes a send."""

    def __init__(self, path, restore, live):
        self.path = path
        self.tail = "0" * 64
        self.n = 0
        if path.exists():
            with path.open("rb") as f:
                while True:
                    pos = f.tell()
                    raw = f.readline()
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        require(live, "partial checkpoint")
                        path.with_suffix(".partial." + sha256(raw).hexdigest()).write_bytes(raw)
                        with path.open("r+b") as out:
                            out.truncate(pos)
                            sync(out)
                        print("recovered trailing fragment", pos)
                        break
                    h = sha256(raw[:-1]).hexdigest()
                    x = json.loads(raw)
                    require(
                        x.pop("prev") == self.tail
                        and x.pop("seq") == self.n + 1
                        and x.pop("checksum") == digest(x),
                        "corrupt checkpoint",
                    )
                    self.n += 1
                    self.tail = h
                    restore(x, [pos, h])
        self.live = live

    def add(self, x):
        require(self.live, "offline write")
        with self.path.open("ab") as f:
            ref = line(f, dict(x, prev=self.tail, seq=self.n + 1, checksum=digest(x)))
            sync(f)
        self.tail = ref[1]
        self.n += 1
        return ref


RETRY = {"http_429", "http_500", "http_502", "http_503", "http_504"}
FATAL = {
    "model_mismatch",
    "usage_invalid",
    "http_400",
    "http_401",
    "http_403",
    "http_404",
    "PermissionError",
    "SSLCertVerificationError",
    "gaierror",
    "ConnectionRefusedError",
    "blocked_response",
}


class Ledger:
    def __init__(self, path, live, workers=10):
        require(1 <= workers <= 16, "workers")
        self.lock = Condition(RLock())
        self.limit = self.maximum = workers
        self.live = live
        self.active = self.peak = self.good = self.cost = self.settled = 0
        self.halt = None
        self.attempts = []
        self.latest = {}
        self.seen = set()
        self.log = Journal(path, self.restore, live)
        for t in self.attempts:
            if t["status"] == "reserved":
                t.update(status="unknown")
        self.key = None

    def restore(self, x, ref):
        if x["status"] == "reserved":
            self.admit(x)
        else:
            self.finish(x, ref)

    def admit(self, x):
        h = x["hash"]
        old = self.latest.get(h)
        require(not old or (old["status"] in RETRY and old["try"] < 3), "duplicate request")
        require(
            x["attempt"] == len(self.attempts) + 1 and x["try"] == (old["try"] + 1 if old else 1),
            "attempt order",
        )
        require(x["reserve"] == nano(x["i"], x["o"]), "bad reservation")
        require(len(self.attempts) < LIMIT and self.cost + x["reserve"] <= CAP, "budget_limit")
        self.attempts.append(x)
        self.cost += x["reserve"]
        self.latest[h] = x

    def finish(self, x, ref):
        t = self.attempts[x["attempt"] - 1]
        require(t["status"] == "reserved" and t["hash"] == x["hash"], "invalid settlement")
        if "usage" in x:
            a, b, c = x["usage"]
            require(0 <= c <= a <= t["i"] and 0 <= b <= t["o"], "usage bound")
            price = nano(a, b, c)
            self.cost += price - t["reserve"]
            self.settled += price
            t.update(usage=x["usage"], price=price)
        t.update(status=x["status"], ref=ref, elapsed=x["elapsed"])
        if t["status"] == "completed":
            require("usage" in x and x["model"] == llm.MODEL, "missing usage")

    def invoke(self, req, k, stage, part, group, *, extended=False):
        h = sha256(req).hexdigest()
        i = max(20000 if stage == 1 else 12000, len(req) + 2048)
        o = OUTPUTS[stage - 1] * (2 if extended else 1)
        if extended:
            require(json.loads(req)["max_output_tokens"] == o, "retry output bound")
        reserve = nano(i, o)
        while True:
            with self.lock:
                t = self.latest.get(h)
                if t:
                    require(
                        (t["listing"], t["stage"], t["part"], t["group"], t["i"], t["o"])
                        == (k, stage, part, group, i, o),
                        "request drift",
                    )
                    if t["status"] == "completed":
                        self.seen.add(h)
                        return fetch(self.log.path, t["ref"])["rows"]
                    if t["status"] not in RETRY or t["try"] >= 3 or not self.live:
                        self.seen.add(h)
                        return None
                if not self.live:
                    raise ValueError("missing saved response")
                if self.halt:
                    return None
                if self.active >= self.limit:
                    self.lock.wait()
                    continue
                if len(self.attempts) >= LIMIT or self.cost + reserve > CAP:
                    if self.active and len(self.attempts) < LIMIT:
                        self.lock.wait()
                        continue
                    self.halt = "budget_limit"
                    self.lock.notify_all()
                    return None
                if self.key is None:
                    self.key = llm.credentials()
                    require(self.key, "credentials_or_model")
                entry = dict(
                    hash=h,
                    listing=k,
                    stage=stage,
                    part=part,
                    group=group,
                    i=i,
                    o=o,
                    reserve=reserve,
                    attempt=len(self.attempts) + 1,
                    status="reserved",
                    at=now(),
                    concurrency=self.active + 1,
                    **{"try": t["try"] + 1 if t else 1},
                )
                self.admit(entry)
                self.log.add(entry)
                self.active += 1
                self.peak = max(self.peak, self.active)
            start = time.monotonic()
            status, res = llm.send(req, self.key)
            x = dict(
                hash=h,
                attempt=entry["attempt"],
                elapsed=round(time.monotonic() - start, 3),
                at=now(),
            )
            if status == "received" and isinstance(res, dict):
                usage = res.get("usage") or {}
                if not isinstance(usage, dict):
                    usage = {}
                detail = usage.get("input_tokens_details") or {}
                a, b, c = (
                    usage.get("input_tokens"),
                    usage.get("output_tokens"),
                    detail.get("cached_tokens", 0) if isinstance(detail, dict) else None,
                )
                if all(type(n) is int for n in (a, b, c)) and 0 <= c <= a <= i and 0 <= b <= o:
                    x.update(usage=[a, b, c], model=res.get("model"))
                    try:
                        inp = json.loads(json.loads(req)["input"])
                        x["rows"] = checked(res, inp.get("claims"))
                        status = "completed"
                    except (ValueError, KeyError, TypeError, AttributeError) as ex:
                        status = str(ex) if type(ex) is ValueError else "bad_response"
                        x["output"] = res.get("output")
                else:
                    status = "usage_invalid"
            elif status not in RETRY | FATAL and not status.startswith("http_"):
                x["error"] = status
                status = "unknown"
            x["status"] = status
            with self.lock:
                self.finish(x, self.log.add(x))
                self.active -= 1
                self.seen.add(h)
                if status in FATAL:
                    self.halt = status
                if status == "http_429":
                    self.limit = max(1, self.limit // 2)
                    self.good = 0
                elif status == "completed":
                    self.good += 1
                    if self.good >= 25:
                        self.limit = min(self.maximum, self.limit + 1)
                        self.good = 0
                self.lock.notify_all()
            if status not in RETRY or entry["try"] >= 3:
                return x.get("rows")
            time.sleep(2 ** entry["try"] + random.random())

    def summary(self):
        with self.lock:
            return dict(
                calls=len(self.attempts),
                settled=self.settled / 1e9,
                outstanding=(self.cost - self.settled) / 1e9,
                statuses=Counter(t["status"] for t in self.attempts),
                retries=len(self.attempts) - len(self.latest),
                tokens=[sum(t.get("usage", [0] * 3)[j] for t in self.attempts) for j in range(3)],
                peak=max([t["concurrency"] for t in self.attempts], default=0),
                limit=self.limit,
            )


def process(m, k, group, ledger):
    legacy = not ledger.live and m.get("contract", {}).get("version", "l4v21-1") == "l4v21-1"
    s = fetch(INPUT, m["refs"][k])
    require(s["source"]["listing"] == k and s["restored"] and k in m[group], "scope")
    row = dict(listing=k, group=group, block=s["block"], decisions=[], failures=[])
    if s["block"]:
        return row
    ds = row["decisions"]
    for part, ids in enumerate(s["groups"]):

        def ask(claims=None, *, ids=ids, part=part):
            stage = 1 if claims is None else 2
            req = request(s, ids, claims, legacy=legacy)
            result = ledger.invoke(req, k, stage, part, group)
            prev = ledger.latest.get(sha256(req).hexdigest())
            if (
                result is None
                and k in m.get("repair_list", [])
                and prev
                and prev["status"] == "incomplete"
                and prev["usage"][1] == prev["o"]
            ):
                retry = pack(dict(json.loads(req), max_output_tokens=2 * prev["o"])).encode()
                result = ledger.invoke(retry, k, stage, part, group, extended=True)
            if result is None:
                row["failures"].append([part, stage])
                return []
            validator = LEGACY_VALIDATOR if legacy and stage == 2 else VALIDATORS[stage - 1]
            require(
                len(set(c["id"] for c in result)) == len(result)
                and validator.is_valid({"candidates" if stage == 1 else "reviews": result}),
                "saved contract",
            )
            return result

        sub = assess(s, ids, ask(), ask, legacy=legacy)
        for d in sub:
            d["part"] = part
            if len(s["groups"]) > 1:
                c = d["candidate"]
                c["id"] = str(part) + "_" + c["id"]
                if c["parent"]:
                    c["parent"] = str(part) + "_" + c["parent"]
                if c["kind"] != "sale" and d["status"] == "confirmed":
                    d.update(status="held", reason="split_context")
        ds.extend(sub)
    if len(s["groups"]) > 1:
        unresolved = {
            v.fields(d["candidate"]).get("model")
            for d in ds
            if d["candidate"]["kind"] == "sale"
            and d.get("review", {}).get("verdict") in ("hold", "reject")
        }
        for d in ds:
            if d["status"] == "confirmed" and (
                row["failures"] or v.fields(d["candidate"]).get("model") in unresolved
            ):
                d.update(status="held", reason="split_conflict")
    row["decisions"] = v.resolve(ds)
    return row


@contextmanager
def offline():
    with (
        patch.object(llm, "credentials", side_effect=AssertionError("offline")),
        patch.object(llm, "send", side_effect=AssertionError("offline")),
    ):
        yield


def advance(m, group, ledger, done, journal, keys):
    started = time.monotonic()
    stats = Counter()

    def worker(k):
        if k in done:
            return fetch(journal.path, done[k])
        if ledger.halt:
            return None
        return process(m, k, group, ledger)

    with ThreadPoolExecutor(max_workers=ledger.maximum) as pool:
        for a in range(0, len(keys), 32):
            for n, row in enumerate(pool.map(worker, keys[a : a + 32]), a + 1):
                if row is None:
                    continue
                k = row["listing"]
                if k not in done and not (row["failures"] and ledger.halt):
                    done[k] = journal.add(row)
                stats["blocked"] += bool(row["block"])
                stats["failed"] += bool(row["failures"])
                for d in row["decisions"]:
                    stats[
                        d["candidate"]["kind"] if d["status"] == "confirmed" else d["status"]
                    ] += 1
                if n % 100 == 0 or n == len(keys) or n == 40:
                    print(
                        group,
                        n,
                        dict(stats),
                        ledger.summary(),
                        round(time.monotonic() - started, 1),
                        flush=True,
                    )
            if ledger.halt:
                break
    if ledger.halt:
        raise ValueError(ledger.halt)
    return stats


def state(m, live):
    ledger = Ledger(DIR / "requests.jsonl", live, m["workers"])
    done = {}

    def restore(x, ref):
        k = x["listing"]
        if k in done:
            require(
                k in m.get("repair_list", [])
                and fetch(DIR / m.get("decisions", "decisions.jsonl"), done[k])["failures"]
                and not x["failures"],
                "duplicate result",
            )
        require(k in m[x["group"]], "unexpected result")
        done[k] = ref

    journal = Journal(DIR / m.get("decisions", "decisions.jsonl"), restore, live)
    return ledger, done, journal


def audit_row(s, row):
    n = 0
    for d in row["decisions"]:
        if d["status"] != "confirmed":
            continue
        require(
            not row["block"]
            and d["candidate"]["status"] == "propose"
            and d["review"]["verdict"] == "confirm",
            "unverified load",
        )
        for q in d["grounding"] + d["review_grounding"]:
            loc = s["sources"][q["loc"]]
            require(loc["text"][q["start"] : q["end"]] == q["verbatim_excerpt"], "source mismatch")
            n += 1
        if d["candidate"]["kind"] == "spec":
            require(
                specification(d["candidate"], d["review"]) == d["normalization"], "recalculation"
            )
    return n


def packet(m, s, row):
    k = row["listing"]
    group = row["group"]
    packets = v.packets(
        dict(
            samples={k: s},
            decisions={k: row["decisions"]},
            started_at=m[group + "_start"],
            finished_at=m[group + "_end"],
            selection=m[group],
        )
    )
    if not packets:
        return None
    (p,) = packets
    dev = "s3://venfit-l4v21-development-only/"
    p["run"].update(
        manifest_uri=dev + group + "/" + m["selection_sha256"] + "/manifest.json",
        result_uri=dev + "validation/" + NAME + "/" + RESULT.name,
    )
    for item in p["items"]:
        for e in item["evidence"]:
            e["s3_uri"] = e["s3_uri"].replace(v.DEV, dev)
    # Existing v2.database registers its fixed development graph tag.
    require(p["graph_version_tag"] == v.GRAPH, "graph tag")
    return p


def compare(pilot):
    old = v.read(v.OUT)["decisions"]

    def claims(data):
        out = defaultdict(list)
        for k, ds in data.items():
            parents = {
                (d["part"], d["candidate"]["id"]): v.fields(d["candidate"])
                for d in ds
                if d["candidate"]["kind"] == "sale"
            }
            for d in ds:
                c = d["candidate"]
                f = v.fields(c)
                parent = f if c["kind"] == "sale" else parents.get((d["part"], c["parent"]), {})
                key = (
                    k,
                    c["kind"],
                    parent.get("model") or parent.get("product_name"),
                    f.get("spec_name") or f.get("vendor_name"),
                    f.get("raw_value"),
                    c["role"] if c["kind"] == "vendor" else None,
                )
                out[key].append(d)
        return out

    left, right = claims(old), claims(pilot)

    def confirmed(ds):
        return next((d for d in ds if d["status"] == "confirmed"), None)

    kept = Counter()
    lost = []
    new = []
    for key, ds in left.items():
        if confirmed(ds):
            if confirmed(right.get(key, [])):
                kept[key[1]] += 1
            else:
                lost.append([key, [d["reason"] for d in right.get(key, [])]])
    for key, ds in right.items():
        d = confirmed(ds)
        if d and key[1] == "spec" and not confirmed(left.get(key, [])):
            reasons = [x["reason"] for x in left.get(key, [])]
            new.append([key, reasons, d["normalization"]["route"]])
    return dict(
        kept=kept,
        lost=lost,
        new=new,
        recovered=sum(
            route == "extended"
            and bool({"unsupported_unit", "unsupported_expression"} & set(reasons))
            for _, reasons, route in new
        ),
    )


def db_run(rows, calls, path, verify):
    require(rows, "empty seed")
    info = v.database(rows, dict(calls=calls), path, verify)
    p, r = info["primary"], info["restore"]
    require(
        p["counts"] == r["counts"]
        and p["snapshot_sha256"] == r["snapshot_sha256"]
        and r["constraints"] == 262
        and not p["counts"]["vendor"],
        "restore failed",
    )
    require(
        all(not t["inserted"] for run in p["runs"][1:] for t in run["counts"].values()),
        "non-idempotent",
    )
    return info


def count_row(stats, row):
    stats["fixed"] += 1
    stats["blocked"] += bool(row["block"])
    stats["failed"] += bool(row["failures"])
    stats["success"] += not row["failures"] and not row["block"]
    loaded = False
    for d in row["decisions"]:
        c = d["candidate"]
        kind = c["kind"]
        stats[kind + "_candidates"] += 1
        stats[kind + "_first_" + c["status"]] += 1
        if d.get("review"):
            stats[kind + "_review_" + d["review"]["verdict"]] += 1
        if d["status"] == "confirmed":
            stats[kind] += 1
            loaded = True
            if kind == "vendor":
                stats["role_" + c["role"]] += 1
            if kind == "spec":
                stats["route_" + d["normalization"]["route"]] += 1
        else:
            stats[kind + "_" + d["status"]] += 1
            stats[kind + "." + d["reason"]] += 1
    stats["loaded"] += loaded
    stats["held_posts"] += not loaded and not row["block"] and not row["failures"]


def evaluate(m, group, verify=False, span=None):
    import tempfile

    ledger, done, journal = state(m, False)
    keys = m[group] if not span else m[group][span[0] - 1 : span[1]]
    require(keys and set(keys) <= set(done), "missing decisions")
    stats = defaultdict(Counter)
    counts = defaultdict(Counter)
    quotes = 0
    rows = []
    pilot = {}
    holds = review_holds() if group == "main" else {}
    matched = set()
    for k in keys:
        s = fetch(INPUT, m["refs"][k])
        row = fetch(journal.path, done[k])
        for a in ("checksum", "seq", "prev"):
            row.pop(a)
        require(row == process(m, k, group, ledger), "decision drift " + k)
        matched.update(apply_holds(row, holds))
        require(filehash(p5.L0 / s["source"]["path"]) == s["source"]["sha256"], "L0 drift")
        quotes += audit_row(s, row)
        if group == "pilot":
            pilot[k] = row["decisions"]
        mall = s["source"]["mall"]
        for key in ("total", mall):
            count_row(stats[key], row)
        for d in row["decisions"]:
            c = d["candidate"]
            if c["kind"] != "spec":
                continue
            f = v.fields(c)
            norm = d.get("normalization", {})
            unit = pack(
                [f.get("raw_unit"), (c["unit"] or {}).get("canonical_unit"), norm.get("base")]
            )
            u = counts[unit]
            u["candidate"] += 1
            u["normalized"] += bool(norm.get("base"))
            u["raw_only"] += bool(
                d.get("review", {}).get("unit") and d["review"]["unit"]["unit_status"] == "raw_only"
            )
            u[d["status"]] += 1
            if d["status"] == "confirmed" and norm.get("basis") == "contextual":
                u["contextual"] += 1
        if not span:
            p = packet(m, s, row)
            if p:
                rows.append(p)
    calls = [t for t in ledger.attempts if t["group"] == group and t["listing"] in keys]
    require(ledger.seen == {t["hash"] for t in calls}, "unmatched calls")
    print(group, "replayed", len(keys), quotes, dict(stats["total"]), flush=True)
    if span:
        return
    require(matched == set(holds), "unmatched audit hold")
    t = stats["total"]
    items = [i for p in rows for i in p["items"]]
    t.update(
        dict(
            with_specs=sum(bool(i["specs"]) for i in items),
            with_relations=sum(bool(i["suppliers"]) for i in items),
        )
    )
    require(len(items) == t["sale"], "items")
    info = dict(
        stats=stats,
        units=counts,
        quotes=quotes,
        calls=len(calls),
        packets_sha256=digest(rows),
        statuses=Counter(x["status"] for x in calls),
        retry_count=sum(x["try"] > 1 for x in calls),
        tokens=[sum(x.get("usage", [0, 0, 0])[i] for x in calls) for i in range(3)],
    )
    for n in (1, 2):
        stage = [a for a in calls if a["stage"] == n]
        info["stage" + str(n)] = dict(
            attempts=len(stage),
            posted=len({a["listing"] for a in stage}),
            successful_posts=len({a["listing"] for a in stage if a["status"] == "completed"}),
            success=sum(a["status"] == "completed" for a in stage),
            max_input=max([a["usage"][0] for a in stage if a.get("usage")], default=0),
        )
    if group == "pilot":
        info["comparison"] = compare(pilot)
        with tempfile.TemporaryDirectory(dir=DIR) as tmp:
            info["database"] = db_run(rows, len(calls), Path(tmp) / "seed.sql", False)
    else:
        info["audit_holds"] = holds
        path = DIR / "phase6.jsonl"
        if verify:
            with path.open("rb") as f:
                for p in rows:
                    require(f.readline() == pack(p).encode() + b"\n", "packet drift")
                require(not f.read(1), "extra packet")
        else:
            with path.open("wb") as f:
                for p in rows:
                    line(f, p)
        info["database"] = db_run(rows, len(calls), SQL, verify)
    for field, table in [
        ("loaded", "listing"),
        ("sale", "listing_item"),
        ("spec", "product_spec"),
        ("vendor", "supply_relation"),
    ]:
        require(t[field] == info["database"]["primary"]["counts"][table], "DB count " + field)
    return info


def gate_a():
    import unittest

    suite = unittest.defaultTestLoader.loadTestsFromNames(
        ["tests.test_l4v2_pipeline", "tests.test_l4v2_batch"]
    )
    with offline():
        result = unittest.TextTestRunner().run(suite)
    require(result.wasSuccessful() and result.testsRun >= 45, "Gate A")
    return result.testsRun


def contract(*, legacy=False):
    return dict(
        prompts=[FIRST, LEGACY_SECOND] if legacy else PROMPTS,
        schemas=[EXTRACT, LEGACY_REVIEW] if legacy else SCHEMAS,
        output=OUTPUTS,
        units=units.VERSION,
        registry=digest([units.UNITS, units.SPELL, sorted(units.CONTEXT)]),
        model=llm.MODEL,
        store=False,
        limits=[LIMIT, CAP],
        version="l4v21-1" if legacy else "l4v21-2",
    )


def live_run(m, group):
    tests = gate_a()
    if "contract" not in m:
        require(group == "pilot" and not (DIR / "requests.jsonl").exists(), "existing ledger")
        m.update(contract=contract(), tests=tests)
    require(m["contract"] == contract(), "contract drift")
    if group == "main":
        pilot = v.read(DIR / "pilot-v2.json")
        require(
            m.get("pilot_accepted") == digest(pilot)
            and m["selection_sha256"] == pilot["selection_sha256"],
            "Gate B missing",
        )
    ledger, done, journal = state(m, True)
    m.setdefault(group + "_start", now())
    m.setdefault("sessions", []).append(
        dict(group=group, at=now(), calls_before=len(ledger.attempts))
    )
    save(MAN, m)
    keys = m[group]
    if group == "main" and not m.get("initial_check"):
        advance(m, group, ledger, done, journal, keys[:40])
        main = [t for t in ledger.attempts if t["group"] == "main"]
        projection = sum(t.get("price", t["reserve"]) for t in main) * 50 + sum(
            t.get("price", t["reserve"]) for t in ledger.attempts if t["group"] == "pilot"
        )
        print("first 40 projection", projection / 1e9, "USD", len(main) * 50, "calls", flush=True)
        require(
            projection <= CAP and len(main) * 50 + len(ledger.attempts) - len(main) <= LIMIT,
            "projected budget",
        )
        m["initial_check"] = dict(
            at=now(), calls=len(main), projected_cost=projection / 1e9, estimates=ledger.summary()
        )
        save(MAN, m)
    advance(m, group, ledger, done, journal, keys)
    require(set(keys) <= set(done), "incomplete")
    m.setdefault(group + "_end", now())
    save(MAN, m)
    if group == "pilot":
        with offline():
            pilot = evaluate(m, "pilot")
        pilot.update(selection_sha256=m["selection_sha256"], usage=ledger.summary())
        save(DIR / "pilot-v2.json", pilot)
        print("pilot", pilot["comparison"], flush=True)


def recalculate(m):
    require(
        not m.get("main_start")
        and m["pilot_end"]
        and m["contract"] == dict(contract(), units="l4v21-units-1"),
        "pilot contract",
    )
    ledger, done, j = state(m, False)
    target = DIR / "decisions_v2.jsonl"
    with target.open("wb"):
        pass
    revised = Journal(target, None, True)
    changes = []
    for k in m["pilot"]:
        row = process(m, k, "pilot", ledger)
        original = fetch(j.path, done[k])
        if row["decisions"] != original["decisions"]:
            changes.append(k)
        revised.add(row)
    m.update(
        decisions=target.name,
        contract=contract(),
        revision=dict(
            previous=filehash(j.path),
            old_contract=m["contract"],
            affected=changes,
            reason="bound and expression preservation",
        ),
    )
    m["tests"] = gate_a()
    pilot = evaluate(m, "pilot")
    pilot.update(selection_sha256=m["selection_sha256"], usage=ledger.summary())
    save(DIR / "pilot-v2.json", pilot)
    save(MAN, m)
    print("recomputed", changes, pilot["database"]["restore"]["counts"])


def accept(m):
    info = v.read(DIR / "pilot-v2.json")
    t = info["stats"]["total"]
    parts = sum(int(k) * n for k, n in m["parts"].items())
    led, done, j = state(m, False)
    require(
        t["fixed"] == 48
        and t["spec"] > 14
        and t.get("route_extended", 0) > 0
        and t["blocked"] == 9,
        "Gate B",
    )
    require(
        len(led.attempts) + 2 * parts <= LIMIT
        and led.cost * (1 + 2 * parts / info["calls"]) <= CAP,
        "pilot projection",
    )
    m.update(pilot_accepted=digest(info), gate_b_at=now())
    save(MAN, m)
    print(
        "Gate B",
        parts,
        len(led.attempts) + 2 * parts,
        led.cost * (1 + 2 * parts / info["calls"]) / 1e9,
    )


def repair(m):
    require("main_end" in m and not RESULT.exists(), "repair phase")
    m["tests"] = gate_a()
    ledger, done, j = state(m, True)
    failed = {k for k in m["main"] if fetch(j.path, done[k])["failures"]}
    selected = sorted(
        {
            t["listing"]
            for t in ledger.attempts
            if t["listing"] in failed and t["status"] == "incomplete" and t["usage"][1] == t["o"]
        }
    )
    m.setdefault("repair_list", selected)
    m.setdefault("first_pass_end", m["main_end"])
    m["sessions"].append(dict(group="repair", at=now(), calls_before=len(ledger.attempts)))
    save(MAN, m)
    for k in m["repair_list"]:
        if k not in failed:
            continue
        row = process(m, k, "main", ledger)
        require(not row["failures"], "incomplete repair " + k)
        j.add(row)
        print("restored", k, flush=True)
    m["main_end"] = now()
    save(MAN, m)
    print(ledger.summary())


def review_holds():
    path = DIR / "audit_holds.json"
    return v.read(path) if path.exists() else {}


def apply_holds(row, holds):
    # Post-review can only remove a confirmed child. Separate from both model responses.
    matched = set()
    for d in row["decisions"]:
        if d["status"] != "confirmed" or not holds:
            continue
        h = digest(d)
        if h in holds and holds[h]["listing"] == row["listing"]:
            require(d["candidate"]["kind"] != "sale" and holds[h]["reason"], "bad audit hold")
            d.update(status="held", reason="audit_hold")
            matched.add(h)
    return matched


def review_sample(m, info, group="main"):
    # Rank each confirmed fact before reading the sample. Keep contextual conversions separately.
    ledger, done, j = state(m, False)
    links = {(x["listing"], x["ref"]): x for x in info["database"]["links"]}
    seed = "Venfit-L4V21-AUDIT-20261224"
    selected = []
    risky = []
    strata = defaultdict(list)
    for k in m[group]:
        row = fetch(j.path, done[k])
        apply_holds(row, info.get("audit_holds", {}))
        s = fetch(INPUT, m["refs"][k])
        sales = {}
        for d in row["decisions"]:
            if d["status"] != "confirmed":
                continue
            c = d["candidate"]
            ref = str(d["part"]) + "." + c["id"]
            link = links[k, ref]
            f = v.fields(c)
            norm = d.get("normalization", {})
            r = norm.get("route")
            if c["kind"] == "sale":
                sales[c["id"]] = f.get("model") or f.get("product_name")
            category = r or (c["role"] if c["kind"] == "vendor" else "sale")
            if category == "L2" and not norm.get("base"):
                category = "number"
            if norm.get("basis") == "contextual":
                category = "contextual"
            cite = []
            for x in d["grounding"] + d["review_grounding"]:
                loc = s["sources"][x["loc"]]
                coords = loc.get("cell")
                pos = x["loc"] + "[" + str(x["start"]) + "," + str(x["end"]) + ")"
                if coords:
                    pos += " " + pack(coords)
                val = [pos, x["verbatim_excerpt"]]
                if val not in cite:
                    cite.append(val)
            example = dict(
                listing=k,
                category=category,
                model=sales[c["parent"] or c["id"]],
                fields=f,
                symbol=norm.get("canonical"),
                normalized=norm.get("product_spec", {}).get("spec_data"),
                reason=d["review"]["reason"],
                citations=cite,
                ref=ref,
                item=link["item"],
                eid=link["evidence"],
                rank=digest([seed, k, ref]),
            )
            strata[k.split(":")[0], category].append(example)
            if category == "contextual" or norm.get("canonical") in ("PS", "hp", "K", "°F", "psi"):
                risky.append(example)
    for group_rows in strata.values():
        group_rows.sort(key=lambda x: x["rank"])
    # One per mall, then one per type and the rest by hash rank.
    entries = sorted((x for rows in strata.values() for x in rows), key=lambda x: x["rank"])
    require(len(entries) == len(links), "audit link coverage")
    if group == "pilot":
        return [x for x in entries if x["normalized"]], risky
    for by in (lambda x: x["listing"].split(":")[0], lambda x: x["category"]):
        seen = {by(x) for x in selected}
        for x in entries:
            if by(x) not in seen:
                selected.append(x)
                seen.add(by(x))
    for x in entries:
        if len(selected) >= 30:
            break
        if x not in selected:
            selected.append(x)
    return selected, risky


def finish(m, verify, docs):
    tests = gate_a()
    with offline():
        pilot = evaluate(m, "pilot", verify)
        previous = v.read(DIR / "pilot-v2.json")
        require(
            digest(previous) == m["pilot_accepted"]
            and all(digest(pilot[k]) == digest(previous[k]) for k in pilot),
            "pilot replay",
        )
        main = evaluate(m, "main", verify)
        ledger, done, j = state(m, False)
        require(
            len(done) == 2048 and len(ledger.attempts) == pilot["calls"] + main["calls"], "coverage"
        )
        result = dict(
            tests=tests,
            manifest_sha256=filehash(MAN),
            pilot=pilot,
            main=main,
            usage=ledger.summary(),
            hashes={
                p.name: filehash(p)
                for p in (INPUT, POP, j.path, ledger.log.path, DIR / "phase6.jsonl", SQL)
            },
            versions={
                p.name: filehash(p)
                for p in (Path(__file__), Path(units.__file__), ROOT / "tests/test_l4v2_batch.py")
            },
            documents_changed=docs,
        )
        result["audit"], result["high_risk"] = review_sample(m, main)
        result["usage"].update(
            output_retries=len(m.get("repair_list", [])),
            total_retries=result["usage"]["retries"] + len(m.get("repair_list", [])),
        )
        result["checks"] = dict(
            protected_bypass=0,
            unreviewed_loads=0,
            quote_mismatch=0,
            pending=0,
            records=len(done),
            duplicates=len(done) - len(set(done)),
        )
        check(m, True)
        if verify:
            expected = v.read(RESULT)
            for key in result:
                if key not in ("documents_changed", "versions"):
                    require(digest(result[key]) == digest(expected[key]), "offline drift " + key)
            print("verified", docs, result["versions"] == expected["versions"])
        else:
            save(RESULT, result)
        print(main["database"]["restore"], result["usage"])


@contextmanager
def exclusive():
    import msvcrt

    DIR.mkdir(parents=True, exist_ok=True)
    with (DIR / "run.lock").open("a+b") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def cli():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices="prepare pilot recalculate accept run resume repair export replay".split(),
    )
    parser.add_argument("--workers", type=int, default=10, choices=range(1, 17))
    parser.add_argument("--group", choices=["pilot", "main"])
    parser.add_argument("--span", nargs=2, type=int)
    args = parser.parse_args()
    cmd = args.command
    if cmd == "prepare":
        with exclusive(), offline():
            return prepare()
    with exclusive():
        m = v.read(MAN)
        if cmd in ("run", "pilot", "resume"):
            m["workers"] = args.workers
        docs = check(m, cmd == "replay")
        if cmd in ("pilot", "run", "resume"):
            group = (
                "pilot"
                if cmd == "pilot" or (cmd == "resume" and not m.get("pilot_accepted"))
                else "main"
            )
            require(not m.get(group + "_end"), "group already finished")
            return live_run(m, group)
        if cmd == "recalculate":
            with offline():
                return recalculate(m)
        require(
            m["contract"] == contract()
            or (cmd == "replay" and m["contract"] == contract(legacy=True)),
            "contract drift",
        )
        if cmd == "repair":
            return repair(m)
        with offline():
            if cmd == "accept":
                return accept(m)
            if args.group or args.span:
                require(cmd == "replay", "range only on replay")
                group = args.group or "main"
                if args.span:
                    require(1 <= args.span[0] <= args.span[1] <= len(m[group]), "range")
                a = evaluate(m, group, True, args.span)
                if a and (group == "pilot" or RESULT.exists()):
                    expected = (
                        v.read(DIR / "pilot-v2.json")
                        if group == "pilot"
                        else v.read(RESULT)["main"]
                    )
                    require(all(digest(a[k]) == digest(expected[k]) for k in a), "replay mismatch")
                return
            finish(m, cmd == "replay", docs)


if __name__ == "__main__":
    cli()
