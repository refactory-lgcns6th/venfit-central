"""Run with python -m pipeline.run_continuous from the handoff root."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, nullcontext
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile

from entity_resolution import resolve as er
from jsonschema import Draft202012Validator, ValidationError
from l4 import table_extractor as te
from l4 import v2_batch as batch
from l4 import v2_media_vision as vision
from l4.company_completion import complete_company
from l4.model_completion import complete_models
from l4.v2_media_vision import m, pack, require, v
from pipeline import unified

ROOT = v.ROOT
PILOT = "continuous_pilot20"
VISION_HISTORY = "7e39e4ebf03794e52d5b4751fe62238cfebac289b500ebf7d2b1301e6c6f9758"
# Observation and zero-based extraction index, frozen before the new readings.
SAMPLE = [
    (3648, 0),
    (4355, 0),
    (3438, 1),
    (4663, 4),
    (4667, 0),
    (4709, 0),
    (3499, 1),
    (5204, 6),
    (4854, 1),
    (4248, 28),
    (4660, 2),
    (4902, 23),
    (3549, 17),
    (5194, 0),
    (5198, 30),
    (1135, 0),
    (3595, 24),
    (4815, 2),
    (4230, 18),
    (4675, 6),
]
RECOVER = {"invalid_json", "output_limit", "reread_mismatch", "review_hold", "model_scope"}
BILLION = 10**9
VISION_CHUNK = 25


def route(reason, cross=False):
    return reason in RECOVER or (cross and reason == "confirmed")


def encode(value):
    return pack(value).encode("utf8")


def version(src):
    return (src.get("listing") or m.listing({"source": src}), src["sha256"], src["url"])


def protected():
    paths = [
        ROOT / "outputs/phase1.sqlite",
        m.bridge.DB,
        m.OLD,
        m.SQL,
        vision.SQL,
        ROOT / "docs/l0_l2_completion_plan.md",
        ROOT / "검수/작업점검.md",
    ]
    return {p.relative_to(ROOT).as_posix(): v.filehash(p) for p in paths}


def vision_batch(req, expected):
    return expected and len(expected) > 1 and req["text"]["format"].get("name") == "vision"


def validate(req, data, expected):
    schema = req["text"]["format"]["schema"]
    if vision_batch(req, expected):
        require(
            isinstance(data, dict) and set(data) == {"rows"} and isinstance(data["rows"], list),
            "invalid rows",
        )
        rows = [r for r in data["rows"] if isinstance(r, dict) and isinstance(r.get("id"), str)]
        counts = Counter(r["id"] for r in rows)
        valid = Draft202012Validator(schema["properties"]["rows"]["items"])
        return [
            r for r in rows if r["id"] in expected and counts[r["id"]] == 1 and valid.is_valid(r)
        ]
    Draft202012Validator(schema).validate(data)
    (rows,) = data.values()
    if req["text"]["format"].get("name") == "table_decisions":
        require(all(r["reason"].strip() for r in rows), "empty table reason")
    if ("specs" in data or "keep" in data) and expected is None:
        return rows
    ids = [r["id"] for r in rows]
    require(all(x.strip() for x in ids) and len(set(ids)) == len(ids), "duplicate_id")
    require(expected is None or set(ids) == set(expected), "review_id")
    return rows


def price(rates, a, b, cached=0, writes=0):
    i, o, read = rates  # nanodollars/token. Default cache writes cost 1.25x.
    return (a - cached) * i + b * o + cached * read + (writes * i + 3) // 4


class Ledger:
    def __init__(self, db, args):
        self.db, self.args = db, args
        self.new = 0
        if not args.offline_verify:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY, data TEXT);
                CREATE TABLE IF NOT EXISTS calls (
                  n INTEGER PRIMARY KEY, hash TEXT, model TEXT, stage TEXT, status TEXT,
                  nano INTEGER, usage TEXT, result TEXT, checksum TEXT);
                CREATE INDEX IF NOT EXISTS request ON calls(hash);
                CREATE TABLE IF NOT EXISTS completed (
                  version TEXT, image TEXT, result TEXT, checksum TEXT, PRIMARY KEY(version,image));
                CREATE TABLE IF NOT EXISTS work (
                  version TEXT, listing TEXT, source_sha256 TEXT, stage TEXT, status TEXT,
                  holds TEXT, pending TEXT, PRIMARY KEY(version,stage));
            """)
        row = db.execute("SELECT data FROM config WHERE id=1").fetchone()
        if row:
            self.config = json.loads(row[0])
            require(args.escalation_model in (None, self.config["model"]), "model changed")
            require(self.config["cross"] == args.cross_check, "cross-check mode changed")
            require(self.config.get("rates", [1000, 5000, 50]) == args.rates, "rate changed")
        else:
            require(
                not args.offline_verify
                and args.escalation_model
                and re.fullmatch(r"gpt-6\.1-[a-z]+", args.escalation_model),
                "configure 6.1 model",
            )
            self.config = dict(
                model=args.escalation_model,
                cross=args.cross_check,
                rates=args.rates,
                started=v.now(),
                protected=protected(),
                structured_completion=True,
                table_reasons=True,
                vision_chunk_size=getattr(args, "vision_chunk_size", None) or VISION_CHUNK,
            )
            with db:
                db.execute("INSERT INTO config VALUES (1,?)", (pack(self.config),))
        self.model = self.config["model"]
        # Checkpoints predating batching contain only single-cell request hashes.
        self.chunk_size = self.config.get("vision_chunk_size", 1)
        require(
            getattr(args, "vision_chunk_size", None) in (None, self.chunk_size),
            "chunk size changed",
        )
        self.rates = {m.MODEL: (100, 500, 10), self.model: tuple(args.rates)}
        require(args.rates == [1000, 5000, 50] or not args.pilot20, "pilot rate")
        self.total, self.nano = db.execute(
            "SELECT count(*),coalesce(sum(nano),0) FROM calls"
        ).fetchone()

    def checkpoint(self, key, image, fn):
        params = (pack(key), image)
        row = self.db.execute(
            "SELECT result,checksum FROM completed WHERE version=? AND image=?", params
        ).fetchone()
        if row:
            require(v.digest(json.loads(row[0])) == row[1], "checkpoint damaged")
            if not self.args.offline_verify:
                return json.loads(row[0])
        require(row or not self.args.offline_verify, "missing checkpoint")
        result = fn()
        if row:
            require(pack(result) == row[0], "replay changed")
        else:
            with self.db:
                self.db.execute(
                    "INSERT INTO completed VALUES (?,?,?,?)",
                    (*params, pack(result), v.digest(result)),
                )
        return result

    def enqueue(self, jobs):
        if not self.args.offline_verify:
            with self.db:
                self.db.executemany(
                    "INSERT OR IGNORE INTO work VALUES (?,?,?,?,'pending','{}','[]')",
                    (
                        (pack(key), key[0], key[1], stage)
                        for key in jobs
                        for stage in ("body", "tables", "residual", "media")
                    ),
                )

    def progress(self, key, stage, status, holds=None, pending=()):
        if not self.args.offline_verify:
            with self.db:
                self.db.execute(
                    "UPDATE work SET status=?,holds=?,pending=? WHERE version=? AND stage=?",
                    (status, pack(holds or {}), pack(pending), pack(key), stage),
                )

    def stage(self, key, stage, fn):
        def process():
            self.progress(key, stage, "pending", pending=[stage])
            return fn()

        result = self.checkpoint(key, stage, process)
        self.progress(
            key, stage, "skipped" if result.get("skipped") else "done", result.get("holds")
        )
        return result

    def call(self, req, stage, expected=None, escalate=False):
        model = self.model if escalate else m.MODEL
        req = dict(req, model=model, store=False, service_tier="default")
        if escalate:
            req.update(
                reasoning={"effort": "high"},
                max_output_tokens=max(4096, req["max_output_tokens"] * 2),
            )
        wire = encode(req)
        h = sha256(wire).hexdigest()
        # A recovery chunk can contain exactly the same locations as the first blind review.
        cached = self.db.execute(
            "SELECT status,result,checksum FROM calls WHERE hash=? AND "
            "(stage LIKE 'vision.recovery_check%') = ? ORDER BY n DESC LIMIT 1",
            (h, stage.startswith("vision.recovery_check")),
        ).fetchone()
        if cached and cached[0] in ("ok", "invalid_json", "output_limit"):
            status, result, checksum = cached
            require(v.digest([h, status, result]) == checksum, "call damaged")
            rows = validate(req, json.loads(result), expected) if status == "ok" else []
            return status, rows, h
        require(not self.args.offline_verify, "missing response")
        bound = len(wire) + 4096
        if isinstance(req["input"], list):
            bound += 100000 - len(req["input"][0]["content"][1]["image_url"])
        out = req["max_output_tokens"]
        rates = self.rates[model]
        require(bound <= 272000, "long context")
        reserve = price(rates, bound, out, writes=bound)
        require(
            self.total < self.args.max_calls and self.nano + reserve <= self.args.max_usd * BILLION,
            "budget_limit",
        )
        key = v.llm.credentials()
        require(key, "credentials unavailable")
        with self.db:
            n = self.db.execute(
                "INSERT INTO calls(hash,model,stage,status,nano) VALUES (?,?,?,'started',?)",
                (h, model, stage, reserve),
            ).lastrowid
        self.total += 1
        self.new += 1
        self.nano += reserve
        status, res = v.llm.send(wire, key)
        used, usage, result, rows = reserve, {}, None, []
        if status == "received":
            usage = res.get("usage") or {}
            a, b = usage["input_tokens"], usage["output_tokens"]
            details = usage.get("input_tokens_details") or {}
            cached_tokens = details.get("cached_tokens", 0)
            writes = details.get("cache_write_tokens", 0)
            require(
                0 <= cached_tokens <= a <= bound and 0 <= b <= out and 0 <= writes <= a, "usage"
            )
            used = price(rates, a, b, cached_tokens, writes)
            require(res.get("model") == model, "unexpected model")
            status = "incomplete"
            if (res.get("incomplete_details") or {}).get("reason") == "max_output_tokens":
                status = "output_limit"
            elif res.get("status") == "completed":
                parts = [p for msg in res["output"] for p in msg.get("content", [])]
                if len(parts) == 1 and parts[0]["type"] == "output_text":
                    try:
                        data = json.loads(parts[0]["text"])
                        rows = validate(req, data, expected)
                        result, status = pack(data), "ok"
                    except (ValueError, ValidationError):
                        status = "invalid_json"
        with self.db:
            self.db.execute(
                "UPDATE calls SET status=?,nano=?,usage=?,result=?,checksum=? WHERE n=?",
                (status, used, pack(usage), result, v.digest([h, status, result]), n),
            )
        self.nano += used - reserve
        print(n, stage, model, status, self.nano / BILLION, flush=True)
        require(status == "ok" or route(status), "API " + status)
        return status, rows, h

    def request(self, req, stage, expected=None, escalate=False):
        status, rows, h = self.call(req, stage, expected, escalate)
        if vision_batch(req, expected) and status in ("invalid_json", "output_limit"):
            return [], h  # No trustworthy IDs. The caller retries each missing cell once.
        if not escalate and route(status):
            status, rows, h = self.call(req, stage + "." + status, expected, True)
        require(status == "ok", "unresolved " + status)
        return rows, h


def capture_time(row, image, db=None):
    k, sha, url = version(row["source"])
    with m.bridge.media_db(indexed=True) if db is None else nullcontext(db) as db:
        for (original,) in db.execute(
            """
                SELECT original FROM media_references WHERE listing=? AND parent_sha256=?
                AND media_sha256=? AND json_extract(candidates,'$[0].url')=? ORDER BY id""",
            (k, sha, image, url),
        ):
            raw = json.loads(original)["raw"]
            if raw["SHA256"] == image and raw["관측 시각"]:
                return raw["관측 시각"]


def frame_images(group, mode="continuous"):
    from scripts.recover_residual_v7 import SIGNAL, words

    expanded = mode == "continuous"
    seen = set()
    private_files = set()
    eligible = []
    for o in group["observations"]:
        obs = o["observation"]
        pdf = o["kind"] == "PDF"
        if o["flags"].get("confidential"):
            private_files.add(o["sha256"])
            continue
        if o["flags"]["drawing"]:
            continue
        if pdf:
            if not expanded or not o.get("page"):
                continue
        elif o["kind"] != "IMG" or obs.get("frame_count") != 1:
            continue
        for f in [obs] if pdf else obs.get("frames", []):
            number = o["page"] if pdf else f.get("frame")
            if (not pdf and number != 1) or (o["sha256"], number) in seen:
                continue
            text = " ".join(
                filter(
                    None,
                    [
                        words(f),
                        f.get("text"),
                        f.get("ocr_text"),
                        f.get("native_text"),
                        o.get("native_text"),
                        o.get("ocr_text"),
                        obs.get("text"),
                        *(x["text"] for x in o.get("frame_text", [])),
                        *(str(c[2]) for t in f.get("tables", []) for c in t["cells"] if c[2]),
                    ],
                )
            )
            # The frozen census includes two marked images. Only metadata comparisons use it.
            if mode != "history" and unified.private(text):
                private_files.add(o["sha256"])
                continue
            if m.bridge.DRAWING.search(text):
                continue
            table = f.get("table_candidate") is True or pdf and f.get("tables")
            if not table and (
                not expanded
                or o.get("state") in ("filtered", "image_hold")
                or not SIGNAL.search(text)
                or batch.CONTACT.search(text)
            ):
                continue
            seen.add((o["sha256"], number))
            image = dict(
                frame=number,
                size=f.get("size"),
                **{x: o[x] for x in ("id", "uid", "path", "sha256", "flags")},
            )
            if expanded:
                if pdf or o["flags"].get("shared"):
                    image["model_text"] = text
                if pdf:
                    image["page"] = number
                if not table:
                    image["technical"] = True
            eligible.append(image)
    yield from (img for img in eligible if img["sha256"] not in private_files)


def media_index(mode="history"):
    index = defaultdict(list)
    for group in m.bridge.load_media():
        ver = group["version"]
        # Empty groups still count when checking for ambiguous snapshots.
        index[ver["listing"], ver["sha256"]].append((ver, list(frame_images(group, mode))))
    return index


def frames(row, index=None, db=None, *, mode="history"):
    k, sha, url = version(row["source"])
    if index is None:
        groups = (
            (g["version"], list(frame_images(g, mode)))
            for g in m.bridge.load_media(listing=k, sha256=sha, url=url, db=db)
        )
    else:
        groups = ((ver, images) for ver, images in index.get((k, sha), ()) if ver["url"] == url)
    matches = [
        images for ver, images in groups if ver["document_revision"] == row["source"]["revision"]
    ]
    if len(matches) == 1:
        anchors = [
            [str(j), i["raw_model_name"], i["raw_item_name"], i["raw_configuration"]]
            for j, i in enumerate(row["items"])
        ]
        for image in matches[0]:
            if "model_text" in image:
                from scripts.recover_residual_v7 import model_hit

                image = image.copy()
                text = image.pop("model_text")
                if not any(model_hit(text, a[1]) for a in anchors):
                    continue
                if image.get("page"):
                    image["flags"] = dict(image["flags"], shared=True)
            yield dict(image, listing=k, anchors=anchors)


def pilot_cases():
    require(v.filehash(vision.OUT) == VISION_HISTORY, "pilot history")
    data = v.read(vision.OUT)
    require(
        v.filehash(m.PACKETS) == data["hashes"][m.PACKETS.name]
        and v.filehash(m.OUT) == data["hashes"][m.OUT.name],
        "prior packets",
    )
    old = defaultdict(list)
    for k, d in m.accepted(v.read(m.OUT)["results"]):
        old[k].append((d["candidate"]["parent"], d["normalization"]["product_spec"]))
    targets = {
        (data["frames"][d["frame"]]["id"], d["index"]): d
        for result in data["results"].values()
        for d in result["decisions"]
    }
    refs = references()
    keys = {data["frames"][targets[p]["frame"]]["listing"] for p in SAMPLE}
    with m.PACKETS.open(encoding="utf8") as stream:
        pool = {m.listing(r): r for r in map(json.loads, stream) if m.listing(r) in keys}
    captures = {}
    for k, row in pool.items():
        s = batch.fetch(batch.INPUT, refs[k])
        captures[k] = s["capture"]
        require(
            version(s["source"]) == version(row["source"]) and not s["block"] and s["restored"],
            "source_blocked",
        )
    with m.bridge.media_db(indexed=True) as db:
        images = {f["id"]: f for row in pool.values() for f in frames(row, db=db, mode="pilot")}
    hashes = {x["listing"]: x["hash"] for x in data["calls"] if x["stage"] == 1}
    require(len({images[i]["sha256"] for i, _ in SAMPLE}) == 20, "duplicate image")
    for n, pair in enumerate(SAMPLE):
        d = targets[pair]
        f = images[pair[0]]
        require(f == data["frames"][d["frame"]], "frame changed")
        k = f["listing"]
        reason = d["reason"] if n < 10 else "confirmed"
        if n < 10:
            require(reason in ("reread_mismatch", "review_hold"), "failure cohort")
        else:
            vision.assess(f, d["candidate"], d["review"])
        yield (
            pool[k],
            f,
            old[k],
            captures[k],
            dict(
                candidate=d["candidate"],
                index=d["index"],
                baseline=reason,
                previous=d["reason"],
                first=hashes[d["frame"]],
                prior_review=d["review"],
            ),
        )


def existing(row):
    return [(str(j), x["product_spec"]) for j, i in enumerate(row["items"]) for x in i["specs"]]


def assess_cell(f, c, r):
    # Blind vision reviews verify the quoted unit but have no verified_quantity field.
    if f.get("unified") and te.needs_quantity(c["raw_unit"] or te.inline_unit(c["raw_value"])):
        vision.assess(f, dict(c, quantity="grade"), r)
        return dict(route="verbatim", product_spec=te.verbatim(c["spec_name"], c["raw_value"]))
    return vision.assess(f, c, r)


def exclude(f, c, prior, r=None):
    if f["flags"]["drawing"] or (r and r.get("scope") == "drawing"):
        return "drawing"
    if f.get("unified") and te.commercial(c["spec_name"]):
        return "non_spec"
    if r and r.get("verdict") == "reject":
        return "review_reject"
    if c["component"] or (r and (r.get("component") or r.get("scope") == "component")):
        return "component"
    if any(
        parent == c["parent"] and vision.same_label(spec["spec_name"], c["spec_name"])
        for parent, spec in prior
    ):
        return "existing_duplicate"
    # Evaluate intrinsic exclusions even when a reviewer held or disagreed first.
    try:
        assess_cell(f, c, dict(c, verdict="confirm", scope="product", reason="preflight"))
    except ValueError as e:
        if str(e) != "model_scope":
            return str(e)


def vision_request(f, candidates=None):
    if f.get("page") or f.get("technical"):
        from scripts.run_spec_boost_pdf_nontable import request

        return request(dict(f, track="A" if f.get("page") else "B"), candidates)
    return vision.request(f, candidates)


def reread(ledger, f, candidates, stage, escalate):
    req = vision_request(f, candidates)
    req["instructions"] += """
위치 힌트의 철자·단위·값을 신뢰하지 말고 원본 글자를 확대해 인쇄 오류까지 보존한다. 약자와 오타를 교정하지 않는다.
인접 LIMIT, tolerance, 공차 열의 수치와 ± 기호, 상위 계통명과 행 구분 조건도 반드시 condition에 넣는다.
여러 사이즈나 모델의 공통 열은 해당 판매품의 단일 행이 확실할 때만 confirm. 숫자가 잘 안 보이면 hold.
값에 붙은 단위는 raw_value에 유지한다. 헤더 단위의 괄호는 raw_unit에서 제외한다. 라벨을 번역하지 않는다."""
    req["max_output_tokens"] = min(16000, 1500 + 300 * len(candidates))
    rows, h = ledger.request(req, stage, [c["id"] for c in candidates], escalate)
    return {r["id"]: r for r in rows}, h


def gate(f, c, r):
    try:
        return "confirmed", assess_cell(f, c, r)
    except ValueError as e:
        return str(e), None


def review_rows(ledger, f, candidates, stage, escalate):
    if not candidates:
        return {}, None
    rows, h = reread(ledger, f, candidates, stage, escalate)
    reviews = {}
    for c in candidates:
        if c["id"] in rows:
            reviews[c["id"]] = rows[c["id"]], h
        else:
            retry, retry_hash = reread(ledger, f, [c], stage + ".retry", escalate)
            require(c["id"] in retry, "review_id")
            reviews[c["id"]] = retry[c["id"]], retry_hash
    return reviews, h


def review_chunks(ledger, f, pending, escalate):
    size = ledger.chunk_size
    for start in range(0, len(pending), size):
        chunk = pending[start : start + size]
        stage = "vision.recovery_check"
        if escalate:
            stage = "vision." + chunk[0]["reason"] if len(chunk) == 1 else "vision.cross_check"
        reviews, _ = review_rows(ledger, f, [d["candidate"] for d in chunk], stage, escalate)
        for d in chunk:
            r, h = reviews[d["candidate"]["id"]]
            yield d, r, h


def check_cells(ledger, f, prior, cells):
    decisions, pending, recovery = [], [], []
    for cell in cells:
        c, r = cell["candidate"], cell["prior_review"]
        reason = exclude(f, c, prior, r) or cell["baseline"]
        d = dict(
            cell,
            frame=f"{f['listing']}/{f['id']}/{f.get('frame', 1)}",
            status="held",
            reason=reason,
            review=r,
        )
        decisions.append(d)
        if route(reason, ledger.config["cross"]):
            pending.append(d)
        elif reason == "confirmed":
            reason, norm = gate(f, c, r)
            d["reason"] = reason
            if reason == "confirmed":
                d.update(status="confirmed", normalization=norm)
    for d, r, h in review_chunks(ledger, f, pending, True):
        d.update(review=r, escalation=h)
        reason, norm = gate(f, d["candidate"], r)
        d.update(reason=reason, cross_result=reason)
        if reason == "confirmed":
            if d["baseline"] == "confirmed":
                d.update(status="confirmed", normalization=norm)
            else:
                recovery.append(d)
    # A held cell needs a fresh blind Luna confirmation as well.
    for d, r, h in review_chunks(ledger, f, recovery, False):
        reason, norm = gate(f, d["candidate"], r)
        d.update(recovery_check=r, recovery_hash=h, reason=reason)
        if reason == "confirmed":
            d.update(status="confirmed", normalization=norm)
    return decisions


def check_cell(ledger, f, prior, cell):
    return check_cells(ledger, f, prior, [cell])[0]


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pilot20", action="store_true")
    source.add_argument("--input", type=Path, help="restored L4 v2.1 inputs.jsonl")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--offline-verify", action="store_true")
    parser.add_argument(
        "--release-dump", action="store_true", help="export the entire persistent Phase 6 DB"
    )
    parser.add_argument(
        "--verify", action="store_true", help="also reverse replay and restore the release"
    )
    parser.add_argument("--pg-url", help="existing PostgreSQL v5.6 database (requires node pg)")
    parser.add_argument(
        "--resolve-entities",
        action="store_true",
        help="maintain ER links and build a separate ER seed on release",
    )
    parser.add_argument(
        "--vendor-alias-file",
        type=Path,
        help="reviewed JSON object mapping vendor aliases to names",
    )
    parser.add_argument("--cross-check", action="store_true")
    parser.add_argument(
        "--vision-chunk-size", type=int, help="cells per cross/recovery request (default 25)"
    )
    parser.add_argument("--escalation-model")
    parser.add_argument(
        "--rates",
        type=int,
        nargs=3,
        default=[1000, 5000, 50],
        help="6.1 nanodollars/token for input, output, cached input",
    )
    parser.add_argument("--max-calls", type=int, default=100)
    parser.add_argument("--max-usd", type=Decimal, default=Decimal("2"))
    args = parser.parse_args()
    if args.pg_url and (args.pilot20 or args.offline_verify):
        parser.error("--pg-url cannot be used in pilot or offline mode")
    if args.vision_chunk_size is not None and args.vision_chunk_size < 1:
        parser.error("--vision-chunk-size must be positive")
    if args.vendor_alias_file and not args.resolve_entities:
        parser.error("--vendor-alias-file requires --resolve-entities")
    args.aliases = er.load_aliases(args.vendor_alias_file) if args.vendor_alias_file else None
    if args.pilot20:
        if args.resolve_entities and not args.dry_run:
            args.offline_verify = True
        args.cross_check = True
        require(args.max_calls <= 100 and args.max_usd <= 2, "pilot budget")
        args.max_calls = min(99, args.max_calls)  # Include the one model-discovery GET.
    require(min(args.rates) > 0 and args.max_calls >= 0 and args.max_usd >= 0, "invalid budget")
    return args


def pilot(ledger):
    samples = list(pilot_cases())
    require(len(samples) == 20, "sample count")
    out = {}
    for row, f, old, cell_capture, cell in samples:
        prior = existing(row) + old
        block = exclude(f, cell["candidate"], prior, cell["prior_review"])
        if ledger is None:
            print(f["id"], cell["baseline"], block or "eligible")
            continue
        require(not block, "ineligible pilot cell")
        d = ledger.checkpoint(
            version(row["source"]),
            f["sha256"],
            lambda cell=cell, f=f, prior=prior: check_cell(ledger, f, prior, cell),
        )
        item = out.setdefault(
            f["listing"], dict(row=row, prior=prior, decisions=[], images={}, capture=cell_capture)
        )
        item["decisions"].append(d)
        item["images"][d["frame"]] = f
    return out


def complete_structured(row, sample, blocked=(), decisions=()):
    """Use the same evidence rules for new input and recovered historical packets."""
    excluded = [
        v.fields(d["candidate"]).get("model")
        for d in decisions
        if d["candidate"]["kind"] == "sale"
        and d["status"] != "confirmed"
        and d["reason"] != "duplicate"
    ]
    counts = complete_models(row, sample, blocked, excluded_models=excluded)
    counts.update(complete_company(row, sample, unified.recall.RAW))
    return counts


def body(ledger, s):
    require(not s["block"] and s["restored"], "source_blocked")
    src = s["source"]
    key = version(src)
    require(key[0] == m.listing(s), "source_blocked")
    # Media must pass the Phase 3-B gates before it can enter any request.
    s = dict(
        s,
        sources={
            i: x
            for i, x in s["sources"].items()
            if x["kind"] != "media" and not unified.private(x["text"])
        },
    )
    batch.plan(s)
    require(not s["block"], "source_blocked")
    parts = []
    for n, ids in enumerate(s["groups"]):
        if not ids:
            continue
        require(
            all(not batch.CONTACT.search(s["sources"][i]["text"]) for i in ids), "source_blocked"
        )
        request = json.loads(batch.request(s, ids))
        if ledger.config.get("structured_completion"):
            request["instructions"] = request["instructions"].replace(
                v.LEGACY_LIMIT,
                "등록 모델 목록과 표의 마지막 행까지 대조하고 판매 모델을 빠짐없이 먼저 제시한다. 업체명만으로 역할을 추정하지 않는다.",
            )
        rows, _ = ledger.request(request, "body.extract")

        def review(claims, *, ids=ids):
            def read(group, escalate=False):
                return ledger.request(
                    json.loads(batch.request(s, ids, group)),
                    "body.review",
                    [c["id"] for c in group],
                    escalate,
                )[0]

            reviews = {r["id"]: r for r in read(claims)}
            held = [
                c
                for c in claims
                if reviews[c["id"]]["verdict"] == "hold"
                and not set(reviews[c["id"]]["issues"])
                & {"non_spec", "source_blocked", "drawing", "existing_duplicate", "component"}
            ]
            if held:
                reviews.update((r["id"], r) for r in read(held, True))
            return list(reviews.values())

        ds = batch.assess(s, ids, rows, review)
        for d in ds:
            d["part"] = n
            if ledger.config.get("structured_completion") and len(s["groups"]) > 1:
                # IDs are local to each extraction request, including repeated s1, s2, ...
                c = d["candidate"]
                c["id"] = f"{n}_{c['id']}"
                if c["parent"]:
                    c["parent"] = f"{n}_{c['parent']}"
            unified.fallback(d, s["sources"])
            if d["status"] != "confirmed":
                continue
            c = d["candidate"]
            if len(s["groups"]) > 1 and c["kind"] != "sale":
                d.update(status="held", reason="split_context")
            elif c["kind"] == "spec":
                f = v.fields(c)
                stored = vision.compact(pack(d["normalization"]["product_spec"]))
                value = next(q for q in d["grounding"] if q.get("field") == "raw_value")
                tail = s["sources"][value["loc"]]["text"][value["end"] :]
                if vision.compact(f.get("condition", "")) not in stored or re.match(
                    r"^\s*(?:[a-zA-Zµμ°%]+\s*)?(?:±|\+/-|공차)", tail
                ):
                    d.update(status="held", reason="missing_condition")
        parts.extend(ds)
    ds = v.resolve(parts)
    specs = defaultdict(list)
    for d in ds:
        c = d["candidate"]
        if d["status"] == "confirmed" and c["kind"] == "spec":
            spec = d["normalization"]["product_spec"]
            peers = specs[c["parent"]]
            if any(
                vision.same_label(spec["spec_name"], other["spec_name"])
                and spec["spec_data"] == other["spec_data"]
                for other in peers
            ):
                d.update(status="held", reason="bilingual_duplicate")
            else:
                peers.append(spec)
    rows = v.packets(
        dict(
            samples={key[0]: s},
            decisions={key[0]: ds},
            selection=key,
            started_at=ledger.config["started"],
            finished_at=ledger.config["started"],
        )
    )
    sales = {
        (d["part"], d["candidate"]["id"]): i
        for i, d in enumerate(
            d for d in ds if d["status"] == "confirmed" and d["candidate"]["kind"] == "sale"
        )
    }
    blocked = []
    for d in ds:
        c = d["candidate"]
        parent = d["part"], c["parent"]
        if (
            c["kind"] == "spec"
            and d["status"] != "confirmed"
            and parent in sales
            and d.get("review")
        ):
            blocked.append([sales[parent], v.fields(c)["spec_name"]])
    row = rows[0] if rows else None
    holds = {
        f"{d['part']}.{d['candidate']['id']}": d["reason"] for d in ds if d["status"] == "held"
    }
    if ledger.config.get("structured_completion"):
        summary = complete_structured(row, s, blocked, ds)
        for reason in (
            "missing_models",
            "manufacturer_conflict",
            "company_source_unavailable",
            "company_review_mismatch",
        ):
            if summary[reason]:
                holds[reason] = summary[reason]
    return dict(row=row, decisions=ds, blocked=blocked, holds=holds)


def read_frame(ledger, f, prior):
    rows, first = ledger.request(vision_request(f), "vision.extract")
    f = dict(f, multi_model=len({vision.compact(c["model"]) for c in rows if c["model"]}) > 1)
    candidates = [c for c in rows if not exclude(f, c, prior)]
    reviews, second = review_rows(ledger, f, candidates, "vision.reread", False)
    cells = []
    for j, c in enumerate(rows):
        r, review_hash = reviews.get(c["id"], (None, second))
        reason = exclude(f, c, prior, r) or gate(f, c, r)[0]
        cell = dict(
            candidate=c, index=j, baseline=reason, first=first, second=review_hash, prior_review=r
        )
        cells.append(cell)
    return check_cells(ledger, f, prior, cells)


def references():
    refs = {}
    for folder in (m.BASE, batch.DIR):
        manifest = v.read(folder / "manifest.json")
        refs.update({k: manifest["refs"][k] for k in manifest["main"]})
    return refs


def archive():
    with m.PACKETS.open(encoding="utf8") as stream:
        pool = {version(row["source"]): row for row in map(json.loads, stream)}
    history = v.read(vision.OUT)
    versions = {key[0]: key for key in pool}
    seen, prior = defaultdict(set), defaultdict(list)
    for f in history["frames"].values():
        seen[versions[f["listing"]]].add(f["sha256"])
    for result in (v.read(m.OUT), history):
        for k, d in m.accepted(result["results"]):
            prior[k].append((d["candidate"]["parent"], d["normalization"]["product_spec"]))
    frozen = v.filehash(vision.OUT) == VISION_HISTORY and all(
        v.filehash(file) == history["hashes"][file.name] for file in (m.PACKETS, m.bridge.DB)
    )
    return pool, seen, prior, frozen


def archived_decisions():
    """Keep review vetoes when supplementing records whose original LLM input is frozen."""
    by_listing = {}
    for directory in (batch.DIR, m.BASE):
        manifest = v.read(directory / "manifest.json")
        holds = directory / "audit_holds.json"
        audit = v.read(holds) if holds.exists() else {}
        with (directory / manifest.get("decisions", "decisions.jsonl")).open(
            encoding="utf8"
        ) as stream:
            for record in map(json.loads, stream):
                if record["listing"].startswith("komachine:"):
                    batch.apply_holds(record, audit)
                    by_listing[record["listing"]] = record["decisions"]
    return by_listing


def complete_archive(row, sample, decisions):
    parents = {x["evidence_ref"]: i for i, x in enumerate(row["items"])} if row else {}
    blocked = []
    for d in decisions:
        c = d["candidate"]
        ref = f"{d['part']}.{c['parent']}"
        if c["kind"] == "spec" and ref in parents and d["status"] != "confirmed":
            name = v.fields(c).get("spec_name")
            if name:
                blocked.append([parents[ref], name])
    return complete_structured(row, sample, blocked, decisions)


def continuous(ledger, path):
    counts, out, seen_keys = Counter(), {}, {}
    refs = history = db = decisions = None
    indexes = {}

    def process(s, key, job):
        nonlocal refs, history, db, decisions
        k, sha, url = key
        if refs is None:
            refs = references()
        sample = batch.fetch(batch.INPUT, refs[k]) if k in refs else None
        old = sample and sample["source"]
        archived = old and version(old) == key and old["revision"] == s["source"]["revision"]
        prior, seen = [], set()
        recovered = False
        if archived:
            summary = {}
            if history is None:
                history = archive()
            pool, images, previous, frozen = history
            counts["body_reused"] += 1
            row, prior, seen = pool.get(key), previous[k], images[key]
            if ledger and ledger.config.get("structured_completion") and k.startswith("komachine:"):
                # Never combine an archived decision with caller-supplied replacement cells.
                if decisions is None:
                    decisions = archived_decisions()
                summary = complete_archive(row, sample, decisions[k])
                counts.update(summary)
                recovered = bool(
                    summary["added_items"] or summary["added_specs"] or summary["added_suppliers"]
                )
            if ledger:
                for stage in ("body", "tables", "residual"):
                    ledger.progress(job, stage, "archived", summary if stage == "body" else None)
            if not row or frozen and seen:
                counts["image_reused"] += len(seen)
                if ledger:
                    ledger.progress(job, "media", "archived")
                if recovered:
                    return dict(
                        row=row,
                        prior=prior,
                        images={},
                        decisions=[],
                        capture=dict(sample["capture"]),
                    )
                return None
        elif ledger is None:
            counts["body_candidate"] += 1
            return None
        else:
            result = ledger.stage(job, "body", lambda: body(ledger, s))
            row = result["row"]
            if not row:
                for stage in ("tables", "residual", "media"):
                    ledger.progress(job, stage, "skipped")
                return None
            blocked = result["blocked"]

            def review_tables():
                plan = ledger.checkpoint(
                    job, "table_pairs", lambda: unified.tables(s, row, blocked)
                )
                return unified.review_tables(ledger, s, row, plan)

            tables = ledger.stage(job, "tables", review_tables)
            unified.attach(row, s["capture"], "tables", tables)
            blocked = blocked + tables["conflicts"]

            def residual():
                if "source_hash" in tables["holds"]:
                    return dict(accepted=[], skipped="source_hash", holds={"source_hash": 1})
                return unified.residual(ledger, s, row, blocked)

            extra = ledger.stage(job, "residual", residual)
            unified.attach(row, s["capture"], "residual", extra)
            prior = [
                (str(i), dict(spec_name=name, spec_data={}))
                for i, name in blocked + extra.get("conflicts", [])
            ]
        prior_specs = existing(row) + prior
        item = dict(row=row, prior=prior_specs, images={}, decisions=[], capture=dict(s["capture"]))

        def plan():
            nonlocal db
            mode = "pilot" if archived else "continuous"
            if bulk and mode not in indexes:
                indexes[mode] = media_index(mode)
            if not bulk and db is None:
                db = stack.enter_context(m.bridge.media_db(indexed=True))
            return list(frames(row, indexes.get(mode), db, mode=mode))

        candidates = ledger.checkpoint(job, "frames", plan) if ledger else plan()
        pending = [f"{f['sha256']}/{f['frame']}" for f in candidates if f["sha256"] not in seen]
        held = {}
        for f in candidates:
            image = f["sha256"]
            if image in seen:
                counts["image_reused"] += 1
                continue
            token = pending.pop(0)
            if image not in item["capture"]:
                if db is None:
                    db = stack.enter_context(m.bridge.media_db(indexed=True))
                captured = capture_time(row, image, db)
                if not captured:
                    counts["missing_capture"] += 1
                    held[token] = "missing_capture"
                    continue
                item["capture"][image] = captured
            counts["image_candidate"] += 1
            if ledger:
                ledger.progress(job, "media", "pending", held, [token, *pending])
                ds = ledger.checkpoint(
                    job, token, lambda f=f: read_frame(ledger, dict(f, unified=True), prior_specs)
                )
                item["decisions"].extend(ds)
                item["images"][f"{k}/{f['id']}/{f['frame']}"] = f
        if ledger:
            vision.resolve(prior_specs, item["decisions"])
            vision.refine(item["decisions"])
            held.update(
                {
                    f"{d['frame']}/{d['index']}": d["reason"]
                    for d in item["decisions"]
                    if d["status"] == "held"
                }
            )
            ledger.progress(job, "media", "done", held)
        if not archived or recovered or item["images"]:
            return item

    with path.open(encoding="utf8") as stream, ExitStack() as stack:
        # Register the entire queue before the first budget reservation. Keep offsets, not source bodies.
        offsets, cached = {}, {}
        if ledger and not ledger.args.offline_verify:
            for (version_json,) in ledger.db.execute(
                "SELECT version FROM completed WHERE image='listing'"
            ):
                saved = tuple(json.loads(version_json))
                cached[saved[-1]] = saved
        pending = []
        while True:
            offset = stream.tell()
            line = stream.readline()
            if not line:
                break
            digest = sha256(line.rstrip("\r\n").encode()).hexdigest()
            job = cached.get(digest)
            if job is None:
                s = json.loads(line)
                k, sha, url = version(s["source"])
                if (
                    s["block"]
                    or not s["restored"]
                    or not url
                    or not re.fullmatch("[a-f0-9]{64}", sha)
                ):
                    counts["source_blocked"] += 1
                    continue
                require(k == m.listing(s), "source_blocked")
                job = (k, sha, url, s["source"]["revision"], digest)
                pending.append(job)
            else:
                counts["listing_reused"] += 1
            require(seen_keys.setdefault(job[0], job) == job, "multiple versions in one load")
            offsets[job] = offset
        bulk = len(pending) >= 32
        if ledger:
            ledger.enqueue(pending)
        for job, offset in offsets.items():

            def prepare(*, job=job, offset=offset):
                stream.seek(offset)
                line = stream.readline().rstrip("\r\n")
                require(sha256(line.encode()).hexdigest() == job[-1], "input changed")
                return process(json.loads(line), job[:3], job)

            item = ledger.checkpoint(job, "listing", prepare) if ledger else prepare()
            if item:
                out[job[0]] = item
    print(dict(counts))
    return out


def packets(out, ledger, name):
    rows = []
    for _k, item in out.items():
        row, ds = item["row"], item["decisions"]
        if ledger.args.pilot20:
            vision.resolve(item["prior"], ds)
            vision.refine(ds)
        for d in ds:
            if d["status"] != "confirmed":
                continue
            f, c = item["images"][d["frame"]], d["candidate"]
            parent = row["items"][int(c["parent"])]
            ref = f"img.{f['id']}.{d['index']}"
            locator = dict(
                revision=row["source"]["revision"],
                sha256=row["source"]["sha256"],
                uid=f["uid"],
                image_sha256=f["sha256"],
                frame=f["frame"],
                cell=d,
            )
            parent["evidence"].append(
                dict(
                    ref=ref,
                    observation_id=ref,
                    locator=pack(locator),
                    excerpt=c["raw_value"],
                    captured_at=item["capture"].get(f["sha256"]) or capture_time(row, f["sha256"]),
                    s3_uri=v.DEV + row["source"]["revision"] + "/" + f["sha256"],
                )
            )
            parent["specs"].append(
                dict(
                    decision="confirmed",
                    evidence_ref=ref,
                    observation_id=ref,
                    product_spec=d["normalization"]["product_spec"],
                )
            )
        rows.append(row)
    digest = sha256(b"[")
    for index, row in enumerate(rows):
        if index:
            digest.update(b",")
        digest.update(encode(row))
    digest.update(b"]")
    run = dict(
        stage="L4",
        started_at=ledger.config["started"],
        finished_at=ledger.finished,
        manifest_uri=v.DEV + name + "/" + digest.hexdigest() + "/manifest.json",
        result_uri=v.DEV
        + "validation/"
        + name
        + "/"
        + ("pilot20_results.json" if ledger.args.pilot20 else "results.json"),
    )
    for row in rows:
        row["run"] = run
    return rows


def node_env():
    modules = v.prior.b.MODULES
    if not modules.exists():
        modules = Path.home() / "AppData/Local/Temp" / modules.parent.name / "node_modules"
    return dict(os.environ, NODE_PATH=str(modules))


def database(rows, path, ledger):
    args = ledger.args
    if not args.pilot20:
        verify = args.verify or args.offline_verify
        target = path.with_suffix(".tmp")
        opts = dict(
            dir=str(path.parent / "pglite"),
            pg=args.pg_url,
            python=sys.executable,
            ddl=v.prior.DDL.read_text("utf8"),
            graph=v.GRAPH,
            offline=args.offline_verify,
            release=args.release_dump or verify,
            verify=verify,
            file=str(target),
            resolve=args.resolve_entities,
            aliases=args.aliases,
            usage=dict(calls=ledger.total, cost=ledger.nano / BILLION),
        )
        node = """import {continuous} from './db_loader/load.mjs'
          continuous().catch(e=>{console.error(e.message.slice(0,300));process.exitCode=1})"""
        with TemporaryFile() as stream:
            stream.write(encode(opts) + b"\n")
            for row in rows:
                stream.write(encode(row) + b"\n")
            stream.seek(0)
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node],
                env=node_env(),
                cwd=ROOT,
                stdin=stream,
                stdout=subprocess.PIPE,
            )
        require(proc.returncode == 0, "incremental load failed")
        result = json.loads(proc.stdout)
        if opts["release"]:
            require(result["dump_sha256"] == v.filehash(target), "SQL mismatch")
            target.replace(path)
        return dict(result, ddl_sha256=v.filehash(v.prior.DDL))

    manifest = dict(
        manifest_uri=rows[0]["run"]["manifest_uri"],
        input_sha256=v.prior.old.preflight(rows)["input_sha256"],
    )
    verify = ledger.args.offline_verify
    target = path if verify else path.with_suffix(".tmp")
    payload = dict(
        jsonl="".join(pack(r) + "\n" for r in rows),
        graph=v.GRAPH,
        manifest=manifest,
        ddl56=v.prior.DDL.read_text("utf8"),
        file=str(target),
        usage=dict(calls=ledger.total, cost=ledger.nano / BILLION),
    )
    # A real incremental load need not contain a supplier or a spec.
    node = v.NODE.replace(
        "for(const t of ['listing_item','product_spec','supply_relation'])",
        "for(const t of ['listing_item'])",
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node, pack(dict(verifyOnly=verify))],
        env=node_env(),
        cwd=ROOT,
        input=encode(payload),
        stdout=subprocess.PIPE,
    )
    require(proc.returncode == 0, "PGlite")
    result = json.loads(proc.stdout)
    require(result["dump_sha256"] == v.filehash(target), "SQL mismatch")
    if not verify:
        target.replace(path)
    return dict(result, ddl_sha256=v.filehash(v.prior.DDL))


def write_result(dest, result):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(dest)


def report(ledger, out, folder, before=None):
    db = ledger.db
    verify = ledger.args.offline_verify
    end = db.execute("SELECT data FROM config WHERE id=2").fetchone()
    if ledger.new or not end:
        require(not verify, "unfinished run")
        with db:
            db.execute("INSERT OR REPLACE INTO config VALUES(2,?)", (v.now(),))
    ledger.finished = db.execute("SELECT data FROM config WHERE id=2").fetchone()[0]
    rows = packets(out, ledger, folder.name)
    seed = folder / "venfit_dev_seed_v5.6.sql"
    database_result = (
        database(rows, seed, ledger)
        if rows or (not ledger.args.pilot20 and (ledger.args.release_dump or ledger.args.verify))
        else None
    )
    calls = [
        dict(
            n=n,
            model=model,
            stage=stage,
            status=status,
            nano=nano,
            hash=h,
            usage=json.loads(usage) if usage else None,
        )
        for n, model, stage, status, nano, h, usage in db.execute(
            "SELECT n,model,stage,status,nano,hash,usage FROM calls ORDER BY n"
        )
    ]
    cases = [
        dict(d, image=item["images"][d["frame"]], source=item["row"]["source"])
        for item in out.values()
        for d in item["decisions"]
    ]
    after = protected()
    historical = ledger.config["protected"]
    if before is not None:
        # Documentation can advance between the original run and an offline ER replay.
        require(before == after, "protected files changed during replay")
        changed = {k for k in historical.keys() | after.keys() if historical.get(k) != after.get(k)}
        require(
            changed <= {"docs/l0_l2_completion_plan.md", "검수/작업점검.md"},
            "protected files changed",
        )
    else:
        require(historical == after, "protected files changed")
    result = dict(
        config=ledger.config,
        protected_after=historical,
        calls=calls,
        estimated_usd=ledger.nano / BILLION,
        cases=cases,
        database=database_result,
    )
    if ledger.config.get("table_reasons") and not ledger.args.pilot20:
        result["table_reviews"] = [
            dict(listing=json.loads(key)[0], request=stage["request"], reviews=stage["reviews"])
            for key, raw in db.execute(
                "SELECT version,result FROM completed WHERE image='tables' ORDER BY version"
            )
            if (stage := json.loads(raw)).get("reviews")
        ]
    dest = ROOT / "validation" / folder.name / "results.json"
    if ledger.args.pilot20:
        dest = dest.with_name("pilot20_results.json")
        cost = {r["hash"]: r["nano"] for r in calls}
        for d in cases:
            d["usd"] = (cost[d["escalation"]] + cost.get(d.get("recovery_hash"), 0)) / BILLION
        passed = [d for d in cases if d["baseline"] == "confirmed"]
        recovered = [
            d for d in cases if d["baseline"] != "confirmed" and d["status"] == "confirmed"
        ]
        blocked = [d for d in passed if d["cross_result"] != "confirmed"]
        result["metrics"] = dict(
            cells=len(cases),
            listings=len(rows),
            recovered=len(recovered),
            held_after_cross=len(blocked),
            mean_usd=ledger.nano / (20 * BILLION),
            blocked_known_errors=sum(d["previous"] != "confirmed" for d in blocked),
            false_holds=sum(d["previous"] == "confirmed" for d in blocked),
            accepted=sum(d["status"] == "confirmed" for d in cases),
            discovery_get=1,
            responses=len(calls),
        )
    if verify:
        saved = v.read(dest)
        audit = saved.pop("audit", None)
        if audit:
            require(audit["cases_sha256"] == v.digest(cases), "audit is stale")
        if not ledger.args.pilot20 and database_result:
            require(
                database_result["verified"]
                and database_result["primary"]["counts"] == saved["database"]["primary"]["counts"],
                "persistent database differs",
            )
            if "snapshot_sha256" in saved["database"]:
                require(
                    database_result["snapshot_sha256"] == saved["database"]["snapshot_sha256"],
                    "snapshot differs",
                )
            saved.pop("database")
            result.pop("database")
        require(pack(result) == pack(saved), "verification differs")
    else:
        if dest.exists() and ledger.args.pilot20:
            previous = v.read(dest)
            if "audit" in previous and previous["cases"] == cases:
                result["audit"] = previous["audit"]
        write_result(dest, result)
    if ledger.args.resolve_entities and database_result and "dump_sha256" in database_result:
        name = folder.name + "_er"
        sql = folder.with_name(name) / er.SQL.name
        resolved = er.build(
            seed,
            sql,
            aliases=ledger.args.aliases,
            env=node_env(),
            expected_sha256=database_result["dump_sha256"],
        )
        require(protected() == after, "protected files changed during ER")
        resolved.update(
            protected_before=before or after,
            protected_after=after,
            new_calls=ledger.new,
            aliases=ledger.args.aliases,
        )
        if verify:
            resolved["new_usd"] = 0
            resolved["sha256"]["checkpoint.sqlite"] = v.filehash(folder / "checkpoint.sqlite")
            resolved["sha256"][dest.name] = v.filehash(dest)
        filename = "pilot20_er_results.json" if ledger.args.pilot20 else "results.json"
        write_result(ROOT / "validation" / name / filename, resolved)
        print(
            "ER",
            sql,
            "vendor",
            resolved["vendor"]["after"],
            "product",
            resolved["product"]["after"],
        )
    print(
        "new calls",
        ledger.new,
        "total",
        ledger.total,
        "USD",
        ledger.nano / BILLION,
        result.get("metrics"),
    )


def main():
    args = options()
    folder = ROOT / "outputs" / (PILOT if args.pilot20 else "continuous")
    if args.dry_run:
        return pilot(None) if args.pilot20 else continuous(None, args.input)
    path = folder / "checkpoint.sqlite"
    if not args.offline_verify:
        folder.mkdir(parents=True, exist_ok=True)
    uri = path.as_uri() + ("?mode=ro" if args.offline_verify else "?mode=rwc")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if not args.offline_verify:
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
            db.commit()
        before = protected() if args.pilot20 and args.resolve_entities else None
        ledger = Ledger(db, args)
        out = pilot(ledger) if args.pilot20 else continuous(ledger, args.input)
        report(ledger, out, folder, before)


if __name__ == "__main__":
    main()
