import hashlib
import json
from functools import partial
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws
from test_assets import BUCKET, MODEL, SCHEMA, TERM, LocalKey, database, read, target_hash

from bundle import assets_cli, publish
from bundle.manifest import read_payload
from bundle.run import MANIFEST_KEY
from common import cli
from common.retry import retry


def digest(data):
    return hashlib.sha256(data).hexdigest()


def prepare(root, version=1):
    definition = f"private-definition-{version}"
    graph = b"synthetic dump" if version == 1 else b"MERGE (s:Spec);"
    (root / ("graph.dump" if version == 1 else "graph.cypher")).write_bytes(graph)
    row = dict(term_id=TERM, definition=definition, vector=[0.125, 0.875])
    vectors = json.dumps(row).encode() + b"\n"
    (root / "vectors.jsonl").write_bytes(vectors)
    return dict(
        vendor_version=version,
        vendor_sha256=target_hash(definition),
        graph=dict(
            sha256=digest(graph),
            version=version,
            delta=version > 1,
            labels=["Part"] if version == 1 else ["Spec"],
            relationships=[],
            nodes=version,
            edges=0,
        ),
        schemas=[SCHEMA],
        model_id=MODEL,
        dimension=2,
        embedding_version=version,
        vectors_sha256=digest(vectors),
    )


@pytest.fixture
def job(tmp_path, env, monkeypatch, capsys):
    env.update(
        BUNDLE_BUCKET=BUCKET,
        SIGNING_KEY_ID="local",
        EMBEDDING_MODEL_ID=MODEL,
        EMBEDDING_DIMENSIONS="2",
    )
    monkeypatch.setattr(cli.os, "environ", env)
    monkeypatch.setattr(publish, "retry", partial(retry, sleep=lambda _: None))
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        kms = LocalKey()

        def client(_, service, *, max_retries):
            assert max_retries == 0
            return {"s3": s3, "kms": kms}[service]

        monkeypatch.setattr(assets_cli, "aws_client", client)

        def run(doc, version=1, *, expected=None, contract="v6.0", prefix=None):
            raw = json.dumps(doc).encode()
            if prefix is None:
                (tmp_path / "review.json").write_bytes(raw)
                source = ["--review-dir", str(tmp_path)]
            else:
                source = ["--review-s3-prefix", prefix]
            conn = MagicMock()
            conn.return_value.__enter__.return_value = database(f"private-definition-{version}")
            monkeypatch.setattr(assets_cli, "connect_db", conn)
            mode = ["--initial"] if version == 1 else ["--previous-contract", contract]
            result = cli.main(
                [
                    "bundle-assets",
                    *source,
                    "--review-sha256",
                    expected if expected is not None else digest(raw),
                    *mode,
                ]
            )
            logs = capsys.readouterr().out
            assert all(
                secret not in logs
                for secret in (
                    "private-definition",
                    "0.875",
                    "private-bad-input",
                    str(tmp_path.name),
                )
            )
            assert json.loads(logs.splitlines()[-1])["ok"] == (result == 0)
            return result

        yield run, s3, kms


def test_publish_and_retry(job, tmp_path, monkeypatch):
    run, s3, _ = job
    first = prepare(tmp_path)
    assert run(first) == 0
    before = read(s3)
    assert run(first) == 0 and read(s3) == before
    next_doc = prepare(tmp_path, 2)
    assert run(next_doc, 2, contract="v5.6") == 1
    put = s3.put_object
    writes = []

    def fail(**kw):
        writes.append(kw["Key"])
        if kw["Key"] == MANIFEST_KEY:
            raise TimeoutError
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", fail)
    assert run(next_doc, 2) == 1
    assert read(s3) == before and writes.count(MANIFEST_KEY) == 4
    spy = MagicMock(wraps=put)
    monkeypatch.setattr(s3, "put_object", spy)
    assert run(next_doc, 2) == 0
    data = read_payload(read(s3))
    assert data["bundle_version"] == 2
    for name in ("vendor", "graph"):
        assert data["datasets"][name]["deltas"][-1]["version"] == 2
    assert data["datasets"]["term_embedding"]["full"]["version"] == 2
    assert run(next_doc, 2) == 0
    assert [c.kwargs["Key"] for c in spy.call_args_list] == [MANIFEST_KEY]


def test_bad_input_never_signs_or_writes(job, tmp_path, monkeypatch):
    run, s3, kms = job
    doc = prepare(tmp_path)
    put = MagicMock(wraps=s3.put_object)
    sign = MagicMock(wraps=kms.sign)
    monkeypatch.setattr(s3, "put_object", put)
    monkeypatch.setattr(kms, "sign", sign)
    assert run(doc, expected="0" * 64) == 1
    for change in (
        dict(vendor_version=2),
        dict(vendor_sha256="0" * 64),
        dict(model_id="wrong"),
        dict(dimension=3),
        dict(schemas=[]),
        dict(vectors_sha256="0" * 64),
        dict(graph=doc["graph"] | dict(labels="Part")),
        dict(extra=True),
    ):
        assert run(doc | change) == 1
    path = tmp_path / "vectors.jsonl"
    path.write_bytes(b'{"term_id":"private-bad-input","term_id":"x"}')
    assert run(doc) == 1
    path.unlink()
    assert run(doc) == 1
    doc = prepare(tmp_path)
    (tmp_path / "graph.dump").write_bytes(b"wrong")
    assert run(doc) == 1
    (tmp_path / "graph.dump").unlink()
    assert run(doc) == 1
    sign.assert_not_called()
    put.assert_not_called()


PREFIX = "private-bad-input/v1"


def upload(s3, directory, doc):
    graph = "graph.cypher" if doc["graph"]["delta"] else "graph.dump"
    for name in ["review.json", graph, "vectors.jsonl"]:
        body = (
            json.dumps(doc).encode() if name == "review.json" else (directory / name).read_bytes()
        )
        s3.put_object(Bucket="raw", Key=f"{PREFIX}/{name}", Body=body)


@pytest.fixture
def downloads(job, tmp_path, monkeypatch):
    run, s3, kms = job
    s3.create_bucket(Bucket="raw")
    scratch = tmp_path / "downloads"
    scratch.mkdir()
    monkeypatch.setattr(assets_cli, "TemporaryDirectory", partial(TemporaryDirectory, dir=scratch))

    def receive(doc, version=1, *, prefix=PREFIX, **kwargs):
        result = run(doc, version, prefix=prefix, **kwargs)
        assert not list(scratch.iterdir())
        return result

    return receive, s3, kms


def test_s3_publish_and_replay(downloads, tmp_path, monkeypatch):
    receive, s3, kms = downloads
    get = MagicMock(wraps=s3.get_object)
    put = MagicMock(wraps=s3.put_object)
    sign = MagicMock(wraps=kms.sign)
    monkeypatch.setattr(s3, "get_object", get)
    monkeypatch.setattr(kms, "sign", sign)
    for version, graph in [(1, "graph.dump"), (2, "graph.cypher")]:
        doc = prepare(tmp_path, version)
        upload(s3, tmp_path, doc)
        get.reset_mock()
        assert receive(doc, version, prefix=PREFIX + "/") == 0
        assert [c.kwargs["Key"] for c in get.call_args_list if c.kwargs["Bucket"] == "raw"] == [
            f"{PREFIX}/{name}" for name in ("review.json", graph, "vectors.jsonl")
        ]
        before = read(s3)
        assert read_payload(before)["bundle_version"] == version
        with monkeypatch.context() as patch:
            patch.setattr(s3, "put_object", put)
            assert receive(doc, version) == 0
            put.assert_not_called()
        assert read(s3) == before and sign.call_count == version


def test_s3_failures_preserve_manifest(downloads, tmp_path, monkeypatch):
    receive, s3, kms = downloads
    first = prepare(tmp_path)
    upload(s3, tmp_path, first)
    assert receive(first) == 0
    before = read(s3)
    doc = prepare(tmp_path, 2)
    upload(s3, tmp_path, doc)
    get = s3.get_object
    calls = []

    def fetch(**kw):
        if kw["Bucket"] != "raw":
            return get(**kw)
        name = kw["Key"].split("/")[-1]
        calls.append(name)
        if name == missing:
            raise s3.exceptions.NoSuchKey({}, "GetObject")
        if name == broken:
            return {"Body": BytesIO(b"corrupt")}
        if name == interrupted:
            return {"Body": partial_body}
        return get(**kw)

    partial_body = MagicMock()
    partial_body.read.side_effect = [b"partial", TimeoutError("private-bad-input")]
    with monkeypatch.context() as patch:
        sign = MagicMock()
        put = MagicMock()
        patch.setattr(kms, "sign", sign)
        patch.setattr(s3, "put_object", put)
        patch.setattr(s3, "get_object", fetch)
        missing = broken = interrupted = None
        assert receive(doc, 2, expected="0" * 64) == 1
        assert calls == ["review.json"]
        for name in ("review.json", "graph.cypher", "vectors.jsonl"):
            missing, broken = name, None
            assert receive(doc, 2) == 1
            missing, broken = None, name
            assert receive(doc, 2) == 1
        broken, interrupted = None, "vectors.jsonl"
        assert receive(doc, 2) == 1
        partial_body.close.assert_called_once()
        sign.assert_not_called()
        put.assert_not_called()
        assert read(s3) == before
    assert receive(doc, 2) == 0
    assert read_payload(read(s3))["bundle_version"] == 2


def test_s3_prefix_and_source_exclusion(downloads, tmp_path, monkeypatch):
    receive, s3, _ = downloads
    get = MagicMock()
    monkeypatch.setattr(s3, "get_object", get)
    doc = prepare(tmp_path)
    for prefix in ("", "/raw", "s3://elsewhere/folder", "folder/../other", "a//b", "./a", "a\\b"):
        assert receive(doc, prefix=prefix) == 1
    get.assert_not_called()
    for options in ([], ["--review-dir", str(tmp_path), "--review-s3-prefix", PREFIX]):
        with pytest.raises(SystemExit) as error:
            cli.main(["bundle-assets", "--initial", "--review-sha256", "0" * 64, *options])
        assert error.value.code == 2


def test_s3_vector_rejection_closes_file_before_cleanup(downloads, tmp_path, monkeypatch):
    receive, s3, kms = downloads
    doc = prepare(tmp_path)
    path = tmp_path / "vectors.jsonl"
    row = json.loads(path.read_bytes())
    row["vector"] = [1.0]
    path.write_bytes(json.dumps(row).encode())
    doc["vectors_sha256"] = digest(path.read_bytes())
    upload(s3, tmp_path, doc)
    sign = MagicMock()
    put = MagicMock()
    monkeypatch.setattr(kms, "sign", sign)
    monkeypatch.setattr(s3, "put_object", put)
    assert receive(doc) == 1
    sign.assert_not_called()
    put.assert_not_called()
