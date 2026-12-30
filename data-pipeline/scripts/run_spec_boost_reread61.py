"""Run from the handoff root with python -B -m scripts.run_spec_boost_reread61."""

import argparse
import json
import os
import random
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from threading import Condition

from l2.normalization.normalize import normalize
from l4 import v2_media_vision as vision
from l4.v2_media_vision import ROOT, compact, m, pack, require, v
from pipeline import run_continuous as p

NAME = "spec_boost_reread61"
OUT = ROOT / "outputs" / NAME
LOG = OUT / "checkpoint.jsonl"
PACKETS = OUT / "reread61_packets.jsonl"
RESULT = ROOT / "validation" / NAME / "reread61_results.json"
REPORT = ROOT / "docs" / NAME / "reread61_report.md"
TERRA, LUNA = "gpt-6.1-terra", "gpt-6-luna"
RATES = {TERRA: (1000, 5000, 50), LUNA: (100, 500, 10)}
LIMIT, CAP, WORKERS = 600, 6_000_000_000, 10
HISTORY = "7e39e4ebf03794e52d5b4751fe62238cfebac289b500ebf7d2b1301e6c6f9758"


def sources():
    require(v.filehash(vision.OUT) == HISTORY, "history changed")
    data = v.read(vision.OUT)
    for path in (m.OUT, m.PACKETS):
        require(v.filehash(path) == data["hashes"][path.name], "prior changed")
    with m.PACKETS.open(encoding="utf8") as stream:
        pool = {m.listing(r): r for r in map(json.loads, stream)}
    prior = {k: p.existing(row) for k, row in pool.items()}
    for results in (v.read(m.OUT)["results"], data["results"]):
        for k, d in m.accepted(results):
            prior[k].append((d["candidate"]["parent"], d["normalization"]["product_spec"]))
    require(
        sum(map(len, prior.values())) == 2938 and sum(map(bool, prior.values())) == 1032, "baseline"
    )
    return data, pool, prior


def prepare(data, pool, prior):
    groups = defaultdict(list)
    frames = data["frames"]
    models = defaultdict(set)
    cases = []
    for k, result in data["results"].items():
        for old in result["decisions"]:
            key = old["frame"]
            models[key].update(
                compact(x["model"])
                for x in (old["candidate"], old["review"])
                if x and x["model"].strip()
            )
            if old["reason"] != "reread_mismatch":
                continue
            f, c = frames[key], old["candidate"]
            anchors = [
                [str(i), a["raw_model_name"], a["raw_item_name"], a["raw_configuration"]]
                for i, a in enumerate(pool[k]["items"])
            ]
            require(k == f["listing"] and f["anchors"] == anchors and f["frame"] == 1, "link")
            why = p.exclude(f, c, prior[k], old["review"])
            if f["flags"]["shared"] and not any(a[1] for a in anchors):
                why = why or "model_scope"
            d = dict(old, reason=why or "pending")
            cases.append(d)
            if not why:
                groups[key].append(d)
    for key in groups:
        frames[key]["multi_model"] = len(models[key]) > 1
    require(
        len(cases) == 2763 and len({frames[k]["id"] for k in groups}) == len(groups), "population"
    )
    return cases, groups


@contextmanager
def journal(live):
    if live:
        OUT.mkdir(parents=True, exist_ok=True)
    with LOG.open("a+b" if live else "rb") as stream:
        if live:
            if os.name == "nt":
                import msvcrt

                stream.seek(2**31 - 1)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stream.seek(0)
        yield stream


def cost(model, usage, bounds):
    a, b, cached, writes = usage
    require(
        all(type(x) is int for x in usage)
        and 0 <= cached <= a <= bounds[0]
        and 0 <= writes <= a
        and 0 <= b <= bounds[1],
        "usage",
    )
    return p.price(RATES[model], a, b, cached, writes)


class Ledger:
    def __init__(self, stream, live):
        self.stream, self.live = stream, live
        self.lock = Condition()
        self.calls, self.seen = {}, set()
        self.nano = self.active = self.new = 0
        self.key = None
        while True:
            pos = stream.tell()
            line = stream.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                require(live, "partial journal")
                stream.truncate(pos)
                break
            e = json.loads(line)
            require(e.pop("checksum") == v.digest(e), "journal checksum")
            self.apply(e)

    def apply(self, e):
        key = (e["oid"], e["model"], e.get("retry", False))
        old = self.calls.get(key)
        if old is None:
            bound, out = e["bounds"]
            reserve = cost(key[1], [bound, out, 0, bound], e["bounds"])
            require(
                e["status"] == "started"
                and e["nano"] == reserve
                and len(self.calls) < LIMIT
                and self.nano + reserve <= CAP,
                "reservation",
            )
        else:
            require(
                old["status"] == "started"
                and e["status"] != "started"
                and old["hash"] == e["hash"]
                and old["bounds"] == e["bounds"],
                "request",
            )
            require(
                e["nano"]
                == (cost(key[1], e["usage"], e["bounds"]) if e.get("usage") else old["nano"])
                <= old["nano"],
                "settlement",
            )
            self.nano -= old["nano"]
        self.nano += e["nano"]
        self.calls[key] = e

    def save(self, e):
        self.apply(e)
        self.stream.write(p.encode(dict(e, checksum=v.digest(e))) + b"\n")
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def request(self, req, stage, expected, escalate):
        model = TERRA if escalate else LUNA
        req.update(model=model, store=False)
        if escalate:
            req.update(
                reasoning={"effort": "high"},
                max_output_tokens=max(4096, 2 * req["max_output_tokens"]),
            )
        req["instructions"] += "\n각 id를 빠짐없이 한 번씩만 반환하고 reason은 짧은 구절로 제한."
        retry = isinstance(stage, tuple)
        if retry:
            require(model == LUNA, "no Terra retries")
            (stage,) = stage
            schema = req["text"]["format"]["schema"]["properties"]["rows"]
            schema.update(minItems=len(expected), maxItems=len(expected))
            schema["items"]["properties"]["id"] = dict(type="string", enum=expected)
        wire = p.encode(req)
        h = sha256(wire).hexdigest()
        bound = len(wire) + 104096 - len(req["input"][0]["content"][1]["image_url"])
        require(bound <= 272000 and len(expected) == len(set(expected)), "request size or ids")
        bounds = [bound, req["max_output_tokens"]]
        reserve = cost(model, [*bounds, 0, bound], bounds)
        key = (stage, model, retry)
        with self.lock:
            require(key not in self.seen, "duplicate image")
            self.seen.add(key)
            if key in self.calls:
                e = self.calls[key]
                require(e["hash"] == h and e["bounds"] == bounds, "changed request")
                return (
                    p.validate(req, {"rows": e["rows"]}, expected) if e["status"] == "ok" else []
                ), h
            require(self.live, "missing checkpoint")
            while self.active and self.nano + reserve > CAP:
                self.lock.wait()
            require(len(self.calls) < LIMIT and self.nano + reserve <= CAP, "budget")
            if not self.key:
                self.key = v.llm.credentials()
                require(self.key, "credentials unavailable")
            entry = dict(
                oid=stage,
                model=model,
                hash=h,
                bounds=bounds,
                nano=reserve,
                status="started",
                at=v.now(),
            )
            if retry:
                entry["retry"] = True
            self.save(entry)
            self.new += 1
            self.active += 1
        try:
            status, res = v.llm.send(wire, self.key)
            done = dict(entry, status=status)
            if status == "received":
                u = res["usage"]
                details = u.get("input_tokens_details") or {}
                usage = [
                    u["input_tokens"],
                    u["output_tokens"],
                    details.get("cached_tokens", 0),
                    details.get("cache_write_tokens", 0),
                ]
                done.update(usage=usage, nano=cost(model, usage, bounds), status="incomplete")
                if res.get("model") == model and res.get("status") == "completed":
                    parts = [a for msg in res["output"] for a in msg.get("content", [])]
                    if len(parts) == 1 and parts[0]["type"] == "output_text":
                        try:
                            rows = p.validate(req, json.loads(parts[0]["text"]), expected)
                            done.update(status="ok", rows=rows)
                        except (ValueError, p.ValidationError):
                            done.update(status="invalid")
            with self.lock:
                self.save(done)
                print(self.new, stage, model, done["status"], len(done.get("rows", [])), flush=True)
            require(status == "received", "transport " + status)
            return done.get("rows", []), h
        finally:
            with self.lock:
                self.active -= 1
                self.lock.notify_all()


def read_image(ledger, f, ds):
    for terra in (True, False):
        if not ds:
            return
        candidates = [d["candidate"] for d in ds]
        rows, h = p.reread(ledger, f, candidates, f["id"], terra)
        if not terra and not rows and ledger.calls[f["id"], LUNA, False]["status"] == "invalid":
            rows, h = p.reread(ledger, f, candidates, (f["id"],), False)
        passed = []
        for d in ds:
            c = d["candidate"]
            r = rows.get(c["id"])
            if terra:
                d.update(escalation=h, review=r, prior_review=d["review"])
            else:
                d.update(recovery_hash=h, recovery_check=r)
            reason, norm = p.gate(f, c, r) if r else ("no_response", None)
            if terra:
                d["terra_result"] = reason
            d["reason"] = reason
            if norm:
                passed.append(d)
                if not terra:
                    d.update(status="confirmed", normalization=norm)
        ds = passed


def run(mode):
    data, pool, prior = sources()
    cases, groups = prepare(data, pool, prior)
    print(len(cases), len(groups), Counter(d["reason"] for d in cases), flush=True)
    if mode == "plan":
        return
    live = mode in ("live", "trial")
    frames = data["frames"]
    with journal(live) as stream:
        ledger = Ledger(stream, live)
        keys = sorted(groups, key=lambda k: -len(groups[k]))
        if mode == "trial":
            keys = [next(k for k in keys if frames[k]["id"] == 3438)]
        with ThreadPoolExecutor(WORKERS) as workers:
            list(workers.map(lambda k: read_image(ledger, frames[k], groups[k]), keys))
        print("calls", len(ledger.calls), "new", ledger.new, "USD", ledger.nano / 1e9, flush=True)
        if mode not in ("trial", "live"):
            require(ledger.seen == ledger.calls.keys(), "orphan calls")
            finish(mode, data, pool, prior, cases, ledger)


def verify_norm(c, norm):
    if "input" in norm:
        result = normalize(norm["input"])
    else:
        field = dict(
            kind="spec",
            raw_name=norm["name"],
            raw_value=c["raw_value"],
            unit=norm["canonical"],
            condition=c["condition"] or None,
        )
        result = normalize(field, quantity=norm["quantity"])
    require(
        result["product_spec"] and result["product_spec"] == norm["product_spec"], "L2_mismatch"
    )
    return result


def match(prior, parent, name):
    return any(i == parent and vision.same_label(name, x["spec_name"]) for i, x in prior)


def finalize(data, prior, cases):
    by_listing = defaultdict(list)
    for d in cases:
        k = data["frames"][d["frame"]]["listing"]
        by_listing[k].append(d)
        if d["status"] != "confirmed":
            continue
        c = d["candidate"]
        norm = d["normalization"]
        name = norm["product_spec"]["spec_name"]
        try:
            require(not match(prior[k], c["parent"], name), "existing_duplicate")
            require(
                not re.search(r"\b(?:cooling|coolant)\s*[/›>]", c["row"] + " " + c["column"], re.I),
                "audit_subsystem",
            )
            oid = data["frames"][d["frame"]]["id"]
            require(not (oid == 4902 and c["spec_name"] == "Stroke (mm)"), "audit_label")
            require(not (oid == 4660 and c["model"] == "WYSH-3001" and name == "VA"), "audit_value")
            old = d["prior_review"]
            if vision.TOLERANCE.search(old["condition"] + " " + old["raw_value"]):
                require(
                    all(
                        compact(old[x]) in compact(pack(norm["product_spec"]["spec_data"]))
                        for x in ("condition", "raw_value")
                        if vision.TOLERANCE.search(old[x])
                    ),
                    "missing_condition",
                )
            d["l2"] = verify_norm(c, norm)
        except ValueError as exc:
            d.update(status="held", reason=str(exc))
    for k, ds in by_listing.items():
        vision.resolve(prior[k], ds)
        # Include every historical sibling, but never change an approved decision.
        peers = [
            dict(x, status="held")
            for x in data["results"][k]["decisions"]
            if x["reason"] != "reread_mismatch"
        ]
        vision.refine(ds + peers)
        seen = []
        for d in ds:
            if d["status"] == "confirmed":
                parent = d["candidate"]["parent"]
                spec = d["normalization"]["product_spec"]
                if match(seen, parent, spec["spec_name"]):
                    d.update(status="held", reason="bilingual_duplicate")
                else:
                    seen.append((parent, spec))
    return [d for d in cases if d["status"] == "confirmed"]


def packet(d, frames, pool):
    f = frames[d["frame"]]
    k, c = f["listing"], d["candidate"]
    return dict(
        listing=k,
        source=pool[k]["source"],
        parent=c["parent"],
        anchor=f["anchors"][int(c["parent"])],
        observation=f["id"],
        uid=f["uid"],
        image_sha256=f["sha256"],
        path=f["path"],
        frame=f["frame"],
        index=d["index"],
        candidate=c,
        product_spec=d["l2"]["product_spec"],
        normalization=d["l2"],
        reviews=[
            dict(api_model=TERRA, request_sha256=d["escalation"], **d["review"]),
            dict(api_model=LUNA, request_sha256=d["recovery_hash"], **d["recovery_check"]),
        ],
    )


def usage(ledger):
    by_model = {}
    for model in RATES:
        es = [e for e in ledger.calls.values() if e["model"] == model]
        by_model[model] = dict(
            calls=len(es),
            statuses=Counter(e["status"] for e in es),
            tokens=[sum(e.get("usage", [0] * 4)[i] for e in es) for i in range(4)],
            nano=sum(e["nano"] for e in es),
        )
    return dict(
        models=by_model,
        rates_nano=RATES,
        store=False,
        workers=WORKERS,
        calls=len(ledger.calls),
        estimated_usd=ledger.nano / 1e9,
        call_limit=LIMIT,
        usd_limit=CAP / 1e9,
    )


def output(path, content, verify):
    if verify:
        require(path.read_bytes() == content, "replay mismatch " + path.name)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(content)
        tmp.replace(path)
    return sha256(content).hexdigest()


SEED = 2026122561
AUDIT_HASH = "3e8ab706c783fa9f9cf776e30fd390078e0cd1ef10418e2bc5d3dcf99d633718"
NOTES = [
    ("일치", "두 번째 모델 행의 4000 x 2200, 머리글 mmxmm 유지"),
    ("일치", "하단 표 둘째 행의 Weight 12, Pump 열 바로 왼쪽"),
    ("일치", "마지막 모델 행의 1EA 340, 4EA는 1,000"),
    ("일치", "네 번째 모델 행의 Daylight 2500 mm, Stroke는 1900"),
    ("일치", "하단 표 17번 공통값이 DK2410 열을 포함하며 LIMIT는 공란"),
    ("일치", "세 번째 모델 행의 Daylight 2500 mm, Stroke는 1800"),
    ("일치", "하단 사양표 네 번째 모델 열의 로드경 12 mm, 실린더경은 25"),
    ("일치", "하단 사양표 세 번째 모델 열의 실린더경 20 mm, 로드경은 10"),
    ("일치", "둘째 행 금형 인양 30 ton, 바로 오른쪽 이동 용량은 40"),
    ("일치", "하단 표 둘째 행 실린더 용량 32.5 tons, 행정은 20 mm"),
    ("일치", "네 번째 행 이동 용량 60 ton, 표의 Loding 철자 유지"),
    ("일치", "300F 8.7 바로 위 행의 4EA 500, 1EA는 170"),
    ("일치", "세 번째 행 첫 용량 열 200 ton, 인양 용량은 40"),
    ("일치", "하단 23번 첫 모델의 225×154×498 mm, LIMIT ±3mm 보존"),
    ("일치", "같은 23번의 아래 행 10.5 kg, 별도 LIMIT ±200g 보존"),
    ("일치", "우측 모델 열 208 x 133 mm와 Note의 Max St. 200mm 보존"),
    ("일치", "세 번째 모델 행 맨 오른쪽 상승 속도 50~75 mm/sec"),
    ("일치", "네 번째 행 인양 용량 40 ton, 이동 용량은 60"),
    ("일치", "첫 행 이동 용량 30 ton, 왼쪽 인양 용량은 20"),
    ("일치", "둘째 행 하강 속도 60~65 mm/sec, 가압 속도는 5~10"),
]


def finish(mode, data, pool, prior, cases, ledger):
    frames = data["frames"]
    accepted = finalize(data, prior, cases)
    selected = random.Random(SEED).sample(accepted, min(20, len(accepted)))
    sample = [packet(d, frames, pool) for d in selected]
    print(Counter(d["reason"] for d in cases), "audit", v.digest(sample))
    if mode == "audit":
        for i, x in enumerate(sample, 1):
            c = x["candidate"]
            print(
                i,
                x["observation"],
                x["index"],
                x["anchor"],
                c["row"],
                c["column"],
                x["product_spec"],
                x["path"],
            )
        return
    require(v.digest(sample) == AUDIT_HASH, "review originals again")
    errors = Counter(dict.fromkeys(["오독", "오귀속", "공차 누락", "환각"], 0))
    for d, x, (verdict, note) in zip(selected, sample, NOTES, strict=True):
        x.update(verdict=verdict, note=note)
        if verdict != "일치":
            require(verdict in errors, "audit")
            errors[verdict] += 1
            d.update(status="held", reason="audit_" + verdict)
    packets = [packet(d, frames, pool) for d in accepted if d["status"] == "confirmed"]
    new = sorted({x["listing"] for x in packets if not prior[x["listing"]]})
    stats = dict(
        candidates=len(cases),
        images=len({frames[d["frame"]]["id"] for d in cases}),
        escalated=sum("escalation" in d for d in cases),
        proposals=sum("recovery_hash" in d for d in cases),
        before_audit=len(accepted),
        new_specs=len(packets),
        new_posts=len(new),
        listings=new,
        specs=2938 + len(packets),
        posts=1032 + len(new),
        holds=Counter(d["reason"] for d in cases if d["status"] == "held"),
    )
    require(sum(stats["holds"].values()) + len(packets) == len(cases), "totals")
    verify = mode == "verify"
    hashes = {path.name: v.filehash(path) for path in (vision.OUT, m.PACKETS, m.OUT, LOG)}
    hashes[PACKETS.name] = output(PACKETS, b"".join(p.encode(x) + b"\n" for x in packets), verify)
    fields = "frame index status reason escalation terra_result recovery_hash related_cell".split()
    failures = [
        dict(
            oid=e["oid"],
            model=e["model"],
            status=e["status"],
            nano=e["nano"],
            candidates=sum(
                frames[d["frame"]]["id"] == e["oid"]
                and ("escalation" if e["model"] == TERRA else "recovery_hash") in d
                for d in cases
            ),
        )
        for e in ledger.calls.values()
        if e["status"] != "ok"
    ]
    result = dict(
        stats=stats,
        usage=usage(ledger),
        hashes=hashes,
        failures=failures,
        audit=dict(seed=SEED, sha256=AUDIT_HASH, errors=errors, sample=sample),
        decisions=[{x: d[x] for x in fields if x in d} for d in cases],
    )
    digest = output(
        RESULT,
        (json.dumps(result, ensure_ascii=False, indent=1, allow_nan=False) + "\n").encode(),
        verify,
    )
    output(REPORT, report(result, digest).encode(), verify)
    print(stats, "verified" if verify else "built", digest)


def report(result, digest):
    s, u, a = (result[k] for k in ("stats", "usage", "audit"))
    terra = u["models"][TERRA]
    unknown = sum(
        x["nano"] for x in result["failures"] if x["status"] in ("TimeoutError", "started")
    )
    lines = [
        "# Vision 불일치 규격 복구",
        "",
        f"2026-12-25 · **규격 +{s['new_specs']}건, 규격 보유 게시물 +{s['new_posts']}개**",
        "",
        f"기존 규격 2,938건(본문 2,465건, 이전 이미지 23건, Vision 450건)에 격리 패킷을 합산하면 "
        f"규격 {s['specs']:,}건, 보유 게시물 1,032개에서 {s['posts']:,}개가 된다. 기존 시드와 DB에는 반영하지 않았다.",
        "",
        "## 판독 범위",
        "",
        f"보류 후보 {s['candidates']:,}건의 고유 관측은 {s['images']}장이다. 두 게시물에서 공유한 2212는 판매 모델명이 없어 보류했다. "
        f"기존 중복 {s['holds'].get('existing_duplicate', 0)}건을 포함해 {s['candidates'] - s['escalated']:,}건을 사전 제외했다.",
        f"Terra에 {terra['calls']}장 {s['escalated']:,}건을 한 장씩 묶어 요청했다. 정상 응답은 {terra['statuses']['ok']}장이다. "
        f"원 후보와 Terra가 일치하고 귀속 검사를 통과한 {s['proposals']}건을 Luna로 재확인했다. "
        f"최종 자동 검사 통과는 {s['before_audit']}건이다.",
        "",
        "판매 품목과 행·열 위치, 해시를 대조한 원본만 판독에 썼다. 두 모델 모두 기존 판독값과 서로의 답을 보지 않았다. "
        "모델·라벨·값·단위·조건·부품 범위를 비교하고 통합 L2 결과와 기존 정규화 결과가 일치해야 채택했다. "
        "보류 셀도 조건·공차 대조에 포함하고 게시물 내 품목별 기존 규격과 신규 규격의 충돌 및 한영 중복을 검사했다.",
        "",
        "## 복구 게시물",
        "",
        "| 게시물 | 신규 규격 | 규격 최초 확보 |",
        "|---|---:|---|",
        *[
            f"| {k} | {n} | {'예' if k in s['listings'] else '아니요'} |"
            for k, n in Counter(
                d["frame"].split("/")[0] for d in result["decisions"] if d["status"] == "confirmed"
            ).most_common()
        ],
        "",
        "## 원본 대조",
        "",
        f"자동 통과군에서 난수 시드 {a['seed']}로 {len(a['sample'])}건을 비복원 추출했다. "
        + ", ".join(f"{k} {v}건" for k, v in a["errors"].items())
        + ". "
        "같은 표의 여러 셀이 포함된 자체 검수이며 전체 정밀도 추정에는 한계가 있다.",
        "",
        "| 관측 / 셀(0부터) | 판매 모델 | 규격 | 패킷 원문값 | 원본 대조 근거 | 판정 |",
        "|---|---|---|---|---|---|",
    ]
    for x in a["sample"]:
        spec = x["product_spec"]
        cells = [
            f"{x['observation']} / {x['index']}",
            x["anchor"][1] or x["anchor"][2],
            spec["spec_name"],
            spec["raw_value"],
            x["note"],
            x["verdict"],
        ]
        lines.append(
            "| "
            + " | ".join(str(c).replace("|", "&#124;").replace("\n", " ") for c in cells)
            + " |"
        )
    lines += [
        "",
        "## 호출 및 비용",
        "",
        "| 모델 | 호출 | 입력 | 출력 | 캐시 읽기 | 캐시 쓰기 | 추산 USD |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for model, info in u["models"].items():
        tokens = " | ".join(f"{x:,}" for x in info["tokens"])
        lines.append(f"| {model} | {info['calls']} | {tokens} | {info['nano'] / 1e9:.9f} |")
    lines += [
        "",
        f"총 {u['calls']}/600회, 추산 ${u['estimated_usd']:.9f} / $6.00. 병렬 {WORKERS}, store=False. "
        f"사용량 확인분 ${u['estimated_usd'] - unknown / 1e9:.9f}와 미확인 요청의 전액 예약분 ${unknown / 1e9:.9f}를 합산했다. "
        "토큰 수에는 확인분만 집계했다. 확정 청구액과 다를 수 있다.",
        "",
        "파일럿 단가로 100만 토큰당 입력·출력·캐시 읽기는 Terra $1/$5/$0.05, Luna $0.10/$0.50/$0.01이다. "
        "캐시 쓰기에는 입력 단가의 1.25배를 적용했다. Terra는 관측당 한 번으로 제한했다. "
        "Luna의 형식 또는 ID 검증 실패에만 같은 이미지의 대상 전체를 한 번 더 요청했다.",
        "",
    ]
    for x in result["failures"]:
        lines.append(
            f"- 관측 {x['oid']} · {x['model']} · {x['status']} · {x['candidates']}건 · ${x['nano'] / 1e9:.9f}"
        )
    lines += ["", "## 보류 사유", "", "| 사유 | 건수 |", "|---|---:|"]
    lines.extend(f"| {k} | {n} |" for k, n in s["holds"].most_common())
    lines += [
        "",
        "## 재현과 SHA-256",
        "",
        "인계 폴더에서 다음 명령으로 원본과 체크포인트를 재생하고 패킷·검증 JSON·보고서를 바이트 단위로 비교한다. "
        "D 드라이브 원본 읽기 권한이 필요하다. 검증 중 API 호출과 자격 증명 읽기는 없다.",
        "",
        "```powershell",
        ".venv/Scripts/python.exe -B -X utf8 -m scripts.run_spec_boost_reread61 --verify",
        "```",
        "",
        "같은 명령에서 --plan은 사전 집계, --live는 미요청분 실행, --audit은 대조 표본 출력, "
        "--build는 표본 해시와 검수 기록 확인 후 격리 산출물 생성에 사용한다.",
        "",
    ]
    for name, h in {**result["hashes"], RESULT.name: digest, "검수 표본": a["sha256"]}.items():
        lines.append(f"- {name} `{h}`")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    for name in ("plan", "trial", "live", "audit", "build", "verify"):
        modes.add_argument("--" + name, dest="mode", action="store_const", const=name)
    run(parser.parse_args().mode)
