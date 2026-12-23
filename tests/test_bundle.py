import base64
import hashlib
import io
import json
import os
import uuid
from datetime import UTC, date, datetime

import pyarrow.parquet as pq
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from bundle import run as bundle
from bundle.manifest import BundleFile, ManifestError, build_payload, read_version
from bundle.run import BundleError, publish_snapshot
from bundle.tables import TablesError, load_tables
from common.clients import aws_client, connect_db
from common.config import load_settings

TABLES = """
mirror_schema = "v3"
[[tables]]
name = "suppliers"
key = ["business_no"]
[tables.columns]
business_no = "string"
workers = "int64"
opened = "date"
updated_at = "timestamp"
[[tables]]
name = "items"
key = ["id"]
[tables.columns]
id = "int64"
"""


def tables(tmp_path, text=TABLES):
    path = tmp_path / "tables.toml"
    path.write_text(text, encoding="utf-8")
    return load_tables(path)


def test_repository_tables_file_is_valid():
    load_tables()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('name = "items"', 'name = "suppliers"'),
        ('name = "items"', 'name = "items; drop table x"'),
        ('key = ["id"]', 'key = ["other"]'),
        ('key = ["id"]', "key = []"),
        ('id = "int64"', 'id = "money"'),
    ],
)
def test_rejects_wrong_tables(tmp_path, old, new):
    assert old in TABLES
    with pytest.raises(TablesError):
        tables(tmp_path, TABLES.replace(old, new))


def test_delta_payload_follows_contract():
    payload = build_payload(
        version=3,
        previous_version=2,
        mirror_schema="v3",
        files=[
            BundleFile("deltas/000003/a.parquet", "a", "upsert", 5, 10, "x"),
            BundleFile("deltas/000003/a.tombstone.parquet", "a", "delete", 2, 10, "y"),
        ],
        created_at=datetime(2027, 1, 5, 18, 12, 30, 999, tzinfo=UTC),
    )
    data = json.loads(payload)
    assert (data["type"], data["deleted_count"]) == ("delta", 2)
    assert data["created_at"] == "2027-01-05T18:12:30Z"
    assert payload.startswith(b'{"created_at":"')


@pytest.mark.parametrize("text", [b"", b"{}", b"[]", b'{"format":"x","format_version":0}'])
def test_unreadable_manifest_stops(text):
    with pytest.raises(ManifestError):
        read_version(text)


def test_command_fails_without_tables(monkeypatch, tmp_path, env):
    empty = tables(tmp_path, 'mirror_schema = "v3"\ntables = []')
    monkeypatch.setattr(bundle, "load_tables", lambda: empty)
    assert bundle.run(load_settings(env)) is False


@pytest.fixture
def target(database, tmp_path):
    """시험용 DB, 버킷, 서명 키."""
    settings = load_settings(os.environ)
    assert os.environ["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
    s3, kms = aws_client(settings, "s3"), aws_client(settings, "kms")
    bucket = f"test-{uuid.uuid4().hex}"
    s3.create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": settings.region}
    )
    key_id = kms.create_key(KeyUsage="SIGN_VERIFY", KeySpec="ECC_NIST_P256")["KeyMetadata"]["Arn"]
    with connect_db(database, autocommit=True) as conn:
        conn.execute(
            """
            create table suppliers (
                business_no text, workers int, opened date, updated_at timestamptz, ceo_name text
            );
            create table items (id int);
            insert into suppliers values
                ('2', null, '2020-02-01', '2026-12-23 09:00+09', '홍길동'),
                ('1', 30, null, null, '홍길동');
            """
        )
        options = {"bucket": bucket, "key_id": key_id, "tables": tables(tmp_path)}
        yield conn, s3, kms, options


def read(s3, bucket, key):
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


class DigestKms:
    """MessageType=DIGEST를 KMS 문서대로 서명한다. moto는 받은 다이제스트를 한 번 더 해시한다."""

    def __init__(self):
        self._key = ec.generate_private_key(ec.SECP256R1())
        self.public_key = self._key.public_key()

    def sign(self, *, KeyId, Message, MessageType, SigningAlgorithm):
        assert (MessageType, SigningAlgorithm) == ("DIGEST", "ECDSA_SHA_256")
        algorithm = ec.ECDSA(utils.Prehashed(hashes.SHA256()))
        return {"KeyId": KeyId, "Signature": self._key.sign(Message, algorithm)}


@pytest.mark.services
def test_customer_can_verify_and_read_snapshot(target):
    conn, s3, _, options = target
    kms = DigestKms()
    assert publish_snapshot(conn, s3, kms, **options) == 1

    envelope = json.loads(read(s3, options["bucket"], "manifest.json"))
    assert envelope["key_id"] == options["key_id"]
    payload = base64.b64decode(envelope["payload"])
    signature = base64.b64decode(envelope["signature"])
    # 고객사가 하는 확인: 공개 키와 payload 원문만 쓴다
    kms.public_key.verify(signature, payload, ec.ECDSA(hashes.SHA256()))
    with pytest.raises(InvalidSignature):
        changed = payload.replace(b'"version":1', b'"version":2')
        kms.public_key.verify(signature, changed, ec.ECDSA(hashes.SHA256()))

    data = json.loads(payload)
    assert (data["version"], data["previous_version"], data["type"]) == (1, None, "snapshot")
    assert [(f["table"], f["rows"]) for f in data["files"]] == [("suppliers", 2), ("items", 0)]
    for entry in data["files"]:
        body = read(s3, options["bucket"], entry["key"])
        assert (len(body), hashlib.sha256(body).hexdigest()) == (entry["bytes"], entry["sha256"])
    # 설정에 없는 열(대표자 이름)은 나가지 않고, key 순서로 들어 있다
    suppliers = pq.read_table(io.BytesIO(read(s3, options["bucket"], data["files"][0]["key"])))
    assert suppliers.to_pylist() == [
        {"business_no": "1", "workers": 30, "opened": None, "updated_at": None},
        {
            "business_no": "2",
            "workers": None,
            "opened": date(2020, 2, 1),
            "updated_at": datetime(2026, 12, 23, tzinfo=UTC),
        },
    ]


@pytest.mark.services
def test_failure_keeps_previous_manifest(target):
    conn, s3, kms, options = target
    publish_snapshot(conn, s3, kms, **options)
    before = read(s3, options["bucket"], "manifest.json")

    conn.execute("insert into suppliers values (null)")
    with pytest.raises(BundleError, match="suppliers"):
        publish_snapshot(conn, s3, kms, **options)
    conn.execute("delete from suppliers")
    with pytest.raises(BundleError, match="비어"):
        publish_snapshot(conn, s3, kms, **options)
    assert read(s3, options["bucket"], "manifest.json") == before

    conn.execute("insert into suppliers values ('3')")
    assert publish_snapshot(conn, s3, kms, **options) == 2


@pytest.mark.services
def test_large_table_is_read_in_batches(target, monkeypatch):
    conn, s3, kms, options = target
    monkeypatch.setattr(bundle, "ROWS_PER_BATCH", 7)
    conn.execute("insert into items select generate_series(1, 50)")
    publish_snapshot(conn, s3, kms, **options)
    body = read(s3, options["bucket"], "snapshots/000001/items.parquet")
    assert pq.read_table(io.BytesIO(body))["id"].to_pylist() == list(range(1, 51))
