import hashlib
from datetime import UTC, datetime
from functools import partial
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from test_delta import CONFIG, NEW, OLD, assert_replay, full, read

from bundle import publish
from bundle.manifest import ManifestError, build_payload, read_payload, sign
from bundle.run import MANIFEST_KEY, BundleError
from bundle.tables import load_tables
from common.retry import retry

BUCKET = "test-bundle"
BASE = "vendor/full-v1.tar"
DELTA = "vendor/delta-v2.tar"


def get(s3, key):
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def test_retry_exhaustion_logs_operation_and_code_only(monkeypatch, caplog):
    client = MagicMock()
    client.get_object.side_effect = ClientError(
        {
            "ResponseMetadata": {"HTTPStatusCode": 503},
            "Error": {"Code": "SlowDown", "Message": "private-response"},
        },
        "GetObject",
    )
    monkeypatch.setattr(publish, "connect_db", MagicMock())
    monkeypatch.setattr(publish, "aws_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(publish, "retry", partial(retry, sleep=lambda _: None))
    assert publish.run(MagicMock(), "v6.0") is False
    assert client.get_object.call_count == 4
    assert "GetObject 요청 실패 (SlowDown)" in caplog.text
    assert "private-response" not in caplog.text


@pytest.fixture
def job(tmp_path, monkeypatch):
    config = tmp_path / "tables.toml"
    config.write_text(CONFIG, encoding="utf-8")
    tables = load_tables(config)
    old = full(tmp_path / "old", tables, OLD, [(1, "01")])
    new = full(tmp_path / "new", tables, NEW, [])
    monkeypatch.setattr(publish, "write_vendor_tar", lambda *_: (new, None))
    monkeypatch.setattr(publish, "retry", partial(retry, sleep=lambda _: None))
    kms = MagicMock()
    kms.sign.side_effect = lambda **kw: {"KeyId": "trusted", "Signature": kw["Message"]}
    kms.verify.side_effect = lambda **kw: {
        "KeyId": kw["KeyId"],
        "SignatureValid": kw["Signature"] == kw["Message"],
    }
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        data = old.read_bytes()
        s3.put_object(Bucket=BUCKET, Key=BASE, Body=data)
        entry = {"version": 1, "key": BASE, "sha256": hashlib.sha256(data).hexdigest()}

        def manifest(deltas):
            payload = build_payload(
                bundle_version=8,
                created_at=datetime.now(UTC),
                schemas=[{"version": 3}],
                datasets={
                    "vendor": {"full": entry, "deltas": deltas},
                    "graph": {"full": {"version": 4}, "deltas": []},
                },
            )
            s3.put_object(Bucket=BUCKET, Key=MANIFEST_KEY, Body=sign(kms, "trusted", payload))

        manifest([])
        run = partial(
            publish.publish_delta,
            MagicMock(),
            s3,
            kms,
            bucket=BUCKET,
            key_id="trusted",
            tables=tables,
            previous_contract="v6.0",
        )
        yield s3, run, manifest


def test_replay_preserves_other_datasets_and_skips_unchanged(job, tmp_path, monkeypatch):
    s3, run, _ = job
    before = read_payload(get(s3, MANIFEST_KEY))
    assert run() == 9
    after = read_payload(get(s3, MANIFEST_KEY))
    assert after["schemas"] == before["schemas"]
    assert after["datasets"]["graph"] == before["datasets"]["graph"]
    change = tmp_path / "delta.tar"
    change.write_bytes(get(s3, DELTA))
    assert_replay(
        run.keywords["tables"],
        tmp_path / "old/vendor.tar",
        tmp_path / "new/vendor.tar",
        read(change),
    )
    monkeypatch.setattr(s3, "put_object", MagicMock())
    assert run() is None
    s3.put_object.assert_not_called()


@pytest.mark.parametrize(
    "bad", ["signature", "missing", "history", "hash", "gap", "contract", "conflict", "delta"]
)
def test_invalid_history_stops_before_write(job, bad, monkeypatch):
    s3, run, manifest = job
    if bad == "signature":
        run.keywords["key_id"] = "other"
    if bad in ("missing", "history"):
        s3.delete_object(Bucket=BUCKET, Key=BASE if bad == "history" else MANIFEST_KEY)
    if bad == "hash":
        s3.put_object(Bucket=BUCKET, Key=BASE, Body=b"broken")
    if bad == "gap":
        manifest([{"version": 3, "key": "vendor/delta-v3.tar"}])
    if bad == "delta":
        assert run() == 9
        s3.delete_object(Bucket=BUCKET, Key=DELTA)
    if bad == "contract":
        run.keywords["previous_contract"] = "v5.6"
    if bad == "conflict":
        s3.put_object(Bucket=BUCKET, Key=DELTA, Body=b"other")
    monkeypatch.setattr(s3, "put_object", MagicMock())
    with pytest.raises((BundleError, ManifestError)):
        run()
    s3.put_object.assert_not_called()


@pytest.mark.parametrize("key", [DELTA, MANIFEST_KEY])
def test_response_lost_after_put(job, key, monkeypatch):
    s3, run, _ = job
    put = s3.put_object
    writes = []

    def lose(**kw):
        writes.append(kw["Key"])
        result = put(**kw)
        if kw["Key"] == key:
            raise TimeoutError
        return result

    monkeypatch.setattr(s3, "put_object", lose)
    assert run() == 9
    assert writes == [DELTA, MANIFEST_KEY]
    assert run() is None


@pytest.mark.parametrize("key", [DELTA, MANIFEST_KEY])
def test_racing_writer_wins(job, key, monkeypatch):
    s3, run, _ = job
    put = s3.put_object

    def race(**kw):
        if kw["Key"] == key:
            put(Bucket=BUCKET, Key=key, Body=b"other")
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", race)
    with pytest.raises(BundleError):
        run()
    assert get(s3, key) == b"other"


def test_retry_limit_then_manual_recovery(job, monkeypatch, tmp_path):
    s3, run, _ = job
    before = get(s3, MANIFEST_KEY)
    put = s3.put_object
    writes = []

    def fail(**kw):
        writes.append(kw["Key"])
        if kw["Key"] == MANIFEST_KEY:
            raise TimeoutError
        return put(**kw)

    monkeypatch.setattr(s3, "put_object", fail)
    with pytest.raises(TimeoutError):
        run()
    assert writes == [DELTA] + [MANIFEST_KEY] * 4
    assert get(s3, MANIFEST_KEY) == before
    pending = get(s3, DELTA)
    monkeypatch.setattr(s3, "put_object", put)

    # 목록 갱신 실패 후 입력이 바뀌면 미발행 파일과 마지막 정상 목록을 모두 보존한다.
    changed = full(tmp_path / "changed", run.keywords["tables"], NEW + [(5, "추가", 1)], [])
    with monkeypatch.context() as patch:
        patch.setattr(publish, "write_vendor_tar", lambda *_: (changed, None))
        with pytest.raises(BundleError, match="같은 경로에 다른 변경분"):
            run()
    assert get(s3, MANIFEST_KEY) == before
    assert get(s3, DELTA) == pending

    assert run() == 9
    assert run() is None
