"""Run from handover root with python -m scripts.recover_multimodel_tables_v5."""

import argparse
import json
import random
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from l4 import table_extractor as te
from scripts.recover_verbatim_v4 import ENV, base, batch, digest, er, pack, require, v, v2

from scripts import recover_verbatim_v4 as v4

DIR = Path("validation/v5.6_final_er_v5")
SQL = Path("outputs/v5.6_final_er_v5") / v4.SQL.name
RESULT = DIR / "final_er_v5_results.json"
LOG = DIR / "table_mappings.jsonl"
AUDIT = v4.DIR / "spec_ceiling_audit.json"
SEED = 2026122505
PINS = {
    p: v4.PINS[p]
    for p in (batch.INPUT, batch.MAN, v4.FULL / "manifest.json", er.DDL, base.vision.m.PACKETS)
}
PINS.update(
    {
        Path(
            "l2/normalization/normalize.py"
        ): "80cffbe92199ff8d7592dbe8c13fd1f26a8991257706c02b46aaa498ab23d1b9",
        AUDIT: "cb25fbc14cefea5447dafc2c6e1fb13b4ea8b77a3c744b114832c58d1b429e17",
        v4.RESULT: "232b274a7d477493b9b93a281b139db560e69c31376634879af26e19b5fbd93e",
        v4.SQL: "2737acb05d3a7615effc51d471d687ba7ed6cce0cf04c88f9ba97b9c21f03dfc",
    }
)


def check_inputs():
    for p, h in PINS.items():
        require(er.digest(p) == h, str(p))


def baseline():
    rows = base.node(
        base.BASE, dict(file=str(v4.SQL), ddl56=er.DDL.read_text(encoding="utf8"), jsonl=""), ENV
    )
    items, prior = defaultdict(dict), defaultdict(list)
    for r in rows:
        k = r["source_name"] + ":" + r["source_listing_key"]
        items[k][r["listing_item_id"]] = r["raw_model_name"]
        if r["product_spec_id"]:
            prior[k].append(r)
    require(sum(map(len, items.values())) == 6018 and sum(map(len, prior.values())) == 6723, "v4")
    return items, prior


def prepare(items, prior):
    proxy = v.read(AUDIT)["model_cell_proxy"]
    require(len(proxy) == 110 and sum(proxy.values()) == 6231, "audit population")
    refs = {**v.read(batch.MAN)["refs"], **v.read(v4.FULL / "manifest.json")["refs"]}
    jobs, sources, counts = {}, {}, Counter()
    for k, expected in proxy.items():
        s = sources[k] = batch.fetch(batch.INPUT, refs[k])
        require(not s["block"] and s["restored"] and s["source"]["listing"] == k, "source")
        models = {te.key(x) for x in items[k].values() if x}
        observed, seen = set(), set()
        for t, grid in te.source_tables(s["sources"]).items():
            rows = defaultdict(list)
            for (i, j), cell in sorted(grid.items()):
                if (i, j) == (cell.row, cell.col):
                    rows[i].append((j, te.key(cell.raw_text)))
            matches = []
            for i, row in rows.items():
                names = {x for j, x in row if x in models}
                if names:
                    matches.append((i, tuple((j, x) for j, x in row if x in names)))
                digits = tuple((j, x) for j, x in row if x not in names and re.search(r"\d", x))
                if len(names) == 1 and len(digits) >= 3:
                    observed.add((next(iter(names)), digits))
            if not matches:
                continue
            counts["matched_tables"] += 1
            # Localized copies often have entirely different headers but identical model and numeric axes.
            signature = (
                tuple(matches),
                tuple(
                    (i, j, x)
                    for i, row in rows.items()
                    for j, x in row
                    if re.search(r"\d", x) and i >= matches[0][0]
                ),
            )
            if signature in seen:
                counts["parallel_copy"] += 1
                continue
            seen.add(signature)
            jobs[k + "/" + t] = grid
        n = sum(len(x) for _, x in observed)
        require(n - len(prior[k]) == expected, "proxy " + k)
        counts["digit_cells"] += n
        counts["prior_specs"] += len(prior[k])
    require({x.split("/")[0] for x in jobs} == proxy.keys(), "coverage")
    counts["jobs"] = len(jobs)
    print(counts, flush=True)
    return sources, jobs, counts


obj = batch.llm.obj
integer = dict(type="integer")
boolean = dict(type="boolean")
string = dict(type="string")
SCHEMA = obj(
    dict(
        is_spec_table=boolean,
        orientation=v.choice("models_in_columns models_in_rows not_mappable"),
        model_axis_mapping=v.array(obj(dict(index=integer, listing_item_id=integer))),
        spec_axis_mapping=v.array(
            obj(dict(index=integer, spec_name=string, header_unit=string, is_valid_spec=boolean))
        ),
    )
)
VALIDATOR = batch.Draft202012Validator(SCHEMA)
OUTPUT = 4800


def request(grid, items):
    return pack(
        dict(
            model="gpt-6-luna",
            store=False,
            instructions=te.PROMPT,
            input=pack(te.outline(grid, items)),
            reasoning=dict(effort="low"),
            service_tier="default",
            max_output_tokens=OUTPUT,
            text=dict(
                format=dict(type="json_schema", name="table_mapping", strict=True, schema=SCHEMA)
            ),
        )
    ).encode()


def checked(payload, _):
    require(payload.get("model") == "gpt-6-luna", "model_mismatch")
    require(payload.get("status") == "completed", "incomplete")
    parts = [p for msg in payload["output"] for p in msg.get("content", [])]
    require(len(parts) == 1 and parts[0]["type"] == "output_text", "invalid_output")
    result = json.loads(parts[0]["text"])
    require(VALIDATOR.is_valid(result), "schema")
    return result


# Re-present ambiguous axes as explicit coordinates. For parallel Model blocks only
# the left block contains confirmed items. Never merge two answers for a single table.
RECHECK = {
    "tradeKorea:753988/T9",
    "komachine:89737/T28",
    "komachine:90640/T40",
    "komachine:134929/T79",
}


def mappings(jobs, items, live, pilot=False):
    requests = {k: request(g, items[k.split("/")[0]]) for k, g in jobs.items()}
    for job in sorted(RECHECK & jobs.keys()):
        payload = json.loads(requests[job])
        inp = json.loads(payload["input"])
        if job == "tradeKorea:753988/T9":
            inp["cells"] = [x for x in inp["cells"] if x[1] <= 3 and x[0] >= 3]
            inp["shape"][1] = 3
        inp["model_coordinates"] = [
            [r, c, ident]
            for r, c, text, *_ in inp["cells"]
            for ident, m in inp["listing_items"].items()
            if te.key(text) == te.key(m)
        ]
        payload.update(
            input=pack(inp),
            instructions=te.PROMPT
            + " model_coordinates = [row,column,id]. Model in first column means models_in_rows, "
            "in first row means models_in_columns. Use each spec index at most once.",
        )
        requests[job + "#axes"] = pack(payload).encode()
    hashes = {k: batch.sha256(req).hexdigest() for k, req in requests.items()}
    require(len(set(hashes.values())) == len(requests) <= 300, "request collision or limit")
    for body in requests.values():
        payload = json.loads(body)
        require(
            payload["store"] is False
            and payload["model"] == batch.llm.MODEL == "gpt-6-luna"
            and payload["max_output_tokens"] == OUTPUT,
            "transport",
        )
    with patch.multiple(
        batch, LIMIT=300, CAP=2_000_000_000, RETRY=set(), OUTPUTS=[OUTPUT], checked=checked
    ):
        ledger = batch.Ledger(LOG, live, workers=8)
        require(
            all(hashes.get(t["listing"]) == t["hash"] for t in ledger.attempts), "checkpoint drift"
        )

        def run(k):
            result = ledger.invoke(requests[k], k, 1, 0, "table")
            if result is not None:
                VALIDATOR.validate(result)
            return result

        todo = [k for k in jobs if k.startswith("komachine:139012/")] if pilot else list(requests)
        with ThreadPoolExecutor(max_workers=1 if pilot else 8) as pool:
            answers = dict(zip(todo, pool.map(run, todo), strict=False))
        print(ledger.summary(), ledger.halt, flush=True)
        require(
            not ledger.halt and (pilot or len(ledger.attempts) == len(requests)),
            "collection interrupted",
        )
        if not pilot:
            for job in RECHECK & jobs.keys():
                answers[job] = answers.pop(job + "#axes")
        return answers, ledger.summary()


# Localized copies where the same model has the same set of columns.
# Prefer the matching English counterpart for comparisons to the existing v4 labels.
PARALLEL = {
    "komachine:142475/T175",
    "komachine:142476/T137",
    "komachine:35839/T166",
    "komachine:56045/T70",
    "komachine:56271/T40",
}
ALIASES = {
    "무게": "weight",
    "중량": "weight",
    "중량weight": "weight",
    "최고사용회전수": "maxpermissiblespeedrpm",
    "튜브치수": "tubesize",
    "적용온도": "correcttemperaturetobeapplied",
    "접속방법": "howtoconnecttheitem",
    "주위온도": "environmenttemp",
    "유체온도": "liquidtemp",
    "open/close조절시간": "thetimeforopen/close",
    "전압": "voltage",
    "전류": "current",
    "재질": "material",
    "길이": "length",
    "높이": "height",
    "폭": "width",
    "용량": "capacity",
    "소비전력": "powerconsumption",
    "주파수": "frequency",
    "정격전압": "ratedvoltage",
    "출력": "output",
    "입력": "input",
    "색상": "color",
}


def label(name):
    name = re.sub(r"^(?:unit\s*:\s*mm|specification)\s*/\s*", "", name, flags=re.I)
    name = re.sub(r"[\[(](?:mm|kg|kW|V|A|°C|℃|rpm|m/min|cc|bar|Hz)[\])]", "", name, flags=re.I)
    name = re.sub(r"^(?:크기|dimensions?)\s*/\s*", "", name, flags=re.I)
    name = re.sub(r"\s*(?:°C|℃)$", "", name)
    name = re.sub(r"[\s.]", "", name).casefold()
    return ALIASES.get(name, name)


def equivalent(a, b):
    x, y = label(a), label(b)
    return (
        base.same_label(a, b)
        or x == y
        or (x in y.split("/") or y in x.split("/"))
        and min(len(x), len(y)) >= 3
    )


def select(items, prior, jobs, answers):
    held, groups = Counter(), defaultdict(list)
    for job, grid in jobs.items():
        k, table = job.split("/")
        for row in te.extract(grid, answers[job], items[k], held):
            name, ident = row["spec_name"], row["item_id"]
            if job in PARALLEL:
                held["localized_copy"] += 1
                continue
            # Two localized gear pump tables disagree on rotation and pressure, and the
            # second has an additional left-handed model in each row.
            if job == "komachine:142535/T30" or (
                k == "komachine:142535" and row["col"] in (4, 5, 7)
            ):
                held["conflicting_versions"] += 1
                continue
            if any(
                p["listing_item_id"] == ident and equivalent(name, p["spec_name"]) for p in prior[k]
            ):
                held["v4_duplicate_or_conflict"] += 1
                continue
            groups[ident, label(name)].append(
                dict(row, listing=k, table=table, orientation=answers[job]["orientation"])
            )
    kept = []
    for peers in groups.values():
        if len({te.key(x["raw_value"]) for x in peers}) > 1:
            held["new_conflict"] += len(peers)
            continue
        held["duplicate"] += len(peers) - 1
        kept.append(peers[0])
    return sorted(kept, key=lambda x: (x["listing"], x["table"], x["row"], x["col"])), held


def packets(rows, sources, items, times):
    by_model = defaultdict(lambda: defaultdict(list))
    for row in rows:
        k = row["listing"]
        by_model[k][items[k][row["item_id"]]].append(row)
    prefix = "s3://venfit-l4v21-development-only/"
    run = dict(
        stage="L4",
        started_at=times[0],
        finished_at=times[1],
        manifest_uri=prefix + "v56_final_v5/" + digest(rows) + "/manifest.json",
        result_uri=prefix + RESULT.as_posix(),
    )
    result = []
    with base.vision.m.PACKETS.open(encoding="utf8") as stream:
        for original in map(json.loads, stream):
            src = original["source"]
            k = src["mall"] + ":" + src["listing_id"]
            if k not in by_model:
                continue
            s = sources[k]
            require(all(s["source"][f] == val for f, val in src.items()), "source mismatch")
            group = by_model.pop(k)
            children = []
            for anchor in original["items"]:
                subset = group.pop(anchor["raw_model_name"], [])
                if not subset:
                    continue
                (proof,) = (e for e in anchor["evidence"] if e["ref"] == anchor["evidence_ref"])
                item = dict(anchor, evidence=[proof], specs=[], suppliers=[])
                for x in subset:
                    loc = x["evidence_loc"]
                    cell = s["sources"][loc]
                    require(cell["text"][x["start"] : x["end"]] == x["raw_value"], "excerpt")
                    ref = f"table-{x['table']}-{x['row']}-{x['col']}"
                    locator = {
                        a: x[a]
                        for a in (
                            "table",
                            "row",
                            "col",
                            "origin",
                            "span",
                            "model_loc",
                            "header_locs",
                            "header_unit",
                            "evidence_loc",
                            "start",
                            "end",
                            "orientation",
                        )
                    }
                    locator.update(
                        location=cell["locator"], sha256=src["sha256"], revision=src["revision"]
                    )
                    item["evidence"].append(
                        dict(
                            ref=ref,
                            observation_id=ref,
                            excerpt=x["raw_value"],
                            locator=pack(locator),
                            captured_at=s["capture"][src["sha256"]],
                            s3_uri=prefix + src["revision"] + "/" + src["sha256"],
                        )
                    )
                    spec = {a: x[a] for a in ("spec_name", "spec_type", "spec_data", "raw_value")}
                    item["specs"].append(
                        dict(
                            decision="confirmed",
                            evidence_ref=ref,
                            observation_id=ref,
                            product_spec=spec,
                        )
                    )
                children.append(item)
            require(not group, "unresolved anchor " + k)
            result.append(dict(original, items=children, run=run))
    require(not by_model, "missing listings")
    return result


def load(rows, data, usage, posts, output):
    prior = v.read(v4.RESULT)
    ddl = er.DDL.read_text(encoding="utf8")
    manifest = dict(
        manifest_uri=data[0]["run"]["manifest_uri"],
        input_sha256=base.vision.v.prior.old.preflight(data)["input_sha256"],
    )
    phase6 = v2.PHASE6.replace(
        "183c391982ef92a0d29f61d5b8945ee59a6276d7aba117bbc9886915734c5441",
        prior["phase6"]["runs"][0]["snapshot_sha256"],
    ).replace(
        "    const current=await snapshot(db)",
        """
    if(!initial) await db.query('UPDATE venfit.processing_run SET llm_call_count=$1,llm_cost_usd=$2 WHERE manifest_uri=$3',
      [usage.calls,usage.cost,manifest.manifest_uri])
    const current=await snapshot(db)""",
    )
    compare = (
        v2.COMPARE.replace("preserved,32083", "preserved,39288")
        .replace("slice(3122)", "slice(6723)")
        .replace("llm_call_count,0", "llm_call_count,usage.calls")
    )
    seed = output.parent / er.SEED.name
    params = dict(
        seed=str(v4.SQL),
        posts=posts,
        n=len(rows),
        calls=usage["calls"],
        cost=None if usage["outstanding"] else usage["settled"],
    )
    phase = base.node(
        phase6,
        dict(
            ddl56=ddl,
            file=str(seed),
            manifest=manifest,
            jsonl="".join(pack(p) + "\n" for p in data),
            usage=params,
        ),
        ENV,
    )
    require(
        len({r["snapshot_sha256"] for r in phase["runs"]}) == 1
        and all(not x["inserted"] for r in phase["runs"][1:] for x in r["counts"].values()),
        "phase replay",
    )
    print("Phase 6", phase["posts"], flush=True)
    result = er.build(seed, output, env=ENV, expected_sha256=er.digest(seed))
    check = result["validation"]
    require(
        check["conflict_blocked"]
        and check["imported"] == check["replay"]
        and check["replay_added"] == 0
        and check["imported"]["constraints"] == {"total": 262, "valid": 262}
        and not any(check["errors"].values())
        and sum(check["imported"]["counts"].values()) == 39289 + 2 * len(rows),
        "ER",
    )
    comparison = base.node(compare, dict(ddl56=ddl, file=str(output), jsonl="", usage=params), ENV)
    require(comparison["prior_sha256"] == prior["comparison"]["final_sha256"], "baseline snapshot")
    added = {(r["listing_item_id"], r["spec_name"]): r for r in comparison.pop("added")}
    for x in rows:
        spec = added.pop((x["item_id"], x["spec_name"]))
        require(
            spec["raw_value"] == x["raw_value"]
            and spec["spec_data"] == dict(kind=x["spec_type"], **x["spec_data"]),
            "imported spec",
        )
        x.update(product_spec_id=spec["product_spec_id"], evidence_id=spec["evidence_id"])
    require(not added, "unexpected specs")
    result.update(phase6=phase, comparison=comparison, accepted=rows)
    return result


def build(items, prior, sources, jobs, counts, verify):
    answers, usage = mappings(jobs, items, False)
    rows, held = select(items, prior, jobs, answers)
    old = Counter(x["spec_data"]["kind"] for group in prior.values() for x in group)
    new = Counter(x["spec_type"] for x in rows)
    affected = Counter(x["listing"] for x in rows)
    posts = {k for k, p in prior.items() if p}
    stats = dict(
        counts,
        prior_kinds=old,
        added=new,
        final_kinds=old + new,
        recovered=len(rows),
        touched_items=len({x["item_id"] for x in rows}),
        touched_posts=len(affected),
        posts_before=len(posts),
        posts_after=len(posts | affected.keys()),
        shared=sum(x["span"] != [1, 1] for x in rows),
        per_post={k: affected[k] for k in sources},
        held=held,
    )
    print(len(rows), new, held, flush=True)
    require(affected["komachine:139012"] == 284 and len(sources) == 110, "coverage regression")
    for x in rows:
        k = x["listing"]
        g = jobs[k + "/" + x["table"]]
        value = g[x["row"], x["col"]]
        info = sources[k]["sources"]
        model = info[x["model_loc"]]
        _, r, c, rs, cs = model["cell"]
        require(
            value.evidence_loc == x["evidence_loc"]
            and value.raw_text == x["raw_value"]
            and te.key(model["text"]) == te.key(items[k][x["item_id"]])
            and (
                c <= x["col"] < c + cs
                if x["orientation"] == "models_in_columns"
                else r <= x["row"] < r + rs
            ),
            "model or coordinate drift",
        )
        x["model"] = model["text"]
        x["headers"] = [info[loc]["text"] for loc in x["header_locs"]]
    audit = random.Random(SEED).sample(rows, 30)
    events = [json.loads(line)["at"] for line in LOG.read_bytes().splitlines()]
    times = [min(events), max(events)]
    data = packets(rows, sources, items, times)
    SQL.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=SQL.parent) as folder:
        output = Path(folder) / SQL.name
        result = load(rows, data, usage, stats["posts_after"], output)
        result.update(
            times=times,
            stats=stats,
            audit_seed=SEED,
            audit=audit,
            usage=usage,
            model="gpt-6-luna",
            terra_calls=0,
            store=False,
            checkpoint_sha256=er.digest(LOG),
            protected={p.as_posix(): h for p, h in PINS.items()},
        )
        check_inputs()
        if verify:
            require(
                pack(result) == pack(v.read(RESULT)) and er.digest(output) == er.digest(SQL),
                "offline drift",
            )
            print("Verified offline, API calls 0")
        else:
            batch.save(RESULT, result)
            output.replace(SQL)
        print(result["sha256"], er.digest(RESULT))


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--collect", action="store_true")
    modes.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    with patch.object(batch, "DIR", DIR), batch.exclusive():
        check_inputs()
        items, prior = baseline()
        sources, jobs, counts = prepare(items, prior)
        if args.collect:
            if not LOG.exists():
                mappings(jobs, items, True, pilot=True)
            mappings(jobs, items, True)
        else:
            with batch.offline():
                build(items, prior, sources, jobs, counts, args.verify)


if __name__ == "__main__":
    main()
