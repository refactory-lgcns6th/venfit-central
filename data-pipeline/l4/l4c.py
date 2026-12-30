"""One structured review. Rebuild supplemental observations from the bound L1 before validation."""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from l2.attribution import assign, body_row
from l2.engine import _body, _visible, identity, pack
from l2.records import require

from . import l4b, llm
from .pipeline import _validate, key


def _archive():
    path = Path(__file__).resolve().parents[1] / "validation/l4c/l4c_results.json"
    return json.loads(path.read_text("utf8"))["samples"]


def features(root, title, subject_path):
    """Offline L4-C fixture replay only. Never discover new candidates here."""
    for sample in _archive().values():
        ev = sample["input"]["evidence"]
        for o in sample["observations"]:
            f = o["l1"]
            src = f["source"]
            if "title_id" not in src or title != ev[src["title_id"]]["raw"]:
                continue
            if ev["description"]["raw"][0]["xpath"] != subject_path:
                continue
            nodes = root.getroottree().xpath(src["xpath"])
            if len(nodes) == 1 and _visible(nodes[0]) == src["excerpt"]:
                yield src["xpath"], src["excerpt"], f["raw_name"], f["raw_value"], o["kind"]


def _prepare(c):
    scoped = l4b.prepare_review(c)
    s = c.packet["source"]
    old = _archive()[s["listing"]]
    require(
        sha256(pack(c.packet).encode()).hexdigest() == old["packet_sha256"], "changed L4-C input"
    )
    p = scoped.prompt = old["input"]
    scoped.packet = dict(c.packet, observations=old["observations"])
    guards = {}
    extra = [o for o in old["observations"] if o["observation_id"].startswith("desc:")]
    if not extra:
        return scoped, guards
    (cid,) = c.sales
    (parent,) = c.engine.run(list(c.sales.values())).decisions
    require(parent.status == "confirmed", "unverified sale")
    guards[cid, None] = parent
    ev = p["evidence"]
    proof = ev["description"]["raw"][0]
    ref = c.engine.refs[proof["evidence_id"]]
    require(ref in parent.evidence_refs, "foreign description")
    root = _body(c.engine.raw(ref))
    saved = {r["observation_id"]: r["guard"] for r in old["result"]["decisions"]}
    for o in extra:
        oid, f = o["observation_id"], o["l1"]
        src = f["source"]
        require(
            src["listing"] == s["listing"]
            and src["version"] == s["revision"]
            and src["evidence_id"] == ref.key
            and src["model_ref"] == cid,
            "foreign observation",
        )
        if "table" in src:
            (guard,) = assign(c.engine, parent, [body_row(ref, src["table"], src["row"])])
        else:
            title = c.engine.raw(c.engine.refs[src["title_id"]])
            require(
                (src["xpath"], src["excerpt"], f["raw_name"], f["raw_value"], o["kind"])
                in features(root, title, proof["xpath"]),
                "changed archive location",
            )
            # Rehydrate the recorded guard for regression, never issue a new L2 decision.
            g = saved[oid]
            guard = SimpleNamespace(
                status=g["status"],
                decision_id=g["id"],
                reason_codes=g["reasons"],
                evidence_refs=[c.engine.refs[k] for k in g["evidence"]],
                conflict_refs=g["conflicts"],
                inherited_hold_refs=g["holds"],
                dependency_refs=[SimpleNamespace(key=k) for k in g["dependencies"]],
                decision_result=pack(dict(raw=dict(name=f["raw_name"], value=f["raw_value"]))),
            )
        guards[cid, oid] = guard
    return scoped, guards


def prepare(c):
    return _prepare(c)[0]


def assess(c, prompt, response):
    scoped, guards = _prepare(c)
    p = scoped.prompt
    require(pack(prompt) == pack(p), "changed citation or scope")
    if not llm.L4C_VALIDATOR.is_valid(response):
        return {"error": "schema"}
    if Counter(map(key, response["decisions"])) != Counter(map(key, p["tasks"])):
        return {"error": "target_mismatch"}
    answers = {key(d): dict(d) for d in response["decisions"]}
    quotes = {k: d.pop("source_quote") for k, d in answers.items()}
    base = l4b.prepare_review(c).prompt
    prior = l4b.assess(c, base, pack(dict(decisions=[answers[key(t)] for t in base["tasks"]])))
    if "error" in prior:
        return prior
    obs = {o["observation_id"]: o for o in scoped.packet["observations"]}
    if len(guards) > 1:
        checked = _validate(scoped, answers, obs, guards)
        prior["normalization"] = checked["normalization"]
        for r in checked["decisions"]:
            if not r["observation_id"] or (r["candidate_id"], r["observation_id"]) not in guards:
                continue
            g = r["guard"]
            r.update(
                type="B", original=dict(status=r["status"], reasons=list(r["reasons"])), resolved=[]
            )
            if (
                g["holds"]
                or g["conflicts"]
                or set(r["reasons"])
                & {
                    "duplicate_or_conflicting_spec",
                    "inherited_hold",
                    "protected_hold",
                    "conflicting_evidence",
                }
            ):
                r["type"] = "A"
            prior["decisions"].append(r)
    parent = None
    for r in prior["decisions"]:
        kind, cid, oid = key(r)
        d = r["proposal"]
        reasons = r["reasons"]
        r["source_quote"] = quotes[key(r)]
        r["decision_id"] = "l4c:" + identity(prior["input_revision"], key(r), d, r["source_quote"])
        if oid and parent:
            r["parent_id"] = parent["decision_id"]
            if parent["status"] != "confirmed" and "dependency_unconfirmed" not in reasons:
                reasons.append("dependency_unconfirmed")
            if parent["type"] == "A":
                r["type"] = "A"
        if oid and obs[oid]["l2"]["status"] == "missing":
            r["type"] = "A"
        if d["status"] == "propose":
            expected = (
                obs[oid]["l1"].get("raw_value") if oid else p["evidence"].get(cid, {}).get("raw")
            )
            refs = r.get("cite_if_supported", [])
            if (
                not expected
                or r["source_quote"] != expected
                or not refs
                or Counter(d["evidence_ids"]) != Counter(refs)
                or d["qualifier_refs"]
            ):
                reasons.append("unverified_source")
                r["type"] = "A"
            if kind == "spec_assignment" and d["suggested_spec_name"] not in (
                None,
                obs[oid]["l2"]["name"],
            ):
                reasons.append("unverified_label")
            if not all(code.strip() for code in d["reason_codes"]):
                reasons.append("incomplete_support")
        if r["type"] == "A" or (reasons and r["status"] == "confirmed"):
            r["status"] = "held"
            r.pop("support", None)
        if r["status"] == "confirmed":
            r["support"] = {
                k: (p["evidence"][k] if k in p["evidence"] else p["observations"][k]) for k in refs
            }
        if kind == "sale":
            parent = r
    require(
        Counter(map(key, prior["decisions"])) == Counter(map(key, p["tasks"])), "decision coverage"
    )
    prior["counts"] = dict(Counter(r["status"] for r in prior["decisions"]))
    return prior
