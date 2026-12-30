import base64
import hashlib
import io
import json
import os
import tarfile
import uuid
from datetime import UTC, date, datetime

import pyarrow.parquet as pq
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from bundle import run as bundle
from bundle.manifest import ManifestError, build_payload, last_version, read_payload, sign
from bundle.publish import publish_delta
from bundle.run import BundleError, publish_vendor
from bundle.tables import TablesError, load_tables
from common.clients import aws_client, connect_db
from common.config import load_settings

TABLES = """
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


def test_repository_tables_file_has_all_tables():
    loaded = load_tables()
    assert (len(loaded), sum(len(t.schema) for t in loaded)) == (19, 121)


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


def entry(version, key="k"):
    return {"version": version, "key": key, "sha256": "0"}


def test_payload_follows_contract():
    datasets = {"vendor": {"full": entry(1), "deltas": []}}
    payload = build_payload(
        bundle_version=3,
        created_at=datetime(2027, 1, 5, 18, 12, 30, 999, tzinfo=UTC),
        schemas=[],
        datasets=datasets,
    )
    assert json.loads(payload) == {
        "bundle_version": 3,
        "created_at": "2027-01-05T18:12:30Z",
        "schemas": [],
        "datasets": datasets,
    }


def test_last_version_is_last_delta():
    assert last_version({"full": entry(4), "deltas": []}) == 4
    assert last_version({"full": entry(4), "deltas": [entry(5), entry(6)]}) == 6


def envelope(payload):
    return json.dumps({"payload": base64.b64encode(json.dumps(payload).encode()).decode()}).encode()


@pytest.mark.parametrize(
    "text",
    [
        b"",
        b"{}",
        b"[]",
        b'{"payload":"%"}',
        envelope({"version": 1, "files": []}),  # 옛 형식(v0)
        envelope({"bundle_version": "1", "schemas": [], "datasets": {}}),
        envelope({"bundle_version": 1, "schemas": {}, "datasets": {}}),
        envelope({"bundle_version": 1, "schemas": [], "datasets": []}),
        envelope({"bundle_version": 1, "schemas": [], "datasets": {"vendor": {"deltas": []}}}),
    ],
)
def test_unreadable_manifest_stops(text):
    with pytest.raises(ManifestError):
        read_payload(text)


def test_command_fails_without_tables(monkeypatch, tmp_path, env):
    empty = tables(tmp_path, "tables = []")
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
            create schema c02_wire;
            create table c02_wire.suppliers (
                business_no text, workers int, opened date, updated_at timestamptz, ceo_name text
            );
            create table c02_wire.items (id int);
            insert into c02_wire.suppliers values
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


def current(s3, bucket):
    return read_payload(read(s3, bucket, "manifest.json"))


def open_tar(body):
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:") as tar:  # r: = 압축하지 않은 tar만
        return {
            m.name: pq.read_table(io.BytesIO(tar.extractfile(m).read())) for m in tar.getmembers()
        }


@pytest.mark.services
def test_delta_after_full_and_two_changes(target):
    conn, s3, kms, options = target
    assert publish_vendor(conn, s3, kms, **options) == 1
    before = current(s3, options["bucket"])["datasets"]["vendor"]["full"]
    options["previous_contract"] = "v6.0"
    assert publish_delta(conn, s3, kms, **options) is None
    conn.execute("update c02_wire.suppliers set workers=10")
    assert publish_delta(conn, s3, kms, **options) == 2
    conn.execute("delete from c02_wire.suppliers where business_no='1'")
    assert publish_delta(conn, s3, kms, **options) == 3
    assert publish_delta(conn, s3, kms, **options) is None
    vendor = current(s3, options["bucket"])["datasets"]["vendor"]
    assert vendor["full"] == before
    assert [d["version"] for d in vendor["deltas"]] == [2, 3]


@pytest.mark.services
def test_customer_can_verify_and_read_vendor(target):
    conn, s3, _, options = target
    kms = DigestKms()
    assert publish_vendor(conn, s3, kms, **options) == 1

    manifest = json.loads(read(s3, options["bucket"], "manifest.json"))
    assert set(manifest) == {"payload", "signature"}
    signature = manifest["signature"]
    assert (signature["alg"], signature["key_id"]) == ("ECDSA_SHA_256", options["key_id"])
    payload, value = base64.b64decode(manifest["payload"]), base64.b64decode(signature["value"])
    # 고객사가 하는 확인: 공개 키와 payload 원문만 쓴다
    kms.public_key.verify(value, payload, ec.ECDSA(hashes.SHA256()))
    with pytest.raises(InvalidSignature):
        changed = payload.replace(b'"bundle_version":1', b'"bundle_version":2')
        kms.public_key.verify(value, changed, ec.ECDSA(hashes.SHA256()))

    data = json.loads(payload)
    vendor = data["datasets"].pop("vendor")
    assert (data["bundle_version"], data["schemas"], data["datasets"]) == (1, [], {})
    assert vendor["deltas"] == []
    body = read(s3, options["bucket"], "vendor/full-v1.tar")
    assert vendor["full"] == {
        "version": 1,
        "key": "vendor/full-v1.tar",
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    files = open_tar(body)
    assert list(files) == ["suppliers.parquet", "items.parquet"]
    assert files["items.parquet"].num_rows == 0
    # 설정에 없는 열(대표자 이름)은 나가지 않고, key 순서로 들어 있다
    assert files["suppliers.parquet"].to_pylist() == [
        {"business_no": "1", "workers": 30, "opened": None, "updated_at": None},
        {
            "business_no": "2",
            "workers": None,
            "opened": date(2020, 2, 1),
            "updated_at": datetime(2026, 12, 23, tzinfo=UTC),
        },
    ]


@pytest.mark.services
def test_unchanged_vendor_is_not_published_again(target):
    conn, s3, kms, options = target
    publish_vendor(conn, s3, kms, **options)
    before = read(s3, options["bucket"], "manifest.json")
    assert publish_vendor(conn, s3, kms, **options) is None
    assert read(s3, options["bucket"], "manifest.json") == before


@pytest.mark.services
def test_other_datasets_stay_and_versions_are_separate(target):
    conn, s3, kms, options = target
    schemas = [{"spec_type": "bolt", "key": "schema/bolt.json", "sha256": "0"}]
    graph = {"full": entry(1, "graph/base-v1.dump"), "deltas": [entry(2, "graph/delta-v2.cypher")]}
    vendor = {"full": entry(4, "vendor/full-v4.tar"), "deltas": [entry(5, "vendor/delta-v5.tar")]}
    payload = build_payload(
        bundle_version=12,
        created_at=datetime.now(UTC),
        schemas=schemas,
        datasets={"graph": graph, "vendor": vendor},
    )
    body = sign(kms, options["key_id"], payload)
    s3.put_object(Bucket=options["bucket"], Key="manifest.json", Body=body)

    assert publish_vendor(conn, s3, kms, **options) == 13
    data = current(s3, options["bucket"])
    assert (data["bundle_version"], data["schemas"]) == (13, schemas)
    assert data["datasets"]["graph"] == graph
    assert data["datasets"]["vendor"]["full"]["key"] == "vendor/full-v6.tar"
    assert data["datasets"]["vendor"]["deltas"] == []


@pytest.mark.services
def test_failure_keeps_previous_manifest(target):
    conn, s3, kms, options = target
    publish_vendor(conn, s3, kms, **options)
    before = read(s3, options["bucket"], "manifest.json")

    conn.execute("insert into c02_wire.suppliers values (null)")
    with pytest.raises(BundleError, match="suppliers"):
        publish_vendor(conn, s3, kms, **options)
    conn.execute("delete from c02_wire.suppliers")
    with pytest.raises(BundleError, match="비어"):
        publish_vendor(conn, s3, kms, **options)
    assert read(s3, options["bucket"], "manifest.json") == before

    conn.execute("insert into c02_wire.suppliers values ('3')")
    assert publish_vendor(conn, s3, kms, **options) == 2


@pytest.mark.services
def test_large_table_is_read_in_batches(target, monkeypatch):
    conn, s3, kms, options = target
    monkeypatch.setattr(bundle, "ROWS_PER_BATCH", 7)
    conn.execute("insert into c02_wire.items select generate_series(1, 50)")
    publish_vendor(conn, s3, kms, **options)
    files = open_tar(read(s3, options["bucket"], "vendor/full-v1.tar"))
    assert files["items.parquet"]["id"].to_pylist() == list(range(1, 51))


@pytest.mark.services
def test_preview_with_read_only_connection(target):
    from bundle.preview import preview_vendor

    conn, s3, kms, options = target
    assert publish_vendor(conn, s3, kms, **options) == 1
    conn.read_only = True
    before = read(s3, options["bucket"], "manifest.json")
    version, digest, status = preview_vendor(conn, s3, kms, previous_contract="v6.0", **options)
    assert (version, status) == (1, "unchanged")
    assert digest == read_payload(before)["datasets"]["vendor"]["full"]["sha256"]
    assert read(s3, options["bucket"], "manifest.json") == before
