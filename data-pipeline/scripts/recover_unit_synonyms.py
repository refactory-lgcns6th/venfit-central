"""Offline v3 recovery. From the handover root run python -m scripts.recover_unit_synonyms."""

import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.recover_unit_disagreement import base, batch, digest, er, pack, require

from scripts import recover_unit_disagreement as v2

SQL = Path("outputs/v5.6_final_er_v3") / v2.SQL.name
RESULT = Path("validation/v5.6_final_er_v3/final_er_v3_results.json")
PINS = {
    **v2.PINS,
    v2.SQL: "264df827592cf7902963ea6ed6a1afcc406830fed707b44fe9f1345d882d8fb8",
    v2.RESULT: "9d52dd23db5bcaef2bcb626b3451b3432ea94dca8e0bd0e75ea257d96c543e2e",
}
SAMPLE = "v56-unit-synonyms-audit-1"

# Exact, directional matches only. L2 independently checks the quoted unit and expression.
ALIASES = {
    "current": ("electric current", "electric_current", "전류"),
    "voltage": (
        "전압",
        "electric voltage",
        "electric potential difference",
        "electric_potential_difference",
        "peak_to_peak_voltage",
    ),
    "mass": ("질량", "weight", "중량"),
    "length": (
        "길이",
        "diameter",
        "width",
        "height",
        "thickness",
        "wavelength",
        "length (diameter)",
        "length range",
        "length_dimensions",
        "length dimensions",
        "length (three dimensions)",
        "length (two dimensions)",
        "length (three-axis travel)",
        "길이(가로 × 깊이 × 높이)",
        "dimensions",
        "dimension",
    ),
    "temperature": ("온도", "온도 범위", "temperature range"),
    "temperature_delta": ("temperature difference",),
    "flow": (
        "volume_flow_rate",
        "volumetric_flow_rate",
        "volume flow rate",
        "volumetric flow rate",
        "체적 유량",
        "volume_flow",
        "flow_rate",
        "flow rate",
    ),
    "rotation": (
        "rotational_speed",
        "rotation_rate",
        "rotation_speed",
        "rotational speed",
        "rotation rate",
        "rotation speed",
        "회전속도",
        "회전 속도",
        "rotation_frequency",
    ),
    "number": (
        "count",
        "axis_count",
        "channel_count",
        "lane_count",
        "color_count",
        "operator_count",
        "number of colors",
    ),
    "percent": (
        "percentage",
        "relative_humidity",
        "relative humidity",
        "mass_fraction",
        "percentage composition",
        "composition percentage",
        "percent_composition",
        "volume_fraction",
        "백분율",
        "percent content",
        "solid_content_percent",
        "percentage of full scale",
        "moisture absorption percentage",
        "amine percentage",
        "damping_percent",
    ),
    "ppm": (
        "parts per million",
        "농도",
        "concentration",
        "moisture concentration",
        "CO₂ 농도 측정 범위",
        "CO 농도 측정 범위",
    ),
    "speed": ("linear_speed", "속도"),
    "frequency": ("주파수",),
    "power": ("전력", "electric_power"),
    "pressure": ("압력", "압력 (pmax)"),
    "volume": ("부피",),
    "resistance": ("저항", "electrical_resistance", "electrical resistance", "전기 저항"),
    "time": ("시간", "time interval"),
}

# Frozen source exceptions. "Safety 0%" loses the distinction between nitrite and amines.
HOLDS = {
    "tradeKorea:807093/0.p2": "ambiguous_label",
    "tradeKorea:807093/0.p3": "ambiguous_label",
    "tradeKorea:856986/0.P2": "duplicate_motor_speed",  # Speed in the table repeats the motor prose.
    "komachine:136666/0.0_p4": "missing_condition",  # 50 Hz and 60 Hz ranges differ.
    "daara:1668108/0.p5": "missing_condition",  # Full scale, 25 °C, <=200 Hz.
    "komachine:134307/0.p9": "missing_condition",  # Non-condensing only.
}


def recover(d, sales):
    c, r = d["candidate"], d["review"]
    require(
        c["kind"] == "spec" and d["status"] == "held" and d["reason"] == "unit_disagreement",
        "not_candidate",
    )
    u, w = c["unit"], r["unit"]
    require(
        r["verdict"] == "confirm"
        and r["issues"] == []
        and w["unit_status"] == "verified"
        and w["expression_preserved"] is True
        and u["canonical_unit"] == w["verified_unit"],
        "outside_scope",
    )
    kind, alias = u["quantity_kind"], w["verified_quantity"]
    require(alias in ALIASES.get(kind, ()), "unmapped")
    require((d["part"], c["parent"]) in sales, "unverified_parent")
    require(u["spec_kind"] == w["spec_kind"] == "quantity", "not_quantity")
    # Both conversion and audit_row recalculate from this copy. Retain the journal spelling.
    mapped = dict(r, unit=dict(w, verified_quantity=kind, original_quantity=alias))
    norm = batch.specification(c, mapped)
    p = norm["product_spec"]
    require(norm["quantity"] == kind, "quantity_mismatch")
    if kind == "number":
        require(
            u["canonical_unit"] in (None, "")
            and not batch.v.fields(c).get("raw_unit")
            and p["spec_type"] == "numeric"
            and type(p["spec_data"]["value"]) is int
            and p["spec_data"]["value"] >= 0,
            "not_count",
        )
    if alias in ("dimension", "dimensions"):
        require(p["spec_type"] == "dimension", "not_dimensions")
    require(p["spec_name"] != p["raw_value"].strip(), "value_as_label")
    return dict(d, status="confirmed", reason="confirmed", review=mapped, normalization=norm)


def scan(prior):
    seen, stats, held, rows, origin = set(), Counter(), {}, [], {}
    # v2.replay validates the frozen requests, decisions, source offsets and parent packets.
    with batch.offline(), patch.object(v2, "recover", recover):
        for name, n in ((batch.NAME, 2000), ("l4v2_full", 2273)):
            for row in v2.replay(name, n, seen, held, stats):
                unit = row["verified"]
                unit["verified_quantity"] = unit.pop("original_quantity")
                rows.append(row)
            origin.update(dict.fromkeys(seen - origin.keys(), name))
    keys = {r["key"] for r in rows}
    old = {r["key"] for r in prior["accepted"]}
    require(
        len(seen) == 4273
        and len(old) == 92
        and old <= held.keys()
        and keys | held.keys() == old | prior["held"].keys()
        and len(rows) + len(held) == 1487,
        "coverage",
    )
    held = {k: v for k, v in held.items() if k not in old and v != "outside_scope"}
    require(len(rows) + len(held) == 801, "pool")
    pool = Counter(origin[k.rsplit("/", 1)[0]] for k in keys | held.keys())
    require(HOLDS.keys() <= keys, "manual hold drift")
    held.update(HOLDS)
    stats.update(posts=len(seen), candidates=801, passed=len(rows))
    return [r for r in rows if r["key"] not in held], held, stats, origin, pool


def merge(dbrows, rows, held, stats, origin):
    ids, existing = {}, []
    for r in dbrows:
        ident = (
            r["source_name"],
            r["source_listing_key"],
            r["raw_model_name"],
            r["raw_item_name"],
            r["raw_configuration"],
        )
        item = r["listing_item_id"]
        require(ids.setdefault(ident, item) == item, "ambiguous item")
        if r["product_spec_id"]:
            existing.append(
                dict(
                    worker=0,
                    line=r["product_spec_id"],
                    item_id=item,
                    listing=f"{ident[0]}:{ident[1]}",
                    spec_name=r["spec_name"],
                    spec_data=r["spec_data"],
                    key=f"0/{r['product_spec_id']}",
                )
            )
    posts = {r["listing"] for r in existing}
    require(
        len(ids) == 6018
        and len(existing) == 3214
        and len(posts) == 1075
        and posts <= origin.keys(),
        "baseline",
    )
    for r in rows:
        src, i = r["packet"]["source"], r["item"]
        r["item_id"] = ids[
            src["mall"],
            src["listing_id"],
            i["raw_model_name"],
            i["raw_item_name"],
            i["raw_configuration"],
        ]
    kept, conflicts = base.merge(existing + rows)
    held.update(conflicts)
    new = {r["listing"] for r in kept}
    stats.update(
        baseline_posts=len(posts),
        recovered=len(kept),
        affected=len(new),
        new_posts=len(new - posts),
        final_posts=len(posts | new),
        final_specs=len(existing) + len(kept),
    )
    require(
        len(held) + len(kept) == 801 and len({r["key"] for r in kept} - held.keys()) == len(kept),
        "merge accounting",
    )
    print(stats, Counter(held.values()), conflicts, flush=True)
    return kept


def build():
    started = datetime.now(UTC).isoformat()
    for path, h in PINS.items():
        require(er.digest(path) == h, str(path))
    prior = batch.v.read(v2.RESULT)
    rows, held, stats, origin, pool = scan(prior)
    modules = Path.home() / "AppData/Local/Temp/venfit-phase6-01a2a636/node_modules"
    env = dict(os.environ, NODE_PATH=os.environ.get("NODE_PATH") or str(modules))
    ddl = er.DDL.read_text(encoding="utf8")
    dbrows = base.node(base.BASE, dict(file=str(v2.SQL), ddl56=ddl, jsonl=""), env)
    kept = merge(dbrows, rows, held, stats, origin)
    data = v2.packets(kept, started)
    run = data[0]["run"]
    run["manifest_uri"] = run["manifest_uri"].replace("v56_final_v2/", "v56_final_v3/")
    run["result_uri"] = run["result_uri"].replace(v2.RESULT.as_posix(), RESULT.as_posix())
    require(all(row["run"] == run for row in data), "inconsistent run")
    manifest = dict(
        manifest_uri=run["manifest_uri"],
        input_sha256=base.vision.v.prior.old.preflight(data)["input_sha256"],
    )
    phase6 = v2.PHASE6.replace(
        "183c391982ef92a0d29f61d5b8945ee59a6276d7aba117bbc9886915734c5441",
        prior["phase6"]["runs"][0]["snapshot_sha256"],
    )
    compare_sql = v2.COMPARE.replace("preserved,32083", "preserved,32268").replace(
        "slice(3122)", "slice(3214)"
    )
    SQL.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=SQL.parent) as folder:
        seed, output = Path(folder) / er.SEED.name, Path(folder) / SQL.name
        phase = base.node(
            phase6,
            dict(
                ddl56=ddl,
                file=str(seed),
                manifest=manifest,
                jsonl="".join(pack(r) + "\n" for r in data),
                usage=dict(seed=str(v2.SQL), posts=stats["final_posts"], n=len(kept)),
            ),
            env,
        )
        print("Phase 6", phase["posts"], flush=True)
        result = er.build(seed, output, env=env, expected_sha256=er.digest(seed))
        check = result["validation"]
        counts = check["imported"]["counts"]
        require(
            check["conflict_blocked"]
            and check["replay_added"] == 0
            and check["imported"] == check["replay"]
            and check["imported"]["constraints"] == {"total": 262, "valid": 262}
            and not any(check["errors"].values())
            and counts["product_spec"] == stats["final_specs"]
            and sum(counts.values()) == 32269 + 2 * len(kept),
            "ER validation",
        )
        compare = base.node(
            compare_sql,
            dict(ddl56=ddl, file=str(output), jsonl="", usage=dict(seed=str(v2.SQL))),
            env,
        )
        require(compare["prior_sha256"] == prior["comparison"]["final_sha256"], "baseline snapshot")
        added = {(s["listing_item_id"], s["spec_name"]): s for s in compare.pop("added")}
        accepted = []
        for r in kept:
            s = added.pop((r["item_id"], r["spec_name"]))
            require(
                s["raw_value"] == r["raw_value"]
                and s["spec_data"] == dict(r["spec_data"], kind=r["spec_type"]),
                r["key"],
            )
            accepted.append(
                dict(
                    {
                        k: v
                        for k, v in r.items()
                        if k not in ("item", "packet", "spec", "worker", "line")
                    },
                    batch=origin[r["listing"]],
                    evidence_id=s["evidence_id"],
                    product_spec_id=s["product_spec_id"],
                )
            )
        require(not added, "unexpected spec")
        stats["accepted_quotes"] = sum(len(r["facts"]) + len(r["citations"]) for r in accepted)
        sample = sorted(accepted, key=lambda r: digest([SAMPLE, r["key"]]))[:25]
        require(len(sample) == 25, "sample")
        for path, h in PINS.items():
            require(er.digest(path) == h, str(path))
        result.update(
            phase6=phase,
            comparison=compare,
            stats=stats,
            pool=pool,
            aliases=ALIASES,
            held=held,
            held_counts=Counter(held.values()),
            accepted=accepted,
            audit=[r["key"] for r in sample],
            audit_seed=SAMPLE,
            protected={str(p): h for p, h in PINS.items()},
            new_calls=0,
            new_usd=0,
        )
        RESULT.parent.mkdir(parents=True, exist_ok=True)
        RESULT.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8", newline="\n"
        )
        output.replace(SQL)
        print(counts, result["sha256"], er.digest(RESULT))


if __name__ == "__main__":
    build()
