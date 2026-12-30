import hashlib
import json
from contextlib import nullcontext
from functools import partial
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws
from test_assets import BUCKET, MODEL, LocalKey, database
from test_review import inputs

from bundle import preview, review
from common import cli

PREFIX = "private-job/first"
PLAN = ["bundle-preview", "--initial", "--s3-prefix", PREFIX + "/"]
REVIEW = ["bundle-review", "--s3-prefix", PREFIX]


@pytest.fixture
def job(tmp_path, env, monkeypatch, capsys):
    env.update(
        BUNDLE_BUCKET=BUCKET,
        SIGNING_KEY_ID="local",
        EMBEDDING_MODEL_ID=MODEL,
        EMBEDDING_DIMENSIONS="2",
    )
    monkeypatch.setattr(cli.os, "environ", env)
    source = tmp_path / "input"
    inputs(source)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        for bucket in ("raw", BUCKET):
            s3.create_bucket(Bucket=bucket)
        clients = {"s3": s3, "kms": LocalKey()}
        for module in (preview, review):
            monkeypatch.setattr(
                module, "connect_db", lambda *a, **kw: nullcontext(database("합성 정의"))
            )
            monkeypatch.setattr(module, "aws_client", lambda _, name: clients[name])
            monkeypatch.setattr(
                module, "TemporaryDirectory", partial(TemporaryDirectory, dir=scratch)
            )
        for path in source.iterdir():
            s3.put_object(Bucket="raw", Key=f"{PREFIX}/input/{path.name}", Body=path.read_bytes())

        def run(args, expected=0):
            assert cli.main(args) == expected
            out = capsys.readouterr().out
            assert PREFIX not in out and "합성 정의" not in out
            assert not list(scratch.iterdir())
            assert not s3.list_objects_v2(Bucket=BUCKET)["KeyCount"]
            return json.loads(out.splitlines()[-2])

        yield s3, run


def objects(s3):
    return {item["Key"]: item["ETag"] for item in s3.list_objects_v2(Bucket="raw")["Contents"]}


def test_separate_steps_and_replay(job, monkeypatch):
    s3, run = job
    put = MagicMock(wraps=s3.put_object)
    monkeypatch.setattr(s3, "put_object", put)
    run(REVIEW, 1)
    plan = run(PLAN)
    info = run(REVIEW)
    assert [c.kwargs["Key"] for c in put.call_args_list] == [
        f"{PREFIX}/{key}"
        for key in (
            "preview.json",
            "review/graph.dump",
            "review/vectors.jsonl",
            "review/review.json",
        )
    ]
    assert all(c.kwargs["IfNoneMatch"] == "*" for c in put.call_args_list)
    raw = s3.get_object(Bucket="raw", Key=f"{PREFIX}/review/review.json")["Body"].read()
    assert info["review_sha256"] == hashlib.sha256(raw).hexdigest()
    assert json.loads(raw)["vendor_sha256"] == plan["vendor_sha256"]
    run(PLAN)
    assert run(REVIEW)["review_sha256"] == info["review_sha256"]
    assert put.call_count == 4
    put(Bucket="raw", Key=f"{PREFIX}/input/graph.dump", Body=b"changed")
    before = objects(s3)
    run(REVIEW, 1)
    assert objects(s3) == before


@pytest.mark.parametrize("failure", ["vectors.jsonl", "review.json"])
def test_upload_interruption(job, monkeypatch, failure):
    s3, run = job
    run(PLAN)
    put = s3.put_object

    def fail(**kw):
        if kw["Key"].endswith(failure):
            raise TimeoutError
        return put(**kw)

    with monkeypatch.context() as patch:
        patch.setattr(s3, "put_object", fail)
        run(REVIEW, 1)
    before = objects(s3)
    assert f"{PREFIX}/review/review.json" not in before
    assert f"{PREFIX}/review/graph.dump" in before
    run(REVIEW)
    assert before.items() <= objects(s3).items()


def test_competing_upload(job, monkeypatch):
    s3, run = job
    run(PLAN)
    put = s3.put_object
    key = f"{PREFIX}/review/graph.dump"

    def race(**kw):
        if kw["Key"] == key:
            put(Bucket="raw", Key=key, Body=b"other")
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", race)
    run(REVIEW, 1)
    assert s3.get_object(Bucket="raw", Key=key)["Body"].read() == b"other"
    assert f"{PREFIX}/review/review.json" not in objects(s3)


def test_invalid_source(job, monkeypatch):
    s3, run = job
    for args in (
        REVIEW + ["--input-dir", "x"],
        ["bundle-review", "--s3-prefix", "../other"],
        PLAN[:-1] + ["s3://elsewhere"],
    ):
        with pytest.raises(SystemExit):
            cli.main(args)
    run(PLAN)
    before = objects(s3)
    for module in (preview, review):
        monkeypatch.setattr(module, "connect_db", lambda *a, **kw: nullcontext(database("changed")))
    run(PLAN, 1)
    run(REVIEW, 1)
    assert before == objects(s3)
