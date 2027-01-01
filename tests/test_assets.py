import hashlib
import json
from dataclasses import replace
from functools import partial
from itertools import cycle
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock
from uuid import UUID

import boto3
import pyarrow.parquet as pq
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
from moto import mock_aws

from bundle import publish
from bundle import run as writer
from bundle.assets import GraphFile, publish_assets
from bundle.manifest import ManifestError, read_payload, sign
from bundle.publish import publish_delta
from bundle.run import MANIFEST_KEY, BundleError, publish_vendor, write_vendor_tar
from bundle.tables import load_tables
from common.clients import LockedError, advisory_lock, connect_db
from common.retry import retry

BUCKET = "local-bundle"
TERM = "00000000-0000-4000-8000-000000000001"
MODEL = "synthetic"
SCHEMA = dict(
    specType="bolt", graphSchemaVersionId=7, nodes=[], relations=[], properties=[], units=[]
)


def schema_key(doc):
    body = json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return f"schema/{doc['specType']}/{hashlib.sha256(body).hexdigest()}.json"


SCHEMA_KEY = schema_key(SCHEMA)


class LocalKey:
    algorithm = ec.ECDSA(utils.Prehashed(hashes.SHA256()))

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())

    def sign(self, *, KeyId, Message, MessageType, SigningAlgorithm):
        assert (MessageType, SigningAlgorithm) == ("DIGEST", "ECDSA_SHA_256")
        return dict(KeyId=KeyId, Signature=self.key.sign(Message, self.algorithm))

    def verify(self, *, KeyId, Message, Signature, **kwargs):
        self.key.public_key().verify(Signature, Message, self.algorithm)
        return dict(KeyId=KeyId, SignatureValid=True)


def database(definition, label="term"):
    conn = MagicMock()
    data = {
        "graph_schema_version": [(7, "v7")],
        "expression": [(TERM, 1, label, "A", None, definition)],
    }
    conn.cursor.return_value.__enter__.return_value.fetchmany.side_effect = cycle(
        [rows for t in load_tables() for rows in ([data[t.name], []] if t.name in data else [[]])]
    )
    return conn


def read(s3, key=MANIFEST_KEY):
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def graph(path, version=1):
    return GraphFile(
        path,
        hashlib.sha256(path.read_bytes()).hexdigest(),
        version,
        version > 1,
        ("Part",) if version == 1 else ("Spec",),
        () if version < 3 else ("HAS_SPEC",),
        min(version, 2),
        int(version >= 3),
    )


def target_hash(definition, label="term"):
    with TemporaryDirectory() as directory:
        return write_vendor_tar(database(definition, label), load_tables(), Path(directory))[1]


def setup(s3, kms, path):
    s3.create_bucket(Bucket=BUCKET)
    opts = dict(bucket=BUCKET, key_id="local")
    assert publish_vendor(database("old"), s3, kms, tables=load_tables(), **opts) == 1
    assert (
        publish_delta(
            database("new"), s3, kms, tables=load_tables(), previous_contract="v6.0", **opts
        )
        == 2
    )
    return partial(
        publish_assets,
        database("new"),
        s3,
        kms,
        **opts,
        vendor_version=2,
        vendor_sha256=target_hash("new"),
        previous_contract="v6.0",
        graph=graph(path),
        check_graph=lambda *_: True,
        schemas=[SCHEMA],
        model_id=MODEL,
        dimension=2,
        embedding_version=1,
        vectors=[(TERM, "new", [1.0, 0.0])],
    )


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "retry", partial(retry, sleep=lambda d: None))
    path = tmp_path / "graph"
    path.write_bytes(b"synthetic dump")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        run = setup(s3, LocalKey(), path)
        yield run, s3, path


def test_chain(job, tmp_path):
    run, s3, path = job
    vendor = read_payload(read(s3))["datasets"]["vendor"]
    assert run() == 3
    before = read(s3)
    assert run() is None
    assert read(s3) == before
    path.write_bytes(b"MERGE (n:Spec);")
    assert run(graph=graph(path, 2)) == 4
    assert run(graph=graph(path, 2)) is None
    assert run(graph=graph(path, 2), embedding_version=2, vectors=[(TERM, "new", [0.0, 1.0])]) == 5
    p = read_payload(read(s3))
    assert p["datasets"]["vendor"] == vendor
    g = p["datasets"]["graph"]
    assert g["full"]["labels"] == ["Part", "Spec"]
    assert [d["version"] for d in g["deltas"]] == [2]
    emb = p["datasets"]["term_embedding"]
    assert emb["deltas"] == []
    parquet = tmp_path / "embedding.parquet"
    parquet.write_bytes(read(s3, emb["full"]["key"]))
    assert pq.ParquetFile(parquet).read().to_pylist() == [dict(term_id=TERM, vector=[0.0, 1.0])]


def test_inputs_fail_before_write(job, monkeypatch):
    run, s3, path = job
    before = read(s3)
    write = MagicMock()
    monkeypatch.setattr(s3, "put_object", write)
    for change in [
        dict(vendor_version=1),
        dict(graph=graph(path, 2)),
        dict(embedding_version=2),
        dict(schemas=[]),
        dict(schemas=[SCHEMA, SCHEMA]),
        dict(schemas=[dict(SCHEMA, graphSchemaVersionId=99)]),
        dict(schemas=[dict(SCHEMA, nodes=None)]),
        dict(schemas=[dict(SCHEMA, specType="../bolt")]),
        dict(schemas=[dict(SCHEMA, specType="..")]),
        dict(check_graph=lambda *_: False),
        dict(graph=replace(graph(path), sha256="0" * 64)),
        dict(vectors=[]),
        dict(vectors=run.keywords["vectors"] * 2),
        dict(vectors=[(TERM, "old", [1, 0])]),
        dict(vectors=[(TERM, "new", [1, float("inf")])]),
        dict(dimension=3),
        dict(model_id=""),
    ]:
        with pytest.raises(BundleError):
            run(**change)
    write.assert_not_called()
    assert read(s3) == before


def test_immutable_history(job):
    run, s3, path = job
    assert run() == 3
    before = read(s3)
    for change in [
        dict(schemas=[dict(SCHEMA, specType="nut")]),
        dict(graph=graph(path, 3)),
        dict(model_id="other"),
    ]:
        with pytest.raises(BundleError):
            run(**change)
    s3.put_object(Bucket=BUCKET, Key="graph/base-v1.dump", Body=b"bad")
    with pytest.raises(BundleError):
        run()
    assert read(s3) == before


def test_versioned_schema_keeps_legacy_keys_and_can_restore_previous_content(job):
    run, s3, _ = job
    assert run() == 3
    legacy_key = "schema/bolt.json"
    original = read(s3, SCHEMA_KEY)
    s3.put_object(Bucket=BUCKET, Key=legacy_key, Body=original)
    payload = read_payload(read(s3))
    payload["schemas"][0]["key"] = legacy_key
    legacy_manifest = sign(run.args[2], "local", json.dumps(payload).encode())
    s3.put_object(Bucket=BUCKET, Key=MANIFEST_KEY, Body=legacy_manifest)

    assert run() is None
    assert read(s3) == legacy_manifest
    other = dict(SCHEMA, specType="nut")
    assert run(schemas=[SCHEMA, other]) == 4
    assert [entry["key"] for entry in read_payload(read(s3))["schemas"]] == [
        legacy_key,
        schema_key(other),
    ]

    updated = dict(SCHEMA, units=["mm"])
    before = read(s3)
    s3.put_object(Bucket=BUCKET, Key=schema_key(updated), Body=b"wrong bytes")
    with pytest.raises(BundleError):
        run(schemas=[updated, other])
    assert read(s3) == before and read(s3, legacy_key) == original
    s3.delete_object(Bucket=BUCKET, Key=schema_key(updated))

    assert run(schemas=[updated, other]) == 5
    assert [entry["key"] for entry in read_payload(read(s3))["schemas"]] == [
        schema_key(updated),
        schema_key(other),
    ]
    assert run(schemas=[updated, other]) is None
    assert run(schemas=[SCHEMA, other]) == 6
    assert read_payload(read(s3))["schemas"][0]["key"] == SCHEMA_KEY
    assert read(s3, legacy_key) == read(s3, SCHEMA_KEY) == original
    assert json.loads(read(s3, schema_key(updated))) == updated


@pytest.mark.parametrize("key", ["vendor/full-v1.tar", "vendor/delta-v2.tar", MANIFEST_KEY])
def test_missing_or_broken(job, key):
    run, s3, _ = job
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"broken")
    before = read(s3)
    with pytest.raises((BundleError, ManifestError)):
        run()
    assert read(s3) == before
    s3.delete_object(Bucket=BUCKET, Key=key)
    with pytest.raises(BundleError):
        run()
    assert s3.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 2


@pytest.mark.parametrize("key", [SCHEMA_KEY, MANIFEST_KEY])
def test_recovers_after_failure(job, key, monkeypatch):
    run, s3, _ = job
    before = read(s3)
    put = s3.put_object
    writes = []

    def fail(**kw):
        writes.append(kw["Key"])
        if kw["Key"] == key:
            raise TimeoutError
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", fail)
    with pytest.raises(TimeoutError):
        run()
    assert writes.count(key) == 4 and writes.count("graph/base-v1.dump") == 1
    assert read(s3) == before
    monkeypatch.setattr(s3, "put_object", put)
    assert run() == 3
    assert run() is None


def test_unlisted_conflict(job):
    run, s3, _ = job
    before = read(s3)
    key = SCHEMA_KEY
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"other")
    with pytest.raises(BundleError):
        run()
    assert read(s3, key) == b"other" and read(s3) == before


def test_manifest_ack_lost(job, monkeypatch):
    run, s3, _ = job
    put = s3.put_object

    def lose(**kw):
        result = put(**kw)
        if kw["Key"] == MANIFEST_KEY:
            raise TimeoutError
        return result

    monkeypatch.setattr(s3, "put_object", lose)
    assert run() == 3
    assert run() is None


def test_race(job, monkeypatch):
    run, s3, _ = job
    put = s3.put_object

    def race(**kw):
        if kw["Key"] == MANIFEST_KEY:
            put(Bucket=BUCKET, Key=MANIFEST_KEY, Body=b"other")
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", race)
    with pytest.raises(BundleError):
        run()
    assert read(s3) == b"other"


def test_broken_prior_graph_and_missing_object(job):
    run, s3, path = job
    assert run() == 3
    path.write_bytes(b"MERGE (s:Spec);")
    assert run(graph=graph(path, 2)) == 4
    good = read(s3)
    payload = read_payload(good)
    payload["datasets"]["graph"]["deltas"][0]["version"] = 3
    broken = sign(run.args[2], "local", json.dumps(payload).encode())
    s3.put_object(Bucket=BUCKET, Key=MANIFEST_KEY, Body=broken)
    with pytest.raises(BundleError, match="이전 그래프"):
        run(graph=graph(path, 2))
    assert read(s3) == broken
    s3.put_object(Bucket=BUCKET, Key=MANIFEST_KEY, Body=good)
    s3.delete_object(Bucket=BUCKET, Key=SCHEMA_KEY)
    with pytest.raises(BundleError):
        run(graph=graph(path, 2))
    assert read(s3) == good


def test_repeated_row_groups(tmp_path):
    from bundle.assets import GROUP, write_embeddings

    ids = {str(UUID(int=i)): "def" for i in range(1, GROUP + 2)}
    path = tmp_path / "groups.parquet"
    write_embeddings(path, ids, ((k, "def", [0.5]) for k in ids), 1)
    with pq.ParquetFile(path) as parquet:
        assert parquet.metadata.num_row_groups == 2
        assert parquet.metadata.row_group(0).num_rows == GROUP
        assert parquet.metadata.row_group(1).num_rows == 1
        assert parquet.read().column("term_id").to_pylist() == list(ids)


def test_no_version_only_republish(job, monkeypatch):
    run, s3, _ = job
    assert run() == 3
    before = read(s3)
    next_dump = replace(run.keywords["graph"], version=2)
    with monkeypatch.context() as patch:
        put = MagicMock(wraps=s3.put_object)
        patch.setattr(s3, "put_object", put)
        assert run(graph=next_dump) is None
        assert run(embedding_version=2) is None
        assert run(graph=next_dump, embedding_version=2) is None
        with pytest.raises(BundleError):
            run(graph=replace(next_dump, nodes=99))
        put.assert_not_called()
    assert read(s3) == before
    assert run(graph=next_dump, embedding_version=2, model_id="changed") == 4
    p = read_payload(read(s3))
    assert p["datasets"]["graph"] == read_payload(before)["datasets"]["graph"]
    assert p["datasets"]["term_embedding"]["full"]["version"] == 2


def update(run, definition="updated", label="term"):
    return partial(
        publish_assets,
        database(definition, label),
        *run.args[1:],
        **(
            run.keywords
            | dict(
                vendor_version=3,
                vendor_sha256=target_hash(definition, label),
                vectors=[(TERM, definition, [1.0, 0.0])],
            )
        ),
    )


def test_definition_change_requires_full_even_for_equal_vectors(job, monkeypatch):
    run, s3, _ = job
    assert run() == 3
    before = read(s3)
    change = update(run)
    with pytest.raises(BundleError, match="정의 변경"):
        change()
    assert read(s3) == before
    calls = []
    put = s3.put_object

    def observe(**kw):
        assert read(s3) == before
        calls.append(kw["Key"])
        if kw["Key"] == MANIFEST_KEY:
            assert kw["IfMatch"] == s3.head_object(Bucket=BUCKET, Key=MANIFEST_KEY)["ETag"]
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", observe)
    assert change(embedding_version=2) == 4
    assert change(embedding_version=2) is None
    assert calls == ["vendor/delta-v3.tar", "term_embedding/full-v2.parquet", MANIFEST_KEY]
    data = read_payload(read(s3))["datasets"]
    assert data["term_embedding"]["full"]["version"] == 2
    assert data["vendor"]["deltas"][-1]["version"] == 3
    assert data["graph"] == read_payload(before)["datasets"]["graph"]


def test_vendor_change_reuses_unchanged_assets(job, monkeypatch):
    run, s3, _ = job
    assert run() == 3
    change = update(run, "new", "renamed")
    guard = MagicMock(return_value=True)
    put = MagicMock(wraps=s3.put_object)
    monkeypatch.setattr(s3, "put_object", put)
    assert change(check_graph=guard) == 4
    assert guard.call_args.args[2] == change.keywords["vendor_sha256"]
    assert change() is None
    assert [c.kwargs["Key"] for c in put.call_args_list] == ["vendor/delta-v3.tar", MANIFEST_KEY]


def test_no_stale_snapshot_or_vendor_only_bypass(job, monkeypatch):
    run, s3, _ = job
    assert run() == 3
    before = read(s3)
    write = MagicMock(wraps=s3.put_object)
    monkeypatch.setattr(s3, "put_object", write)
    change = update(run)
    for bad in [
        dict(vendor_sha256=run.keywords["vendor_sha256"]),
        dict(vendor_version=2),
        dict(previous_contract="v5.6"),
        dict(vectors=run.keywords["vectors"]),
        dict(check_graph=lambda *_: False),
    ]:
        with pytest.raises(BundleError):
            change(embedding_version=2, **bad)
    for fn, kwargs in [(publish_vendor, {}), (publish_delta, dict(previous_contract="v6.0"))]:
        with pytest.raises(BundleError, match="함께 발행"):
            fn(*change.args, bucket=BUCKET, key_id="local", tables=load_tables(), **kwargs)
    write.assert_not_called()
    assert read(s3) == before


@pytest.mark.parametrize("conflict", [False, True])
def test_combined_failure_and_retry(job, monkeypatch, conflict):
    run, s3, path = job
    assert run() == 3
    previous = read(s3)
    path.write_bytes(b"MERGE (s:Spec);")
    change = partial(update(run), graph=graph(path, 2), embedding_version=2)
    put = s3.put_object
    key = "vendor/delta-v3.tar"

    def fail(**kw):
        if kw["Key"] == "term_embedding/full-v2.parquet":
            raise TimeoutError
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", fail)
    with pytest.raises(TimeoutError):
        change()
    assert read(s3) == previous and read(s3, key)
    spy = MagicMock(wraps=put)
    monkeypatch.setattr(s3, "put_object", spy)
    if conflict:
        put(Bucket=BUCKET, Key=key, Body=b"other")
        with pytest.raises(BundleError):
            change()
        assert read(s3, key) == b"other" and read(s3) == previous
        spy.assert_not_called()
    else:
        assert change() == 4
        assert change() is None
        assert [c.kwargs["Key"] for c in spy.call_args_list] == [
            "term_embedding/full-v2.parquet",
            MANIFEST_KEY,
        ]


@pytest.mark.parametrize("race", [False, True])
def test_combined_first_publication(job, monkeypatch, race):
    run, s3, _ = job
    bucket = "empty-bundle"
    s3.create_bucket(Bucket=bucket)
    first = partial(run, bucket=bucket, vendor_version=1, initial=True)
    with pytest.raises(BundleError):
        first(initial=False)
    put = s3.put_object
    calls = []

    def observe(**kw):
        calls.append(kw["Key"])
        with pytest.raises(s3.exceptions.NoSuchKey):
            s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
        if kw["Key"] == MANIFEST_KEY:
            assert kw["IfNoneMatch"] == "*"
            if race:
                put(Bucket=bucket, Key=MANIFEST_KEY, Body=b"other")
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", observe)
    if race:
        with pytest.raises(BundleError):
            first()
        assert s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)["Body"].read() == b"other"
    else:
        assert first() == 1
        assert first() is None
    assert calls == [
        "vendor/full-v1.tar",
        "graph/base-v1.dump",
        "term_embedding/full-v1.parquet",
        SCHEMA_KEY,
        MANIFEST_KEY,
    ]


@pytest.mark.services
def test_combined_and_separate_writers_share_real_lock(database, job):
    run, s3, _ = job
    before = read(s3)
    with (
        connect_db(database, autocommit=True) as conn,
        connect_db(database, autocommit=True) as other,
    ):
        with advisory_lock(conn, "bundle"):
            with pytest.raises(LockedError):
                publish_assets(other, *run.args[1:], **run.keywords)
            with pytest.raises(LockedError):
                publish_delta(
                    other,
                    *run.args[1:],
                    bucket=BUCKET,
                    key_id="local",
                    tables=load_tables(),
                    previous_contract="v6.0",
                )
    assert read(s3) == before


def test_multipart_retry_and_no_overwrite(job, tmp_path, monkeypatch):
    _, s3, _ = job
    monkeypatch.setattr(writer, "PART_SIZE", 5 * 1024 * 1024)
    path = tmp_path / "large.tar"
    path.write_bytes(b"x" * (writer.PART_SIZE + 1))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    key = "vendor/full-v3.tar"
    complete = s3.complete_multipart_upload

    def fail(**kwargs):
        assert kwargs["IfNoneMatch"] == "*"
        assert len(kwargs["MultipartUpload"]["Parts"]) == 2
        raise TimeoutError

    monkeypatch.setattr(s3, "complete_multipart_upload", fail)
    with pytest.raises(TimeoutError):
        writer._store(s3, BUCKET, key, path, sha)
    assert not s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads")
    monkeypatch.setattr(s3, "complete_multipart_upload", complete)
    writer._store(s3, BUCKET, key, path, sha)
    assert read(s3, key) == path.read_bytes()
    monkeypatch.setattr(s3, "create_multipart_upload", MagicMock())
    writer._store(s3, BUCKET, key, path, sha)
    with pytest.raises(BundleError):
        writer._store(s3, BUCKET, key, path, "0" * 64)
    s3.create_multipart_upload.assert_not_called()
