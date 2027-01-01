"""검수한 그래프·스키마·정의 벡터를 배포 대상 업체와 한 목록으로 발행한다."""

import hashlib
import json
import math
import shutil
import tarfile
from array import array
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from bundle.delta import _check_files, _rows, _snapshot, write_vendor_delta
from bundle.manifest import build_payload, last_version, sign
from bundle.publish import CONTRACT, _baseline, _retry_requests, _verified
from bundle.run import MANIFEST_KEY, BundleError, _store, write_vendor_tar
from bundle.tables import load_tables
from common.clients import advisory_lock

# 512 MiB 수신기에서 1,024차원 벡터를 읽을 때의 버퍼 크기를 줄인다.
GROUP = 1024
VECTOR_SCHEMA = pa.schema([("term_id", pa.string()), ("vector", pa.list_(pa.float32()))])


@dataclass(frozen=True)
class GraphFile:
    """복원 검수한 덤프 또는 변경문과 적용 후 통계. 원천 그래프를 생성하지 않는다."""

    path: Path
    sha256: str
    version: int
    delta: bool
    labels: tuple[str, ...]
    relationships: tuple[str, ...]
    nodes: int
    edges: int


def _require(ok, reason):
    if not ok:
        raise BundleError(reason)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _vendor_refs(base, tables, root):
    terms = {}
    schema_ids = set()
    with tarfile.open(base, "r:") as tar:
        _check_files(tar, tables)
        for t in tables:
            if t.name not in {"expression", "graph_schema_version"}:
                continue
            with _snapshot(tar, t, root / "sorted.parquet") as parquet:
                for (key,), row in _rows(parquet, t):
                    if t.name == "expression":
                        _require(
                            str(UUID(key)) == key.lower() and key.lower() not in terms,
                            "업체 표현 키 오류",
                        )
                        terms[key.lower()] = row["definition"]
                    else:
                        schema_ids.add(key)
    _require(terms and schema_ids, "공개 표현 또는 스키마 판본 없음")
    return terms, schema_ids


def _validated_vectors(terms, rows, dimension):
    _require(type(dimension) is int and 0 < dimension <= 2**31 - 1 and terms, "임베딩 크기 오류")
    count = 0
    prev = ""
    for term, definition, vector in rows:
        _require(
            term in terms
            and term > prev
            and definition == terms[term]
            and isinstance(definition, str)
            and definition.strip(),
            "표현·정의 또는 키 순서 불일치",
        )
        _require(len(vector) == dimension, "벡터 차원 불일치")
        for value in vector:
            _require(
                not isinstance(value, bool)
                and math.isfinite(value)
                and abs(value) <= 3.4028234663852886e38,
                "float32 범위 오류",
            )
        prev = term
        count += 1
        yield term, vector
    _require(count == len(terms), "정의 벡터 누락")


def write_embeddings(path, terms, rows, dimension):
    """UUID 오름차순의 (term_id, 정의, 벡터) 입력. 정의 원문은 쓰지 않는다."""
    ids = []
    values = array("f")
    with pq.ParquetWriter(path, VECTOR_SCHEMA, compression="zstd", use_dictionary=False) as writer:

        def flush():
            vectors = pa.ListArray.from_arrays(
                pa.array(range(0, len(values) + 1, dimension), type=pa.int32()),
                pa.Array.from_buffers(pa.float32(), len(values), [None, pa.py_buffer(values)]),
            )
            writer.write_batch(pa.record_batch([pa.array(ids), vectors], schema=VECTOR_SCHEMA))

        for term, vector in _validated_vectors(terms, rows, dimension):
            values.extend(vector)
            ids.append(term)
            if len(ids) == GROUP:
                flush()
                ids, values = [], array("f")
        if ids:
            flush()


def _schemas(documents, ids, root, files, previous=None):
    before = {}
    if previous is not None:
        before = {item["spec_type"]: item for item in previous}
        _require(len(before) == len(previous), "이전 배포 목록의 규격 종류 중복")
    found = {}
    arrays = ("nodes", "relations", "properties", "units")
    for doc in documents:
        name = doc["specType"]
        version = doc["graphSchemaVersionId"]
        _require(
            isinstance(name, str)
            and name.strip()
            and "/" not in name
            and "\\" not in name
            and name not in found,
            "규격 종류 오류",
        )
        _require(type(version) is int and version in ids, "미공개 스키마 판본")
        _require(
            set(doc) == {"specType", "graphSchemaVersionId", *arrays}
            and all(isinstance(doc[k], list) for k in arrays),
            "스키마 형식 오류",
        )
        path = root / f"schema-{len(found)}.json"
        path.write_text(
            json.dumps(
                doc, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ),
            encoding="utf-8",
        )
        digest = _digest(path)
        prior = before.get(name)
        legacy_key = f"schema/{name}.json"
        key = legacy_key
        # 검수 단계에는 이전 목록이 없으므로 발행 키를 정하지 않는다.
        if previous is not None:
            versioned_key = f"schema/{name}/{digest}.json"
            if prior and prior["sha256"] == digest:
                _require(prior["key"] in (legacy_key, versioned_key), "이전 규격 파일 경로 오류")
                key = prior["key"]
            else:
                key = versioned_key
            if key == versioned_key:
                _require(name not in (".", ".."), "규격 종류 오류")
        found[name] = {"spec_type": name, "key": key, "sha256": digest}
        files[key] = path
    _require(found, "스키마 누락")
    _require(before.keys() <= found.keys(), "기존 스키마 제거 불가")
    return [found[k] for k in sorted(found)]


def _validate_graph_metadata(source):
    v = source.version
    _require(type(v) is int and 0 < v < 2**63 and type(source.delta) is bool, "그래프 판본 오류")
    _require(
        all(type(n) is int and 0 <= n < 2**63 for n in (source.nodes, source.edges)),
        "그래프 건수 오류",
    )
    _require(
        all(
            isinstance(s, str) and s.strip() and "," not in s
            for s in (*source.labels, *source.relationships)
        ),
        "그래프 이름 오류",
    )


def _graph(source, old, root, files, check_graph, vendor_sha256):
    _validate_graph_metadata(source)
    v = source.version
    last = last_version(old) if old else 0
    _require(v == last or v == last + 1, "그래프 판본 공백 또는 역행")
    key = f"graph/delta-v{v}.cypher" if source.delta else f"graph/base-v{v}.dump"
    path = root / key.split("/")[1]
    shutil.copyfile(source.path, path)
    sha = _digest(path)
    _require(path.stat().st_size and sha == source.sha256, "그래프 원본 손상")
    entry = {
        "version": v,
        "key": key,
        "sha256": sha,
        "node_count": source.nodes,
        "relationship_count": source.edges,
    }
    labels, types = set(source.labels), set(source.relationships)
    if source.delta:
        _require(old and old["full"]["version"] < v, "그래프 기준 덤프 누락")
        labels.update(old["full"]["labels"])
        types.update(old["full"]["relationship_types"])
        full = dict(old["full"])
        deltas = old["deltas"][: v - old["full"]["version"] - 1] + [entry]
    else:
        full, deltas = entry, []
    full.update(labels=sorted(labels), relationship_types=sorted(types))
    graph = {"full": full, "deltas": deltas}
    _require(v != last or graph == old, "같은 그래프 판본의 내용 불일치")
    _require(check_graph(path, graph, vendor_sha256) is True, "그래프 검수 실패")
    if old and not source.delta and not old["deltas"] and old["full"]["sha256"] == sha:
        same_dump = full | {"key": old["full"]["key"], "version": last}
        _require(same_dump == old["full"], "같은 그래프 덤프의 검수 정보 불일치")
        return old
    files[key] = path
    return graph


def _previous(payload):
    datasets = payload["datasets"]
    graph = datasets.get("graph")
    emb = datasets.get("term_embedding")
    if not graph and not emb and not payload["schemas"]:
        return []
    _require(graph and emb and payload["schemas"] and emb["deltas"] == [], "이전 추천 자료 불완전")
    first = graph["full"]["version"]
    chain = [graph["full"], *graph["deltas"]]
    for i, entry in enumerate(chain):
        v = first + i
        key = f"graph/delta-v{v}.cypher" if i else f"graph/base-v{v}.dump"
        _require(
            type(entry["version"]) is int
            and entry["version"] == v
            and v > 0
            and entry["key"] == key,
            "이전 그래프 판본 오류",
        )
    _require(
        emb["full"]["key"] == f"term_embedding/full-v{emb['full']['version']}.parquet",
        "이전 임베딩 경로 오류",
    )
    return [*chain, emb["full"], *payload["schemas"]]


def _check_objects(s3, bucket, entries):
    for item in entries:
        h = hashlib.sha256()
        with closing(s3.get_object(Bucket=bucket, Key=item["key"])["Body"]) as body:
            while block := body.read(1024 * 1024):
                h.update(block)
        _require(h.hexdigest() == item["sha256"], "배포 파일 해시 불일치")


def publish_assets(
    conn,
    s3,
    kms,
    *,
    bucket,
    key_id,
    vendor_version,
    vendor_sha256,
    previous_contract,
    graph,
    check_graph,
    schemas,
    vectors,
    model_id,
    dimension,
    embedding_version,
    initial=False,
):
    """검증된 입력 한 묶음을 한 번만 소비한다. AWS 클라이언트 자체 재시도는 끈다."""
    _require(type(vendor_version) is int and vendor_version > 0, "업체 판본 오류")
    _require(
        isinstance(model_id, str)
        and model_id.strip()
        and type(embedding_version) is int
        and 0 < embedding_version < 2**63,
        "임베딩 설정 오류",
    )
    _require(previous_contract == CONTRACT and type(initial) is bool, "업체 배포 계약 불일치")
    with advisory_lock(conn, "bundle"), TemporaryDirectory() as directory:
        root = Path(directory)

        def read():
            try:
                answer = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
            except s3.exceptions.NoSuchKey:
                if initial and vendor_version == 1:
                    return None, None, {"bundle_version": 0, "schemas": [], "datasets": {}}
                raise
            with closing(answer["Body"]) as body:
                raw = body.read()
            return raw, answer["ETag"], _verified(raw, kms, key_id)

        raw, etag, payload = _retry_requests(read)
        old = _previous(payload)
        datasets = payload["datasets"]
        prior = datasets.get("vendor")
        tables = load_tables()
        files = {}
        current, digest = write_vendor_tar(conn, tables, root)
        _require(digest == vendor_sha256, "검수한 업체 스냅샷과 다름")
        terms, ids = _vendor_refs(current, tables, root)
        definitions_changed = False
        vendor_files = []
        if raw is None:
            entry = {"version": 1, "key": "vendor/full-v1.tar", "sha256": digest}
            vendor = {"full": entry, "deltas": []}
            files[entry["key"]] = current
            vendor_files.append(entry)
        else:
            base, version = _retry_requests(lambda: _baseline(s3, bucket, prior, tables, root))
            change = write_vendor_delta(
                base,
                current,
                tables,
                root,
                previous_contract=previous_contract,
                current_contract=CONTRACT,
                version=version,
            )
            vendor = prior
            if change:
                path, sha = change
                entry = {"version": version, "key": f"vendor/{path.name}", "sha256": sha}
                vendor = prior | {"deltas": [*prior["deltas"], entry]}
                files[entry["key"]] = path
                vendor_files.append(entry)
                if datasets.get("term_embedding"):
                    definitions_changed = _vendor_refs(base, tables, root)[0] != terms
        _require(last_version(vendor) == vendor_version, "업체 판본 불일치")
        docs = _schemas(schemas, ids, root, files, payload["schemas"])
        new_graph = _graph(graph, datasets.get("graph"), root, files, check_graph, digest)
        path = root / "emb.parquet"
        write_embeddings(path, terms, vectors, dimension)
        key = f"term_embedding/full-v{embedding_version}.parquet"
        files[key] = path
        emb = {
            "model_id": model_id,
            "dimension": dimension,
            "deltas": [],
            "full": {"key": key, "version": embedding_version, "sha256": _digest(path)},
        }
        before = datasets.get("term_embedding")
        _require(
            emb == before or embedding_version == (last_version(before) + 1 if before else 1),
            "임베딩 판본 불일치",
        )
        # 정의는 벡터 파일에 없으므로 두 업체 판본에서 직접 비교한다.
        if definitions_changed:
            _require(embedding_version == last_version(before) + 1, "정의 변경 시 새 임베딩 필요")
        elif (
            before
            and before["model_id"] == model_id
            and before["dimension"] == dimension
            and before["full"]["sha256"] == emb["full"]["sha256"]
        ):
            emb = before
        after = datasets | {"vendor": vendor, "graph": new_graph, "term_embedding": emb}
        if after == datasets and docs == payload["schemas"]:
            _retry_requests(lambda: _check_objects(s3, bucket, old))
            return None
        _require(not initial or raw is None, "최초 발행 대상에 이미 목록이 있음")
        number = payload["bundle_version"] + 1
        updated = build_payload(
            bundle_version=number, created_at=datetime.now(UTC), schemas=docs, datasets=after
        )
        signed = _retry_requests(lambda: sign(kms, key_id, updated))
        entries = vendor_files + _previous({"schemas": docs, "datasets": after})
        existing = {e["key"] for e in old}
        # 이전 파일도 누락·손상 검사를 마쳐야 신규 파일을 쓸 수 있다.
        _retry_requests(lambda: _check_objects(s3, bucket, old))
        additions = [e for e in entries if e["key"] not in existing]

        def commit():
            latest, tag, _ = read()
            if latest == signed:
                _check_objects(s3, bucket, entries)
                return number
            _require(latest == raw and tag == etag, "발행 중 목록 변경")
            for e in additions:
                _store(s3, bucket, e["key"], files[e["key"]], e["sha256"])
            _check_objects(s3, bucket, additions)
            s3.put_object(
                Bucket=bucket,
                Key=MANIFEST_KEY,
                Body=signed,
                ContentType="application/json",
                **({"IfMatch": etag} if etag else {"IfNoneMatch": "*"}),
            )
            return number

        return _retry_requests(commit)
