"""Import explicitly selected legacy survey units into a separate SQLite database."""

import csv
import gzip
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
LEDGERS = Path(
    "C:/Users/user/Documents/ChatGPT/venfit 데이터 수집기/outputs/병행_매체문맥_전수재조사"
)
L0 = Path("D:/venfit_data/integrated_data")
PHASE1 = PROJECT / "outputs/phase1.sqlite"
CLASSIFICATION = PROJECT / "outputs/phase1b/reuse_classification.jsonl.gz"

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_observations(
 id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL, kind TEXT NOT NULL, page INTEGER NOT NULL,
 frames TEXT NOT NULL, analysis_version TEXT NOT NULL, uid TEXT, path TEXT, state TEXT,
 coordinate TEXT, observation TEXT, classification TEXT,
 UNIQUE(sha256,kind,page,frames,analysis_version));
CREATE TABLE IF NOT EXISTS media_references(
 id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL, ref TEXT NOT NULL, listing TEXT,
 media_sha256 TEXT, parent_sha256 TEXT, link_state TEXT, candidates TEXT,
 original TEXT, supplement TEXT, classification TEXT, UNIQUE(snapshot,ref));
CREATE TABLE IF NOT EXISTS media_reference_units(
 reference_id INTEGER REFERENCES media_references(id) NOT NULL,
 observation_id INTEGER REFERENCES media_observations(id) NOT NULL,
 PRIMARY KEY(reference_id,observation_id));
"""


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def selected(path, ids):
    # The verified gzip ledgers put the unit/ref ID before the large OCR payload.
    wanted = {key.encode() for key in ids}
    pattern = re.compile(rb'"(?:id|uid|ref)"\s*:\s*"([UF]\d+)"')
    with gzip.open(path, "rb") as stream:
        for line in stream:
            match = pattern.search(line, 0, 200)
            if match and match[1] in wanted:
                yield json.loads(line)


def require(ok, identity):
    if not ok:
        raise ValueError(f"대장 불일치 또는 누락: {identity}")


def unique(rows, field):
    result = {}
    for row in rows:
        key = row[field]
        require(key not in result, key)
        result[key] = row
    return result


def read_sample(uids, root=LEDGERS, classification=CLASSIFICATION):
    uids = set(uids)
    require(uids and all(re.fullmatch(r"U\d+", uid) for uid in uids), "uid")

    def ledger(name, keys=uids):
        return selected(root / (name + ".jsonl.gz"), keys)

    units = unique(ledger("대장/조사단위"), "id")
    reads = unique(ledger("대장/판독과영역"), "uid")
    edges = unique(ledger("대장/상품별쪽연결"), "uid")
    require(units.keys() == reads.keys() == uids, uids - (units.keys() & reads.keys()))
    tables = unique(ledger("대장/표와셀"), "id")
    scopes = unique(ledger("대장/적용범위후보"), "table")
    require(tables.keys() == scopes.keys(), "표와 적용범위")
    grouped = {uid: [] for uid in units}
    for tid, table in tables.items():
        scope = scopes[tid]
        require((table["uid"], table["frame"]) == (scope["uid"], scope["frame"]), tid)
        grouped[table["uid"]].append(dict(table=table, scope=scope))

    # Start from references, so a missing page edge cannot silently drop a reference.
    hashes = {u["hash"] for u in units.values()}
    media_keys = {h.encode() for h in hashes}
    media_field = re.compile(rb'"SHA256"\s*:\s*"([a-f0-9]{64})"')
    with gzip.open(root / "상품별참조.jsonl.gz", "rb") as stream:
        refs = unique(
            (
                json.loads(line)
                for line in stream
                if (match := media_field.search(line)) and match[1] in media_keys
            ),
            "ref",
        )
    supplements = unique(ledger("원문위치보완", refs), "ref")
    classes = {}
    for row in selected(classification, uids | refs.keys()):
        if row["kind"] in ("unit", "reference"):
            key = row["uid"] if row["kind"] == "unit" else row["ref"]
            require(key not in classes and row["sha256"] in hashes, key)
            classes[key] = row
    require(classes.keys() == uids | refs.keys(), "Phase 1-B")

    manifest = json.loads((root / "03_전달파일_해시.json").read_bytes())["files"]
    snapshot = manifest["상품별참조.jsonl.gz"]["sha256"]
    # Use the declared analysis snapshot when historical engine/model versions are unknown.
    sources = {
        n: manifest["대장/" + n + ".jsonl.gz"]["sha256"]
        for n in ("조사단위", "판독과영역", "표와셀", "적용범위후보")
    }
    version = "legacy-v1:" + hashlib.sha256(encode(sources).encode()).hexdigest()
    observations = {}
    for uid, unit in units.items():
        h, page = unit["hash"], unit["page"]
        pdf = unit["kind"] == "PDF"
        require(re.fullmatch("[a-f0-9]{64}", h) and unit["kind"] in ("PDF", "IMG"), uid)
        require((isinstance(page, int) and page >= 1) if pdf else page is None, uid)
        reading, grade = reads[uid], classes[uid]
        require((grade["sha256"], grade["page"], grade["survey"]) == (h, page, unit["state"]), uid)
        require(len(grouped[uid]) == unit["table_count"] and reading["size"] == unit["size"], uid)
        require(unit["coordinate"] == ("pt" if pdf else "px"), uid)
        require((reading.get("pdf") or {}).get("visible_offset") == unit["coordinate_shift"], uid)
        for item in [reading] + [pair["table"] for pair in grouped[uid]]:
            require(
                (item["hash"], item["page"], item["unit"]) == (h, page, unit["coordinate"]), uid
            )
        if uid in edges:
            edge = edges[uid]
            require((edge["hash"], edge["page"]) == (h, page), uid)
            require(
                len(set(edge["refs"])) == len(edge["refs"]) and set(edge["refs"]) <= refs.keys(),
                uid,
            )
            require(all(refs[r]["raw"]["SHA256"] == h for r in edge["refs"]), uid)
            require({refs[r]["product"] for r in edge["refs"]} == set(edge["products"]), uid)
        metadata = {
            k: v
            for k, v in unit.items()
            if k not in ("previous_representative", "product_count", "ref_count", "shop")
        }
        observations[uid] = dict(
            unit=metadata,
            reading=reading,
            tables=grouped[uid],
            page_link_issue=None if uid in edges else "상품별쪽연결 행 없음",
        )
    return dict(
        snapshot=snapshot,
        version=version,
        observations=observations,
        edges=edges,
        refs=refs,
        supplements=supplements,
        classes=classes,
    )


def store_row(db, table, key, values):
    # Key and column names come only from the two local call sites.
    where = " AND ".join(f"{k}=?" for k in key)
    old = db.execute(
        f"SELECT id,{','.join(values)} FROM {table} WHERE {where}", tuple(key.values())
    ).fetchone()
    if old:
        if tuple(old)[1:] != tuple(values.values()):
            raise ValueError(f"기존 키의 내용 충돌: {key}")
        return old[0]
    row = key | values
    return db.execute(
        f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
        tuple(row.values()),
    ).lastrowid


def store_sample(db, sample, phase1=PHASE1, l0=L0):
    """Write only to an empty or dedicated media database. Return inserted row count."""
    allowed = {"media_observations", "media_references", "media_reference_units"}
    if db.in_transaction or any(
        r[0] not in allowed for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ):
        raise ValueError("전용 매체 DB 필요")
    observations = sample["observations"]
    hashes = {o["unit"]["hash"] for o in observations.values()}
    with (l0 / "objects.csv").open(encoding="utf-8-sig", newline="") as stream:
        objects = unique((r for r in csv.DictReader(stream) if r["SHA256"] in hashes), "SHA256")
    require(objects.keys() == hashes, "L0 objects")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    before = db.total_changes
    ids = {}
    with closing(sqlite3.connect(phase1.resolve().as_uri() + "?mode=ro", uri=True)) as versions, db:
        versions.row_factory = sqlite3.Row
        versions.execute("BEGIN")
        for uid, observation in observations.items():
            unit = observation["unit"]
            h = unit["hash"]
            path = objects[h]["경로"]
            require(path == unit["path"] and (l0 / path).is_file(), uid)
            # One legacy unit covers the entire frame set. Page 0 is image-only.
            count = unit["geometry"]["frame_count"]
            frames = encode(list(range(1, count + 1))) if count else "unknown"
            key = dict(
                sha256=h,
                kind=unit["kind"],
                page=unit["page"] or 0,
                frames=frames,
                analysis_version=sample["version"],
            )
            ids[uid] = store_row(
                db,
                "media_observations",
                key,
                dict(
                    uid=uid,
                    path=path,
                    state=unit["state"],
                    coordinate=unit["coordinate"],
                    observation=encode(observation),
                    classification=encode(sample["classes"][uid]),
                ),
            )

        for ref, item in sample["refs"].items():
            raw, listing = item["raw"], item["product"]
            parent = raw.get("상위 해시") if item["parent_status"] == "기록" else None
            grade = sample["classes"][ref]
            supplement = sample["supplements"].get(ref)
            require(grade["prior_link"] and listing == raw["상품"] == grade["product"], ref)
            require(
                (grade["url"], grade["seq"], grade["source"])
                == (raw["URL"], raw.get("순번", ""), raw["출처"]),
                ref,
            )
            require(grade["sha256"] == raw["SHA256"] and grade["parent_sha256"] == parent, ref)
            require(supplement is None or supplement["product"] == listing, ref)
            candidates = [
                dict(r)
                for r in versions.execute(
                    """
                SELECT listing,sha256,url,path,revision AS document_revision,
                       json_extract(l2,'$.input_ref.revision') AS input_revision
                FROM versions WHERE listing=? AND sha256=? ORDER BY url""",
                    (listing, parent),
                )
            ]
            state = (
                "상위 미기록"
                if not parent
                else "판본 없음"
                if not candidates
                else "단일 후보"
                if len(candidates) == 1
                else "복수 후보"
            )
            rid = store_row(
                db,
                "media_references",
                dict(snapshot=sample["snapshot"], ref=ref),
                dict(
                    listing=listing,
                    media_sha256=raw["SHA256"],
                    parent_sha256=parent,
                    link_state=state,
                    candidates=encode(candidates),
                    original=encode(item),
                    supplement=encode(supplement),
                    classification=encode(grade),
                ),
            )
            for uid, edge in sample["edges"].items():
                if ref in edge["refs"]:
                    db.execute(
                        "INSERT INTO media_reference_units VALUES (?,?) ON CONFLICT DO NOTHING",
                        (rid, ids[uid]),
                    )
    return db.total_changes - before
