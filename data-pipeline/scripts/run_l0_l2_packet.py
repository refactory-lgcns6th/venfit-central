"""Build a read-only, listing-scoped L0/L1/L2 handoff. No sales decisions."""

import argparse
import gzip
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from l2.normalization.normalize import VERSION, body_field, media_field, normalize
from media_l1.import_existing import CLASSIFICATION, L0, LEDGERS, PHASE1, encode, read_sample
from scripts.run_batch import (
    DETAIL_KINDS,
    detail_refs,
    digest,
    documents,
    index,
    load_mapping,
    originals,
    parse_l1,
    require,
)

BASE = Path(__file__).resolve().parents[1]


def body(version, mode, root, manifest):
    key, h, url = (version[k] for k in ("listing", "sha256", "url"))
    mall, number = key.split(":", 1)
    mall = mall.lower()
    products, links, files = manifest
    require(key in products and files[h]["경로"] == version["path"], "L0 index mismatch")
    ref = next(
        (
            r
            for r in links[key]
            if r["SHA256"] == h
            and r["URL"] == url
            and r["분류"] not in DETAIL_KINDS
            and r.get("상태") in (None, "", "확보")
        ),
        None,
    )
    require(
        ref and (not ref.get("통합경로") or ref["통합경로"] == version["path"]),
        "L0 reference mismatch",
    )
    reader = "GobizKOREA:" + number if mall == "gobizkorea" else key
    args = root, {reader: [ref]}, files, reader
    saved = json.loads(version["l1"]) if "l1" in version.keys() and version["l1"] else None
    pinned = {
        d["document_id"]: d["url"]
        for d in (saved or {}).get("documents", [])
        if d["document_id"].startswith("detail-frame-")
    }
    details = detail_refs(
        ref, (r for r in links[key] if pinned.get("detail-frame-" + r["SHA256"]) == r["URL"]), files
    )
    if mode == "stored" and not pinned:
        require(len(list(originals(*args))) == 1, "missing original")
    else:
        docs = list(documents(*args, mall, details=details))
        require(docs, "no documents")
        revision = digest(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode())
        require(revision == version["revision"], "document revision mismatch")
    if mode == "stored":
        row = saved
    else:
        path = BASE / "mappings" / (mall + ".yaml")
        # A frozen packet must replay its original evidence IDs and scope hash.
        if mall == "komachine":
            mapping_version = (
                version["mapping_version"]
                if "mapping_version" in version.keys()
                else (saved or {}).get("source", {}).get("mapping_version")
            )
            if mapping_version == "1.0":
                path = BASE / "mappings/archive/komachine_1.0.yaml"
        mapping = load_mapping(path, strict=True)
        row = parse_l1(mapping, docs, listing_id=key, strict=True)
    require(
        row["listing"]["listing_id"] == key and str(row["listing"]["source_listing_key"]) == number,
        "L1 identity mismatch",
    )
    return row


def media_inputs(versions, classification, ledgers, root):
    # The handoff DB has an empty media_refs table. Keep even unacquired Phase 1-B records.
    candidates = defaultdict(list)
    for v in versions:
        candidates[v["listing"], v["sha256"]].append([v["url"], v["revision"]])
    listings = {v["listing"] for v in versions}
    links = defaultdict(list)
    wanted = set()
    with gzip.open(classification, "rt", encoding="utf-8-sig") as stream:
        for line in stream:
            r = json.loads(line)
            if r["kind"] != "reference" or r["product"] not in listings:
                continue
            key, parent, h = r["product"], r["parent_sha256"], r["sha256"]
            choices = candidates.get((key, parent), [])
            if not h:
                state = "unavailable"
            elif not r["ref"] or not r["prior_link"]:
                state = "not_surveyed"
            elif r["parent_status"] != "기록" or not r["parent_verified"]:
                state = "unverified_parent"
            elif len(choices) != 1:
                state = "multiple_versions" if choices else "no_version"
            else:
                state = "pending"
                wanted.add(h)
            link = {
                k: r[k]
                for k in (
                    "record",
                    "ref",
                    "sha256",
                    "parent_sha256",
                    "parent_status",
                    "url",
                    "status",
                    "classification",
                    "reasons",
                    "location",
                )
            }
            links[key].append(dict(link, candidates=choices, state=state, uids=[]))
    if not wanted:
        return links, None
    units = defaultdict(list)
    with gzip.open(classification, "rt", encoding="utf-8-sig") as stream:
        for line in stream:
            r = json.loads(line)
            if r["kind"] == "unit" and r["sha256"] in wanted:
                units[r["sha256"]].append(r["uid"])
    ids = {uid for group in units.values() for uid in group}
    try:
        sample = read_sample(ids, ledgers, classification) if ids else None
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        for records in links.values():
            for link in records:
                if link["state"] == "pending":
                    link.update(state="media_error", error=repr(exc))
        return links, None
    failures = {}
    for h, group in units.items():
        try:
            paths = {sample["observations"][uid]["unit"]["path"] for uid in group}
            require(len(paths) == 1, "inconsistent media paths")
            path = (root / next(iter(paths))).resolve()
            require(
                path.is_relative_to(root.resolve()) and digest(path.read_bytes()) == h,
                "media hash mismatch",
            )
        except (OSError, ValueError) as exc:
            failures[h] = str(exc)
    for key, records in links.items():
        for link in records:
            if link["state"] != "pending":
                continue
            h, ref = link["sha256"], link["ref"]
            if h in failures:
                link.update(state="media_error", error=failures[h])
                continue
            if not units[h]:
                link["state"] = "no_unit"
                continue
            original = sample["refs"].get(ref, {})
            raw = original.get("raw", {})
            if (
                original.get("product"),
                original.get("parent_status"),
                raw.get("상위 해시"),
                raw.get("SHA256"),
                raw.get("URL"),
            ) != (key, "기록", link["parent_sha256"], h, link["url"]):
                link["state"] = "reference_mismatch"
                continue
            link["uids"] = sorted(
                u for u in units[h] if ref in sample["edges"].get(u, {}).get("refs", [])
            )
            link["state"] = "linked" if link["uids"] else "no_edge"
            link["missing_edges"] = sorted(set(units[h]) - set(link["uids"]))
    return links, sample


def observation(identity, origin, field):
    result = normalize(field)
    l1 = result.pop("input").copy()
    l1.pop("l4_reasons", None)
    l1.setdefault("uncertain", bool(field.get("error") or field.get("read_state") == "failed"))
    l1.setdefault("read_state", "observed" if "raw_value" in field else "unresolved")
    return dict(
        observation_id=identity,
        origin=origin,
        kind=l1.pop("kind"),
        l1=l1,
        product_spec=result.pop("product_spec"),
        l4_reasons=result.pop("l4_reasons"),
        l2=result,
    )


def cell_pair(table, path):
    # value_paths uses one-based cell numbers. Never distribute headers across models.
    value, _, labels, row_models, col_models, units, conditions, notes, flags = path
    if (
        table["ncol"] != 2
        or table["status"] not in ("복원 성공", "부분 복원")
        or len(labels) != 1
        or row_models
        or col_models
        or "모델 자체 후보" in flags
        or "표제 보류" in flags
    ):
        return None
    cells = table["cells"]
    (label,) = labels
    if not (1 <= value <= len(cells) and 1 <= label <= len(cells)):
        return None
    left, right = cells[label - 1], cells[value - 1]
    if (
        left[0] != right[0]
        or left[1:4] != [1, 1, 1]
        or right[1:4] != [2, 1, 1]
        or not left[5].strip()
        or not right[5].strip()
        or any(len(c[4]) != 4 for c in (left, right))
    ):
        return None
    if table["unit"] == "pt" and (
        "PDF 벡터" not in table["source"] or not all(c[5].strip() for c in cells[:2])
    ):
        return None
    qualified = bool(notes or (set(units + conditions) - {value}))
    return label - 1, value - 1, qualified


def add_media(packet, sample):
    refs = defaultdict(list)
    skipped = packet["processing"]["unprocessed"]
    for link in packet["media_links"]:
        for uid in link["uids"]:
            refs[uid].append(link["ref"])
        if link["state"] != "linked" or link.get("missing_edges"):
            skipped.append(
                dict(
                    record=link["record"],
                    reason=link["state"] if not link["uids"] else "missing_edges",
                )
            )
    for uid in sorted(refs):
        obs = sample["observations"][uid]
        meta = obs["unit"]
        origin = "pdf" if meta["kind"] == "PDF" else "image"
        unit = {
            k: meta[k]
            for k in (
                "hash",
                "kind",
                "page",
                "path",
                "coordinate",
                "coordinate_shift",
                "state",
                "risks",
                "ocr_state",
            )
        }
        unit.update(
            uid=uid, refs=sorted(refs[uid]), classification=sample["classes"][uid]["classification"]
        )
        packet["media_units"].append(unit)

        def emit(identity, field, *, origin=origin, unit=unit):
            field["source"]["refs"] = unit["refs"]
            packet["observations"].append(observation(identity, origin, field))

        if meta["state"] == "실패" or meta["ocr_state"] == "문자 미검출":
            emit(uid, media_field(sample, uid))
            continue
        if not obs["tables"]:
            skipped.append(dict(uid=uid, reason="no_table"))
        for pair in sorted(obs["tables"], key=lambda p: p["table"]["id"]):
            table = pair["table"]
            tid = table["id"]
            paths = pair["scope"].get("value_paths", [])
            if not paths:
                skipped.append(dict(uid=uid, table=tid, reason="no_value_path"))
            counts = Counter(p[0] for p in paths)
            for path in sorted(paths, key=lambda p: p[0]):
                indices = cell_pair(table, path) if counts[path[0]] == 1 else None
                if indices is None:
                    skipped.append(
                        dict(
                            uid=uid,
                            table=tid,
                            frame=table["frame"],
                            path=path,
                            reason="ambiguous_cells",
                        )
                    )
                    continue
                label, value, qualified = indices
                field = media_field(sample, uid, tid, label=label, value=value)
                if qualified:
                    field["qualifiers"] = True
                if path[-1]:
                    field["l4_reasons"].append("application_scope")
                emit(f"{tid}:{value}", field)


def assemble(v, row, mode, links, sample, media_error):
    key = v["listing"]
    mall, number = key.split(":", 1)
    source = {k: v[k] for k in ("listing", "sha256", "url", "path", "revision")}
    source.update(mall=mall, listing_id=number, documents=row["documents"], mapping=row["source"])
    processing = dict(status="complete", errors=[], unprocessed=[])
    observations = []
    held_refs = {
        ref
        for h in row["holds"]
        for k in ("evidence_refs", "conflict_refs")
        for ref in h.get(k, [])
    }
    packet = dict(
        schema_version="phase5a-1.0",
        source=source,
        l1_mode=mode,
        normalization_version=VERSION,
        observations=observations,
        media_links=[],
        media_units=[],
        holds=row["holds"],
        hold_evidence=[e for e in row["evidence"] if e["evidence_id"] in held_refs],
        processing=processing,
    )
    contexts = (
        row["spec_context"]
        + row["party_context"]
        + [c for c in row["product_context"] if c["kind"] in ("model_name", "model_raw")]
    )
    for ctx in contexts:
        field = body_field(row, ctx, version=v["revision"])
        if field.get("error"):
            processing["unprocessed"].append(dict(context=ctx["context_id"], reason=field["error"]))
        observations.append(observation("body:" + ctx["context_id"], "body", field))
    if not contexts:
        processing["unprocessed"].append(dict(reason="no_body_context"))
    if media_error:
        processing["errors"].append(dict(stage="media", error=media_error))
    else:
        for link in sorted(links, key=lambda r: r["record"]):
            if link["candidates"] and [v["url"], v["revision"]] not in link["candidates"]:
                continue
            packet["media_links"].append(link)
            if link.get("error"):
                processing["errors"].append(
                    dict(stage="media", record=link["record"], error=link["error"])
                )
        if sample and packet["media_links"]:
            packet["media_snapshot"] = dict(
                snapshot=sample["snapshot"], analysis_version=sample["version"]
            )
        try:
            add_media(packet, sample)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            processing["errors"].append(dict(stage="media", error=repr(exc)))
    observations.sort(key=lambda o: (o["origin"], o["observation_id"]))
    require(
        len({o["observation_id"] for o in observations}) == len(observations),
        "duplicate observation",
    )
    reasons = {r for o in observations for r in o["l4_reasons"]}
    if row["holds"]:
        reasons.add("existing_hold")
    if any(h.get("conflict_refs") for h in row["holds"]):
        reasons.add("conflict")
    if any(h.get("scope") in ("model_name", "model_raw") for h in row["holds"]):
        reasons.add("model_scope")
    ambiguous = [s["path"] for s in processing["unprocessed"] if s["reason"] == "ambiguous_cells"]
    if ambiguous:
        reasons.add("application_scope")
    if any(p[3] or p[4] or "모델 범위 확인" in p[-1] for p in ambiguous):
        reasons.add("model_scope")
    if any(
        link_row["state"]
        in ("no_version", "multiple_versions", "unverified_parent", "reference_mismatch")
        for link_row in packet["media_links"]
    ):
        reasons.add("media_link")
    packet["l4"] = dict(
        required=bool(reasons),
        reasons=sorted(reasons),
        model_scope_required="model_scope" in reasons,
        application_scope_required=bool(
            reasons & {"model_scope", "condition_scope", "application_scope", "media_link"}
        ),
    )
    if (
        processing["unprocessed"]
        or processing["errors"]
        or any(o["l2"]["status"] in ("invalid", "unreadable") for o in observations)
    ):
        processing["status"] = "partial"
    processing["media_status"] = (
        "error"
        if processing["errors"]
        else "no_reference"
        if not packet["media_links"]
        else "unlinked"
        if not packet["media_units"]
        else "partial"
        if any(
            link_row["state"] != "linked" or link_row["missing_edges"]
            for link_row in packet["media_links"]
        )
        else "linked"
    )
    return packet


def run(
    listings,
    output,
    *,
    root=L0,
    db=PHASE1,
    ledgers=LEDGERS,
    classification=CLASSIFICATION,
    l1_mode="reparse",
):
    require(listings and l1_mode in ("stored", "reparse"), "explicit listing and mode required")
    versions, errors = [], []
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for key in sorted(set(listings)):
            found = list(
                conn.execute(
                    "SELECT listing,sha256,url,path,revision,"
                    "json_extract(l1,'$.source.mapping_version') AS mapping_version,"
                    "l1 FROM versions WHERE listing=? ORDER BY sha256,url",
                    (key,),
                )
            )
            if not found:
                errors.append(dict(listing=key, stage="selection", error="no_version"))
            versions.extend(found)
    manifest = index(root, include_details=True) if versions else None
    links, sample, media_error = {}, None, None
    if versions:
        try:
            links, sample = media_inputs(versions, classification, ledgers, root)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            media_error = repr(exc)
    packets = []
    for v in versions:
        stage = "body"
        try:
            row = body(v, l1_mode, root, manifest)
            stage = "packet"
            packet = assemble(v, row, l1_mode, links.get(v["listing"], []), sample, media_error)
            packets.append(encode(packet))
            errors.extend(
                dict(issue, listing=v["listing"], revision=v["revision"])
                for issue in packet["processing"]["errors"]
            )
        except Exception as exc:
            errors.append(
                dict(
                    listing=v["listing"],
                    revision=v["revision"],
                    sha256=v["sha256"],
                    stage=stage,
                    error=repr(exc),
                )
            )
    data = "".join(line + "\n" for line in packets).encode()
    # Never truncate an existing source, DB or unrelated output.
    if output.exists():
        require(
            output.stat().st_size == len(data) and output.read_bytes() == data,
            "output already exists",
        )
    else:
        with output.open("xb") as stream:
            stream.write(data)
    return dict(versions=len(versions), packets=len(packets), sha256=digest(data), errors=errors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listing", dest="listings", action="append", required=True)
    parser.add_argument("--root", type=Path, default=L0)
    parser.add_argument("--db", type=Path, default=PHASE1)
    parser.add_argument("--ledgers", type=Path, default=LEDGERS)
    parser.add_argument("--classification", type=Path, default=CLASSIFICATION)
    parser.add_argument("--l1-mode", choices=("reparse", "stored"), default="reparse")
    parser.add_argument("--output", type=Path, required=True)
    summary = run(**vars(parser.parse_args()))
    print(encode(summary))
    sys.exit(int(bool(summary["errors"])))
