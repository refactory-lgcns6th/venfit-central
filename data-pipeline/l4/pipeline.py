"""Verify proposals against source facts. Only independent confirmed relations can leave L4."""

import json
import subprocess
from collections import Counter, defaultdict

from l2.attribution import assign, media_row
from l2.engine import Spec, pack
from l2.normalization.normalize import normalize
from l2.records import require
from media_l1.import_existing import PROJECT

from . import llm


def normalized(o):
    n = normalize(dict(o["l1"], kind=o["kind"], l4_reasons=o["l4_reasons"]))
    n.pop("input")
    product = n.pop("product_spec")
    reasons = n.pop("l4_reasons")
    return pack([n, product, reasons]) == pack([o["l2"], o["product_spec"], o["l4_reasons"]])


def assignment_row(c, sale, o):
    src = o["l1"]["source"]
    e = c.engine
    if o["origin"] == "body":
        ctx = src["context"]
        (value,) = ctx["value_refs"]
        (applies,) = ctx["model_cell_refs"]
        return Spec(sale, e.refs[value], e.refs[applies])
    (link,) = [
        link_row
        for link_row in c.links
        if link_row["ref"] in src["refs"]
        and link_row["sha256"] == src["hash"]
        and link_row["observation"]["unit"]["id"] == src["uid"]
    ]
    refs = [
        e.refs[k]
        for k, v in e.ev.items()
        if v["rule_id"] in ("image_url", "media_url", "pdf_url")
        and v.get("raw_value") == link["url"]
    ]
    if not refs:
        refs = [
            e.refs[k]
            for k, v in e.ev.items()
            if v["rule_id"] == "description_html" and link["url"] in str(v.get("raw_value"))
        ]
    nums = {k.removeprefix("raw_"): v["index"] + 1 for k, v in src["cells"].items()}
    (table,) = [
        x["table"] for x in link["observation"]["tables"] if x["table"]["id"] == src["table"]
    ]
    value = table["cells"][nums["value"] - 1]
    models = [
        i
        for i in table.get("model_rows", [])
        if table["cells"][i - 1][5] == e.raw(sale.code)
        and value[0] <= table["cells"][i - 1][0] < value[0] + value[2]
    ]
    if len(models) == 1:
        nums["model"] = models[0]
    return media_row(link, refs[0] if len(refs) == 1 else None, src["table"], **nums)


def guard_record(d):
    if d is None:
        return None
    return dict(
        id=d.decision_id,
        status=d.status,
        reasons=d.reason_codes,
        evidence=[r.key for r in d.evidence_refs],
        conflicts=[r.key for r in d.conflict_refs],
        holds=[r.key for r in d.inherited_hold_refs],
        dependencies=[r.key for r in d.dependency_refs],
    )


def key(d):
    return d["target_type"], d["candidate_id"], d["observation_id"]


def verify(c, respond=llm.mock):
    try:
        response = json.loads(respond(c.prompt))
        if not llm.VALIDATOR.is_valid(response):
            return {"error": "schema"}
        if Counter(map(key, response["decisions"])) != Counter(map(key, c.prompt["tasks"])):
            return {"error": "target_mismatch"}
    except json.JSONDecodeError:
        return {"error": "invalid_json"}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        reason = str(exc) if type(exc) is ValueError else ""
        return {
            "error": reason
            if reason
            in (
                "api_failure",
                "input_limit",
                "budget_limit",
                "listing_limit",
                "credentials_or_model",
                "usage_or_model",
            )
            else "call_failed"
        }
    answers = {key(d): d for d in response["decisions"]}
    observations = {o["observation_id"]: o for o in c.packet["observations"]}
    engine = c.engine
    parents = engine.run(list(c.sales.values())).decisions
    guards = {}
    specs = [
        oid for oid, ob in c.prompt["observations"].items() if ob["kind"] not in ("party", "model")
    ]
    for cid, sale in c.sales.items():
        (parent,) = [
            p
            for p in parents
            if sale.code in p.target_refs
            and json.loads(p.decision_result)["code"] == engine.raw(sale.code)
        ]
        guards[cid, None] = parent
        rows = {}
        for oid in specs:
            try:
                rows[oid] = assignment_row(c, sale, observations[oid])
            except (ValueError, KeyError, IndexError, TypeError):
                continue
        if rows:
            decisions = assign(engine, parent, rows.values())
            for oid, d in zip(rows, decisions, strict=True):
                guards[cid, oid] = d

    return _validate(c, answers, observations, guards)


def _validate(c, answers, observations, guards):
    checks = {oid: normalized(o) for oid, o in observations.items()}
    engine = c.engine
    known = c.prompt["evidence"].keys() | c.prompt["observations"].keys()
    results, sales_ok = [], set()
    groups = defaultdict(list)
    for task in c.prompt["tasks"]:
        kind, cid, oid = key(task)
        d = answers[key(task)]
        guard = guards.get((cid, oid))
        o = observations.get(oid)
        errors = []
        cited = set(d["evidence_ids"])
        if not known.issuperset(
            cited.union(d["counter_evidence_ids"], d["conflict_ids"], d["qualifier_refs"])
        ):
            errors.append("foreign_evidence")
        if not cid:
            errors.append("no_sale_candidate")
        if (oid or cid) not in cited:
            errors.append("missing_evidence")
        if d["model_ref"] != cid or set(d["applies_to"]) - {cid}:
            errors.append("wrong_model")
        elif d["applies_to"] != ([cid] if d["status"] == "propose" and cid else []):
            errors.append("application_scope")
        if d["dependency_ids"] != ([cid] if cid and oid else []):
            errors.append("dependency_mismatch")
        if oid and cid not in sales_ok:
            errors.append("dependency_unconfirmed")
        if d["conflict_ids"] or d["counter_evidence_ids"]:
            errors.append("conflicting_evidence")
        if (
            (d["uncertainties"] and d["status"] == "propose")
            or not d["reason_codes"]
            or not d["summary"].strip()
        ):
            errors.append("incomplete_support")
        if d["configuration"] == "option":
            errors.append("option_unverified")
        if o:
            if not checks[oid]:
                errors.append("normalization_mismatch")
            if o["l2"]["status"] not in ("normalized", "preserved") or o["l1"].get("uncertain"):
                errors.append("quality")
            if {"existing_hold", "conflict"} & set(o["l4_reasons"]):
                errors.append("protected_hold")
        if kind == "supplier":
            src = o["l1"]["source"]
            if (
                d["role"] != o["l2"].get("role")
                or src["context"].get("scope_ref") != engine.scope.listing_id
                or len(c.sales) != 1
                or src.get("holds")
                or not any(
                    r["status"] == "linked"
                    and r["to_ref"] == src["context"]["context_id"]
                    and set(r["evidence_refs"]) == {e["evidence_id"] for e in src["evidence"]}
                    for r in engine.relations.values()
                )
                or any(
                    engine.relations[rid]["status"] == "held"
                    for e in src["evidence"]
                    for rid in engine.links.get(e["evidence_id"], ())
                )
            ):
                errors.append("supplier_scope")
        else:
            if not guard:
                errors.append("missing_guard")
            elif guard.status == "held":
                errors.extend(guard.reason_codes)
            if d["role"] != "product" and d["status"] == "propose":
                errors.append("non_product_role")
            if kind == "spec_assignment":
                if not o["product_spec"] or not isinstance(o["l1"].get("raw_value"), str):
                    errors.append("missing_product_spec")
                if guard:
                    raw = json.loads(guard.decision_result)["raw"]
                    if any(
                        raw.get(k) != o["l1"].get(f)
                        for k, f in (
                            ("value", "raw_value"),
                            ("name", "raw_name"),
                            ("unit", "unit"),
                            ("condition", "condition"),
                        )
                    ):
                        errors.append("scope_value_mismatch")
            elif cid:
                if cid not in c.prompt["evidence"] or not isinstance(
                    engine.raw(c.sales[cid].code), str
                ):
                    errors.append("invalid_model_ref")
                for mid, model in observations.items():
                    if model["kind"] == "model" and cid in {
                        e["evidence_id"] for e in model["l1"]["source"].get("evidence", [])
                    }:
                        if not checks[mid] or model["l2"]["status"] not in (
                            "preserved",
                            "normalized",
                        ):
                            errors.append("model_normalization")
                        if {"existing_hold", "conflict"} & set(model["l4_reasons"]):
                            errors.append("protected_hold")
        status = "held"
        if guard and guard.status == "excluded" and not guard.inherited_hold_refs:
            status = "excluded"
            errors.extend(guard.reason_codes)
        elif not errors and d["status"] == "propose":
            status = "confirmed"
            if not oid:
                sales_ok.add(cid)
        elif d["status"] != "propose":
            errors.append("model_" + d["status"])
        result = dict(
            task,
            status=status,
            reasons=list(dict.fromkeys(errors)),
            guard=guard_record(guard),
            proposal=d,
            normalized=checks.get(oid),
        )
        results.append(result)
        if kind == "spec_assignment" and status != "excluded":
            groups[cid, o["l2"]["name"]].append(result)
    # Phase 6 keys specifications by name even when conditions differ.
    for group in groups.values():
        if len(group) > 1:
            for r in group:
                r["status"] = "held"
                r["reasons"].append("duplicate_or_conflicting_spec")
    return dict(
        decisions=results,
        counts=dict(Counter(r["status"] for r in results)),
        normalization=checks,
        input_revision=engine.scope.revision,
    )


def phase6(c, result, run=None, graph_version_tag=None, sources=None):
    """sources maps verified content hashes to external capture metadata."""
    if "error" in result:
        return None
    confirmed = [r for r in result["decisions"] if r["status"] == "confirmed"]
    if not confirmed or not run or not sources:
        return None
    require(result["input_revision"] == c.engine.scope.revision, "foreign result")
    src = c.packet["source"]
    observations = {o["observation_id"]: o for o in c.packet["observations"]}
    items = {}
    for r in confirmed:
        kind, cid, oid = key(r)
        require(not r["reasons"], "unresolved decision")
        if kind == "sale":
            e = c.engine.ev[cid]
            raw = e["raw_value"]
            locator = dict(document=e["document_id"], locator=e["locator"], evidence=cid)
            h, oid = src["sha256"], "l1:" + cid
            if "support" in r:
                locator["support"] = r["support"]
            item = dict(
                item_ref=r.get("decision_id", r["guard"]["id"]),
                decision="confirmed",
                raw_model_name=raw,
                evidence_ref=oid,
                evidence=[],
                specs=[],
                suppliers=[],
            )
            if r.get("raw_item_name"):
                item["raw_item_name"] = r["raw_item_name"]
            items[cid] = item
        else:
            item = items[cid]
            o = observations[oid]
            raw = o["l1"]["raw_value"]
            locator = o["l1"]["source"]
            if "support" in r:
                locator = dict(locator, support=r["support"])
            h = locator.get("hash", src["sha256"])
            if kind == "spec_assignment":
                if not graph_version_tag:
                    return None
                item["specs"].append(
                    dict(
                        decision="confirmed",
                        observation_id=oid,
                        evidence_ref=oid,
                        product_spec=o["product_spec"],
                    )
                )
            else:
                item["suppliers"].append(
                    dict(
                        decision="confirmed",
                        raw_vendor_name=raw,
                        role_code=o["l2"]["role"],
                        evidence_ref=oid,
                    )
                )
        meta = sources.get(h, {})
        if not meta.get("s3_uri") or not meta.get("captured_at"):
            return None
        item["evidence"].append(
            dict(
                ref=oid,
                observation_id=oid,
                locator=pack(locator),
                excerpt=raw,
                s3_uri=meta["s3_uri"],
                captured_at=meta["captured_at"],
            )
        )
    packet = dict(
        schema_version="phase6-l4-1.0",
        run=run,
        graph_version_tag=graph_version_tag,
        source={k: src[k] for k in ("mall", "listing_id", "url", "revision", "sha256")},
        validation=dict(status="validated", unresolved_holds=[], unresolved_conflicts=[]),
        items=list(items.values()),
    )
    preflight([packet])
    return packet


def preflight(rows, manifest=None):
    """Exercise real parse, inputHash, validate and manifest checks without executing SQL."""
    data = "".join(pack(r) + "\n" for r in rows)
    js = """
    import {inputHash,load} from './db_loader/load.mjs'
    import {readFileSync} from 'node:fs'
    const {data,manifest} = JSON.parse(readFileSync(0,'utf8'))
    const hash = inputHash(data)
    const run = JSON.parse(data.split('\\n')[0]).run
    const stop = {transaction(){return {validated:true, input_sha256:hash}}}
    console.log(JSON.stringify(await load(stop,data,manifest ?? {manifest_uri:run.manifest_uri,input_sha256:hash})))
    """
    out = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        cwd=PROJECT,
        input=pack(dict(data=data, manifest=manifest)).encode(),
        capture_output=True,
    )
    require(out.returncode == 0, "Phase 6 rejected")
    return json.loads(out.stdout)
