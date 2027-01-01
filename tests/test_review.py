import hashlib
import json
from contextlib import nullcontext
from functools import cache

import boto3
import pytest
from moto import mock_aws
from test_assets import BUCKET, MODEL, SCHEMA, TERM, LocalKey, database, target_hash

from bundle import preview, review
from common import cli
from common.config import load_settings


def inputs(source, version=1, term=TERM, definition="합성 정의", schema_id=7):
    source.mkdir()
    meta = dict(
        graph=dict(
            version=version, delta=version > 1, labels=["Part"], relationships=[], nodes=1, edges=0
        ),
        schemas=[dict(SCHEMA, graphSchemaVersionId=schema_id)],
        model_id=MODEL,
        dimension=2,
        embedding_version=version,
    )
    (source / "metadata.json").write_bytes(json.dumps(meta).encode())
    (source / ("graph.dump" if version == 1 else "graph.cypher")).write_bytes(
        b"synthetic" if version == 1 else b"MERGE (n:Part)"
    )
    row = dict(term_id=term, definition=definition, vector=[1.0, 0.0])
    (source / "vectors.jsonl").write_bytes(json.dumps(row).encode() + b"\n")
    return meta, row


def arguments(plan, source, output):
    return [
        "bundle-review",
        "--preview",
        str(plan),
        "--input-dir",
        str(source),
        "--output-dir",
        str(output),
    ]


@pytest.fixture
def settings(env, monkeypatch):
    env.update(
        BUNDLE_BUCKET=BUCKET,
        SIGNING_KEY_ID="local",
        EMBEDDING_MODEL_ID=MODEL,
        EMBEDDING_DIMENSIONS="2",
    )
    monkeypatch.setattr(cli.os, "environ", env)
    conn = database("합성 정의")
    monkeypatch.setattr(review, "connect_db", lambda *a, **kw: nullcontext(conn))
    return load_settings(env)


def test_preview_to_package(settings, tmp_path, monkeypatch, capsys):
    source, plan, output = tmp_path / "source", tmp_path / "preview.jsonl", tmp_path / "review"
    meta, _ = inputs(source)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        clients = {"s3": s3, "kms": LocalKey()}
        monkeypatch.setattr(preview, "aws_client", lambda _, name: clients[name])
        monkeypatch.setattr(preview, "connect_db", review.connect_db)
        assert cli.main(["bundle-preview", "--initial"]) == 0
        plan.write_bytes(capsys.readouterr().out.encode())
        assert cli.main(arguments(plan, source, output)) == 0
        assert s3.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-2])
    raw = (output / "review.json").read_bytes()
    assert summary["review_sha256"] == hashlib.sha256(raw).hexdigest()
    assert summary["vectors"] == summary["schemas"] == 1
    assert {p.name for p in output.iterdir()} == {"review.json", "graph.dump", "vectors.jsonl"}
    for name in ("graph.dump", "vectors.jsonl"):
        assert (source / name).read_bytes() == (output / name).read_bytes()
    meta["graph"]["sha256"] = hashlib.sha256((source / "graph.dump").read_bytes()).hexdigest()
    assert json.loads(raw) == dict(
        meta,
        vendor_version=1,
        vendor_sha256=snapshot_hash(),
        vectors_sha256=hashlib.sha256((source / "vectors.jsonl").read_bytes()).hexdigest(),
    )
    assert cli.main(arguments(plan, source, output)) == 1
    assert (output / "review.json").read_bytes() == raw
    again = review.prepare(settings, plan, source, tmp_path / "again")
    assert again["review_sha256"] == summary["review_sha256"]
    with review.connect_db(settings.db) as conn:
        assert conn.read_only is True


@cache
def snapshot_hash():
    return target_hash("합성 정의")


def preview_log(version=1, status="initial"):
    return [
        dict(command="bundle-preview"),
        dict(
            logger="bundle.preview",
            vendor_version=version,
            vendor_sha256=snapshot_hash(),
            status=status,
        ),
        dict(command="bundle-preview", ok=True),
    ]


def write_plan(plan, events):
    plan.write_bytes(b"\n".join(json.dumps(e).encode() for e in events))


@pytest.mark.parametrize("status", ["changed", "unchanged"])
def test_delta_graph(settings, tmp_path, status):
    source, plan, output = tmp_path / "source", tmp_path / "plan", tmp_path / "review"
    inputs(source, 2)
    write_plan(plan, preview_log(2, status))
    result = review.prepare(settings, plan, source, output)
    assert result["vendor_version"] == result["graph_version"] == 2
    assert (output / "graph.cypher").read_bytes() == (source / "graph.cypher").read_bytes()


@pytest.fixture
def candidate(tmp_path):
    source, plan, output = tmp_path / "source", tmp_path / "plan", tmp_path / "review"
    inputs(source)
    write_plan(plan, preview_log())
    return plan, source, output


@pytest.mark.parametrize("spec_type", [".", ".."])
def test_review_can_prepare_an_existing_legacy_schema(settings, candidate, spec_type):
    plan, source, output = candidate
    metadata = source / "metadata.json"
    doc = json.loads(metadata.read_bytes())
    doc["schemas"][0]["specType"] = spec_type
    metadata.write_bytes(json.dumps(doc).encode())

    review.prepare(settings, plan, source, output)
    published = json.loads((output / "review.json").read_bytes())
    assert published["schemas"][0]["specType"] == spec_type


@pytest.mark.parametrize(
    "case", ["stale", "failed", "truncated", "mixed", "wrong_logger", "bad_version"]
)
def test_bad_preview(settings, candidate, case):
    plan, source, output = candidate
    events = preview_log()
    if case == "stale":
        events[1]["vendor_sha256"] = "0" * 64
    elif case == "failed":
        events[-1]["ok"] = False
    elif case == "truncated":
        events.pop()
    elif case == "mixed":
        events *= 2
    elif case == "wrong_logger":
        events[1]["logger"] = "other"
    else:
        events[1]["vendor_version"] = True
    write_plan(plan, events)
    assert cli.main(arguments(plan, source, output)) == 1
    assert not output.exists()


@pytest.mark.parametrize(
    "changes",
    [
        dict(model_id="other"),
        dict(dimension=3),
        dict(embedding_version=2),
        dict(approved=True),
        dict(graph=dict(version=2)),
        dict(graph=dict(labels=["Part", "Part"])),
        dict(schemas=[dict(SCHEMA, graphSchemaVersionId=99)]),
        dict(schemas=[SCHEMA, SCHEMA]),
        dict(schemas=[]),
    ],
)
def test_invalid_metadata(settings, candidate, changes):
    plan, source, output = candidate
    path = source / "metadata.json"
    meta = json.loads(path.read_bytes())
    if "graph" in changes:
        meta["graph"].update(changes["graph"])
    else:
        meta.update(changes)
    path.write_bytes(json.dumps(meta).encode())
    assert cli.main(arguments(plan, source, output)) == 1
    assert not output.exists()


@pytest.mark.parametrize(
    "changes",
    [
        dict(definition="private-value"),
        dict(term_id="other"),
        dict(vector=[0.0]),
        dict(vector=[float("nan"), 0]),
        "missing",
        "duplicate",
        "duplicate_key",
    ],
)
def test_invalid_vectors(settings, candidate, changes, capsys, tmp_path):
    plan, source, output = candidate
    path = source / "vectors.jsonl"
    raw = path.read_bytes()
    if changes == "missing":
        raw = b""
    elif changes == "duplicate":
        raw *= 2
    elif changes == "duplicate_key":
        raw = b'{"vector":[1,0],' + raw[1:]
    else:
        raw = json.dumps(json.loads(raw) | changes).encode()
    path.write_bytes(raw)
    assert cli.main(arguments(plan, source, output)) == 1
    assert set(tmp_path.iterdir()) == {source, plan}
    logs = capsys.readouterr().out
    assert "private-value" not in logs and "review_sha256" not in logs and TERM not in logs


@pytest.mark.parametrize("case", ["missing", "empty", "copy_error"])
def test_incomplete_graph(settings, candidate, monkeypatch, tmp_path, case):
    plan, source, output = candidate
    graph = source / "graph.dump"
    if case == "missing":
        graph.unlink()
    elif case == "empty":
        graph.write_bytes(b"")
    else:

        def fail_copy(src, dest):
            dest.write_bytes(b"partial")
            raise OSError

        monkeypatch.setattr(review.shutil, "copyfile", fail_copy)
    assert cli.main(arguments(plan, source, output)) == 1
    assert set(tmp_path.iterdir()) == {source, plan}
