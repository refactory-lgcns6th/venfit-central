import base64
import datetime
import hashlib
import hmac
import importlib
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
import requests
from botocore.exceptions import ClientError
from moto import mock_aws

BUCKET = "bundle"
KEY = "customer-key"
REF_KEY = "ref-key"
CONTRACT = Path(__file__).resolve().parent.parent / "contracts" / "distribution-api.md"
SIGNAL = {
    "business_no": "1234567890",
    "item_name": "SUS 볼트 M8",
    "spec": [{"axis": "나사 지름", "value": 8, "unit": "mm"}],
    "evidence": "goods_received",
    "base_month": "2026-11",
}
CONSENT = {
    "request_id": "6f1c1e0a-3c55-4b0e-9d3e-0c8b1b1f2a10",
    "action": "GRANT",
    "requested_at": "2026-12-24T06:00:00Z",
}
CONSENT_KEY = f"consent/{CONSENT['request_id']}.json"

PAYLOAD = {
    "bundle_version": 3,
    "created_at": "2027-01-11T18:00:00Z",
    "schemas": [{"spec_type": "bolt", "key": "schema/bolt.json", "sha256": "0"}],
    "datasets": {
        "vendor": {
            "full": {"version": 1, "key": "vendor/full-v1.tar", "sha256": "0"},
            "deltas": [{"version": 2, "key": "vendor/delta-v2.tar", "sha256": "0"}],
        },
        "term_embedding": {
            "model_id": "amazon.titan-embed-text-v2:0",
            "dimension": 1024,
            "full": {"version": 1, "key": "term_embedding/full-v1.parquet", "sha256": "0"},
            "deltas": [],
        },
    },
}
MANIFEST = {
    "payload": base64.b64encode(json.dumps(PAYLOAD).encode()).decode(),
    "signature": {"alg": "ECDSA_SHA_256", "key_id": "arn", "value": "c2ln"},
}


def put_manifest():
    boto3.client("s3").put_object(Bucket=BUCKET, Key="manifest.json", Body=json.dumps(MANIFEST))


def customer_ref(customer):
    return hmac.new(REF_KEY.encode(), customer.encode(), hashlib.sha256).hexdigest()


@pytest.fixture
def api(monkeypatch):
    for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_REGION": "ap-northeast-2",
        "AWS_DEFAULT_REGION": "ap-northeast-2",
        "BUNDLE_BUCKET": BUCKET,
        "CUSTOMER_KEYS_SECRET": "customer-keys",
        "CUSTOMER_REF_HMAC_SECRET": "customer-ref-hmac",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        boto3.client("s3").create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-northeast-2"}
        )
        key_hash = hashlib.sha256(KEY.encode()).hexdigest()
        boto3.client("secretsmanager").create_secret(
            Name="customer-keys", SecretString=json.dumps({"mock-a": key_hash, "mock-b": key_hash})
        )
        boto3.client("secretsmanager").create_secret(Name="customer-ref-hmac", SecretString=REF_KEY)
        put_manifest()
        from api import handler

        yield importlib.reload(handler)  # 클라이언트와 키 캐시를 시험마다 새로 만든다


def call(api, method, path, body=None, customer="mock-a", key=KEY, **event):
    response = api.handler(
        {
            "headers": {"X-Customer-Id": customer, "x-customer-key": key},
            "requestContext": {"http": {"method": method}},
            "rawPath": path,
            "body": body,
            **event,
        },
        None,
    )
    return response["statusCode"], json.loads(response["body"])


def post(api, *signals, **kwargs):
    return call(api, "POST", "/signals", json.dumps({"signals": signals}), **kwargs)


def consent(api, change=None, **kwargs):
    body = json.dumps(CONSENT | (change or {}))
    return call(api, "POST", "/signals/consent", body, **kwargs)


def stored_keys():
    """manifest.json을 뺀, API가 저장한 객체."""
    objects = boto3.client("s3").list_objects_v2(Bucket=BUCKET).get("Contents", [])
    return [o["Key"] for o in objects if o["Key"] != "manifest.json"]


def read(key):
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read())


def set_now(monkeypatch, api, *utc):
    fixed = datetime.datetime(*utc, tzinfo=datetime.UTC)

    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz)

    monkeypatch.setattr(api.datetime, "datetime", Clock)


@pytest.mark.parametrize(
    ("customer", "key"), [("mock-a", "wrong"), ("unknown", KEY), ("", ""), ("한글", "한글")]
)
def test_wrong_key_is_unauthorized(api, customer, key):
    assert call(api, "GET", "/manifest", customer=customer, key=key)[0] == 401
    assert post(api, SIGNAL, customer=customer, key=key)[0] == 401
    assert stored_keys() == []


def test_removed_key_stops_working_after_cache_expires(api, monkeypatch):
    assert call(api, "GET", "/manifest")[0] == 200
    boto3.client("secretsmanager").put_secret_value(SecretId="customer-keys", SecretString="{}")
    monkeypatch.setattr(api, "_keys_loaded_at", api._keys_loaded_at - api.KEYS_TTL_SECONDS - 1)
    assert call(api, "GET", "/manifest")[0] == 401


def test_manifest_url_points_to_signed_manifest(api):
    status, body = call(api, "GET", "/manifest")
    assert (status, set(body), body["expires_in"]) == (200, {"manifest_url", "expires_in"}, 300)
    url = urlsplit(body["manifest_url"])
    assert url.netloc == f"{BUCKET}.s3.ap-northeast-2.amazonaws.com"
    assert url.path == "/manifest.json"
    assert parse_qs(url.query)["X-Amz-Expires"] == ["300"]
    assert requests.get(body["manifest_url"], timeout=5).json() == MANIFEST


@pytest.mark.parametrize("code", ["NoSuchKey", "AccessDenied"])
def test_no_bundle_yet(api, monkeypatch, code):
    # 역할에 버킷 목록 권한이 없으면 없는 파일도 AccessDenied로 온다
    def get_object(**_):
        raise ClientError({"Error": {"Code": code}}, "GetObject")

    monkeypatch.setattr(api.s3, "get_object", get_object)
    assert call(api, "GET", "/manifest") == (404, {"error": "no bundle"})
    assert get_file(api, "vendor/full-v1.tar")[0] == 403


def test_other_s3_error_is_not_hidden(api, monkeypatch):
    def get_object(**_):
        raise ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")

    monkeypatch.setattr(api.s3, "get_object", get_object)
    with pytest.raises(ClientError):
        call(api, "GET", "/manifest")


def get_file(api, key, **kwargs):
    return call(api, "GET", "/files", queryStringParameters={"key": key}, **kwargs)


@pytest.mark.parametrize(
    "key",
    [
        "schema/bolt.json",
        "vendor/full-v1.tar",
        "vendor/delta-v2.tar",
        "term_embedding/full-v1.parquet",
    ],
)
def test_listed_file_gets_regional_url(api, key):
    status, body = get_file(api, key)
    url = urlsplit(body["file_url"])
    assert (status, body["expires_in"]) == (200, 300)
    # 전역 주소로 서명하면 새 서울 버킷에서 400이 난다(12/20 사전 점검)
    assert url.netloc == f"{BUCKET}.s3.ap-northeast-2.amazonaws.com"
    assert url.path == f"/{key}"
    assert parse_qs(url.query)["X-Amz-Expires"] == ["300"]


@pytest.mark.parametrize(
    "key",
    [
        "vendor/full-v2.tar",
        "vendor/delta-v99.tar",
        "manifest.json",
        "signals/x.json",
        "/vendor/full-v1.tar",
        "",
    ],
)
def test_unlisted_file_is_forbidden(api, key):
    assert get_file(api, key) == (403, {"error": "forbidden"})


def test_file_needs_key_and_customer(api):
    assert call(api, "GET", "/files")[0] == 403
    wrong = {"queryStringParameters": {"key": "vendor/full-v1.tar"}, "key": "wrong"}
    assert call(api, "GET", "/files", **wrong)[0] == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/manifest"),
        ("GET", "/signals"),
        ("POST", "/files"),
        ("POST", "/consent"),
        ("GET", "/signals/consent"),
        ("GET", "/"),
    ],
)
def test_unknown_route(api, method, path):
    assert call(api, method, path)[0] == 404


def test_contract_example_is_accepted(api, monkeypatch):
    text = CONTRACT.read_text(encoding="utf-8")
    example = re.search(r'```json\n(\{"signals".+?)\n```', text, re.S).group(1)
    set_now(monkeypatch, api, 2026, 12, 23)
    assert call(api, "POST", "/signals", example) == (202, {"received": 1})
    example = re.search(r'```json\n(\{"request_id".+?)\n```', text, re.S).group(1)
    assert call(api, "POST", "/signals/consent", example) == (202, {"status": "GRANTED"})


def test_stores_one_file_per_request(api, monkeypatch):
    set_now(monkeypatch, api, 2026, 12, 22, 15, 30)  # 한국은 12/23 00:30
    dirty = SIGNAL | {
        "business_no": "123-45-67890",
        "spec": [{"axis": " 재질 ", "value": "SUS304"}],
    }
    assert post(api, dirty, SIGNAL | {"spec": []}) == (202, {"received": 2})

    [key] = stored_keys()
    folder, name = key.rsplit("/", 1)
    assert folder == f"signals/{customer_ref('mock-a')}/2026-12-23"
    assert re.fullmatch(r"[0-9a-f]{32}\.json", name)
    assert read(key) == {
        "received_at": "2026-12-22T15:30:00+00:00",
        "signals": [
            # unit을 안 보내면 null로 남긴다
            SIGNAL | {"spec": [{"axis": "재질", "value": "SUS304", "unit": None}]},
            SIGNAL | {"spec": []},
        ],
    }


def test_resent_signal_is_kept_as_another_file(api):
    for request_id in ("r1", "r2"):
        context = {"http": {"method": "POST"}, "requestId": request_id}
        assert post(api, SIGNAL, requestContext=context) == (202, {"received": 1})
    assert [k.rsplit("/", 1)[1] for k in stored_keys()] == ["r1.json", "r2.json"]


def test_customer_is_stored_only_as_pseudonym(api):
    post(api, SIGNAL)
    post(api, SIGNAL, customer="mock-b")
    keys = stored_keys()
    assert {k.split("/")[1] for k in keys} == {customer_ref("mock-a"), customer_ref("mock-b")}
    assert not any("mock-" in k or "mock-" in json.dumps(read(k)) for k in keys)


def test_missing_pseudonym_key_stores_nothing(api):
    boto3.client("secretsmanager").delete_secret(
        SecretId="customer-ref-hmac", ForceDeleteWithoutRecovery=True
    )
    with pytest.raises(ClientError):
        post(api, SIGNAL)
    assert stored_keys() == []


@pytest.mark.parametrize(
    "field",
    [
        "customer_name",
        "customer_id",
        "internal_item_name",
        "item_code",
        "quantity",
        "unit_price",
        "due_date",
        "transaction_date",
        "po_number",
    ],
)
def test_forbidden_field_rejects_whole_request(api, field):
    nested = SIGNAL | {"spec": [SIGNAL["spec"][0] | {field: "x"}]}
    status, body = post(api, SIGNAL, nested)
    assert (status, body["error"]) == (400, "rejected")
    assert field in body["reason"]
    assert stored_keys() == []


@pytest.mark.parametrize(
    "change",
    [
        {"memo": "x"},
        {"business_no": "123456789"},
        {"business_no": 1234567890},
        {"business_no": "1234567890\n"},
        {"business_no": "１２３４５６７８９０"},
        {"item_name": ""},
        {"item_name": " \t\u3000"},
        {"item_name": "\ud800"},
        {"item_name": 8},
        {"item_name": None},
        {"item_concept": "육각 볼트"},
        {"spec": {"axis": "나사 지름", "value": "8"}},
        {"spec": [{"axis": "나사 지름"}]},
        {"spec": [{"axis": "나사 지름", "value": "8", "memo": "x"}]},
        {"spec": [{"axis": " ", "value": "8"}]},
        {"spec": [{"axis": "나사 지름", "value": "8", "unit": ""}]},
        {"spec": [{"axis": "나사 지름", "value": "8", "unit": 1}]},
        {"spec": [{"axis": "재질", "value": "a"}, {"axis": "재질", "value": "b"}]},
        {"spec": [{"axis": "재질", "value": "a"}, {"axis": " 재질 ", "value": "a"}]},
        {"spec": [{"axis": f"축{i}", "value": i} for i in range(11)]},
        {"spec": ["M8"]},
        {"spec": "M8"},
        {"spec": None},
        {"evidence": "quoted"},
        {"evidence": ["goods_received"]},
        {"base_month": "2026-13"},
        {"base_month": "2026-11\n"},
        {"base_month": "2999-01"},
        {"signal_id": "0" * 64},
    ],
)
def test_invalid_signal_rejects_whole_request(api, change):
    status, body = post(api, SIGNAL, SIGNAL | change)
    assert (status, body["error"]) == (400, "rejected")
    assert stored_keys() == []


@pytest.mark.parametrize(
    "change",
    [
        {"item_name": "볼트\x00M8"},
        {"item_name": "볼트\x00"},
        {"spec": [{"axis": "재\x00질", "value": "SUS304"}]},
        {"spec": [{"axis": "재질", "value": "SUS\x00304"}]},
        {"spec": [{"axis": "나사 지름", "value": 8, "unit": "m\x00m"}]},
        {"base_month": "0000-01"},
        {"base_month": "0000-12"},
    ],
)
def test_value_postgres_cannot_store_is_rejected(api, change):
    status, body = post(api, SIGNAL, SIGNAL | change, SIGNAL)  # 앞뒤는 정상 신호
    assert (status, body["error"]) == (400, "rejected")
    assert body["reason"].startswith("signals[1].")
    assert stored_keys() == []


def test_first_storable_year_is_accepted(api):
    assert post(api, SIGNAL | {"base_month": "0001-01"})[0] == 202


def test_old_item_concept_is_rejected(api):
    old = {k: v for k, v in SIGNAL.items() if k != "item_name"} | {"item_concept": "육각 볼트"}
    assert post(api, old)[0] == 400


@pytest.mark.parametrize(
    "name",
    ["  SUS 볼트\tM8 \n", unicodedata.normalize("NFD", "볼트"), "가" * 5000, "\u3000ＳＵＳ３０４"],
)
def test_item_name_is_stored_as_is(api, name):
    assert post(api, SIGNAL | {"item_name": name})[0] == 202
    assert read(stored_keys()[0])["signals"][0]["item_name"] == name


def post_value(api, literal):
    """규격 값 자리에 JSON 글자를 그대로 넣어 보낸다."""
    body = json.dumps({"signals": [SIGNAL | {"spec": [{"axis": "값", "value": "@"}]}]})
    return call(api, "POST", "/signals", body.replace('"@"', literal))


@pytest.mark.parametrize(
    "literal",
    ["8", '"8"', "8.0", "-0.5", "0", "true", "false", "1", "9" * 400, json.dumps("긴 값" * 100)],
)
def test_spec_value_keeps_its_type(api, literal):
    assert post_value(api, literal)[0] == 202
    raw = boto3.client("s3").get_object(Bucket=BUCKET, Key=stored_keys()[0])["Body"].read()
    # 읽어서 비교하면 1 == True라 구별되지 않는다. 저장된 글자로 본다
    text = json.dumps(json.loads(literal), ensure_ascii=False)
    assert f'"value": {text}, "unit": null' in raw.decode()


@pytest.mark.parametrize(
    "literal",
    ["null", "{}", "[]", '""', '"  "', '"\\ud800"', "NaN", "Infinity", "-Infinity", "1e999"]
    + ["9" * 5000],  # 파이썬이 읽지 못하는 길이의 정수
)
def test_wrong_spec_value_is_rejected(api, literal):
    assert post_value(api, literal)[0] == 400
    assert stored_keys() == []


def test_spec_text_is_trimmed_and_ten_specs_are_allowed(api):
    spec = [{"axis": f" 축{i} ", "value": " a ", "unit": " mm "} for i in range(10)]
    assert post(api, SIGNAL | {"spec": spec})[0] == 202
    saved = read(stored_keys()[0])["signals"][0]["spec"]
    assert saved == [{"axis": f"축{i}", "value": "a", "unit": "mm"} for i in range(10)]


@pytest.mark.parametrize(("action", "status"), [("GRANT", "GRANTED"), ("REVOKE", "REVOKED")])
def test_consent_is_stored_with_pseudonym(api, monkeypatch, action, status):
    set_now(monkeypatch, api, 2026, 12, 24, 6, 1)
    assert consent(api, {"action": action}) == (202, {"status": status})
    assert stored_keys() == [CONSENT_KEY]
    assert read(CONSENT_KEY) == {
        "request_id": CONSENT["request_id"],
        "action": action,
        "requested_at": "2026-12-24T06:00:00+00:00",
        "customer_ref": customer_ref("mock-a"),
        "received_at": "2026-12-24T06:01:00+00:00",
    }


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"request_id": CONSENT["request_id"].upper()},
        {"requested_at": "2026-12-24T15:00:00+09:00"},
        {"requested_at": "2026-12-24T06:00:00.000Z"},
    ],
)
def test_same_consent_again_gives_first_result(api, monkeypatch, change):
    set_now(monkeypatch, api, 2026, 12, 24, 6, 1)
    consent(api)
    first = read(CONSENT_KEY)
    set_now(monkeypatch, api, 2026, 12, 25)
    assert consent(api, change) == (202, {"status": "GRANTED"})
    assert stored_keys() == [CONSENT_KEY]
    assert read(CONSENT_KEY) == first


@pytest.mark.parametrize(
    ("change", "customer"),
    [
        ({"action": "REVOKE"}, "mock-a"),
        ({"requested_at": "2026-12-24T06:00:01Z"}, "mock-a"),
        ({}, "mock-b"),
    ],
)
def test_different_consent_with_same_id_is_conflict(api, change, customer):
    consent(api)
    first = read(CONSENT_KEY)
    assert consent(api, change, customer=customer) == (409, {"error": "conflict"})
    assert read(CONSENT_KEY) == first


@pytest.mark.parametrize(
    "change",
    [
        {"request_id": "../manifest"},
        {"request_id": CONSENT["request_id"].replace("-", "")},
        {"request_id": f"{{{CONSENT['request_id']}}}"},
        {"request_id": CONSENT["request_id"] + "\n"},
        {"request_id": None},
        {"action": "GRANTED"},
        {"action": "grant"},
        {"action": ["GRANT"]},
        {"requested_at": "2026-12-24T06:00:00"},
        {"requested_at": "2026-12-24"},
        {"requested_at": "2026-02-30T06:00:00Z"},
        {"requested_at": "2026-12-24 06:00:00Z"},
        {"requested_at": "0001-01-01T00:00:00+09:00"},
        {"requested_at": 1766556000},
        {"customer_id": "mock-a"},
        {"status": "GRANTED"},
    ],
)
def test_invalid_consent_is_rejected(api, change):
    status, body = consent(api, change)
    assert (status, body["error"]) == (400, "rejected")
    assert stored_keys() == []


@pytest.mark.parametrize("field", list(CONSENT))
def test_consent_needs_every_field(api, field):
    body = json.dumps({k: v for k, v in CONSENT.items() if k != field})
    assert call(api, "POST", "/signals/consent", body)[0] == 400


@pytest.mark.parametrize("body", [None, "{", "[]", "null"])
def test_unreadable_consent_is_bad_request(api, body):
    assert call(api, "POST", "/signals/consent", body)[0] == 400


def test_consent_needs_key_and_size_limit(api):
    assert consent(api, key="wrong")[0] == 401
    assert call(api, "POST", "/signals/consent", " " * (256 * 1024 + 1))[0] == 413
    assert stored_keys() == []


def fail_put(api, monkeypatch, *codes):
    """put_object가 codes 차례로 실패한 뒤 진짜로 쓴다. 부른 횟수를 담은 목록을 돌려준다."""
    real, left, calls = api.s3.put_object, list(codes), []

    def put_object(**kwargs):
        calls.append(kwargs["IfNoneMatch"])
        if left:
            raise ClientError({"Error": {"Code": left.pop(0)}}, "PutObject")
        return real(**kwargs)

    monkeypatch.setattr(api.s3, "put_object", put_object)
    return calls


def test_consent_retries_simultaneous_write_once(api, monkeypatch):
    calls = fail_put(api, monkeypatch, "ConditionalRequestConflict")
    assert consent(api) == (202, {"status": "GRANTED"})
    assert calls == ["*", "*"]
    assert stored_keys() == [CONSENT_KEY]


@pytest.mark.parametrize(
    ("codes", "count"), [(["ConditionalRequestConflict"] * 2, 2), (["AccessDenied"], 1)]
)
def test_consent_s3_error_is_not_hidden(api, monkeypatch, codes, count):
    calls = fail_put(api, monkeypatch, *codes)
    with pytest.raises(ClientError):
        consent(api)
    assert len(calls) == count


def test_consent_read_error_is_not_hidden(api, monkeypatch):
    consent(api)

    def get_object(**_):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    monkeypatch.setattr(api.s3, "get_object", get_object)
    with pytest.raises(ClientError):
        consent(api)


def test_base_month_follows_korean_time(api, monkeypatch):
    set_now(monkeypatch, api, 2026, 12, 31, 14, 59)  # 한국은 아직 12월
    assert post(api, SIGNAL | {"base_month": "2027-01"})[0] == 400
    set_now(monkeypatch, api, 2026, 12, 31, 15, 0)  # 한국은 1월 1일 0시
    assert post(api, SIGNAL | {"base_month": "2027-01"})[0] == 202


@pytest.mark.parametrize("payload", [[], {}, {"signals": []}, {"signals": [1]}, {"signals": {}}])
def test_wrong_shape_is_rejected(api, payload):
    assert call(api, "POST", "/signals", json.dumps(payload))[0] == 400


def test_signal_count_and_body_size_limits(api):
    assert post(api, *[SIGNAL] * 500)[0] == 202
    assert post(api, *[SIGNAL] * 501)[0] == 400
    assert call(api, "POST", "/signals", " " * (256 * 1024 + 1))[0] == 413


@pytest.mark.parametrize(
    ("body", "encoded"),
    [
        (None, False),
        ("{", False),
        ("%%%", True),
        ("//79", True),
        ('{"signals":' + "[" * 50000 + "]" * 50000 + "}", False),
        ('{"signals":' + "[" * 900 + "]" * 900 + "}", False),
    ],
)
def test_unreadable_body_is_bad_request(api, body, encoded):
    assert call(api, "POST", "/signals", body, isBase64Encoded=encoded)[0] == 400


def test_base64_body(api):
    body = base64.b64encode(json.dumps({"signals": [SIGNAL]}).encode()).decode()
    assert call(api, "POST", "/signals", body, isBase64Encoded=True)[0] == 202


def test_log_has_no_key_signal_or_url(api, caplog):
    get_file(api, "vendor/full-v1.tar")
    post(api, SIGNAL)
    consent(api)
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "root")
    assert '"status": 202' in text
    for secret in (
        KEY,
        SIGNAL["business_no"],
        SIGNAL["item_name"],
        CONSENT["request_id"],
        "X-Amz-Signature",
    ):
        assert secret not in text


def test_asset_files_only_after_publication(api, tmp_path, monkeypatch):
    from test_assets import BUCKET as asset_bucket
    from test_assets import SCHEMA, SCHEMA_KEY, LocalKey, schema_key, setup

    client = boto3.client("s3", region_name="us-east-1")
    dump = tmp_path / "sample.dump"
    dump.write_bytes(b"synthetic")
    run = setup(client, LocalKey(), dump)
    monkeypatch.setattr(api, "BUCKET", asset_bucket)
    files = [SCHEMA_KEY, "graph/base-v1.dump", "term_embedding/full-v1.parquet"]
    for key in files:
        assert get_file(api, key)[0] == 403
    assert run() == 3
    assert call(api, "GET", "/manifest")[0] == 200
    for key in files:
        status, reply = get_file(api, key)
        assert status == 200 and urlsplit(reply["file_url"]).path == "/" + key
    assert get_file(api, "graph/delta-v2.cypher")[0] == 403

    updated = dict(SCHEMA, units=["mm"])
    assert run(schemas=[updated]) == 4
    assert get_file(api, SCHEMA_KEY)[0] == 403
    new_key = schema_key(updated)
    status, reply = get_file(api, new_key)
    assert status == 200 and urlsplit(reply["file_url"]).path == "/" + new_key


def test_pending_vendor_and_assets_stay_hidden_until_same_put(api, tmp_path, monkeypatch):
    from test_assets import BUCKET as asset_bucket
    from test_assets import LocalKey, graph, read, setup, update

    client = boto3.client("s3", region_name="us-east-1")
    path = tmp_path / "graph"
    path.write_bytes(b"base")
    run = setup(client, LocalKey(), path)
    monkeypatch.setattr(api, "BUCKET", asset_bucket)
    assert run() == 3
    previous = read(client)
    path.write_bytes(b"MERGE (s:Spec);")
    keys = ["vendor/delta-v3.tar", "term_embedding/full-v2.parquet", "graph/delta-v2.cypher"]
    put = client.put_object

    def observe(**kw):
        if kw["Key"] == "manifest.json":
            assert read(client) == previous
            for k in keys:
                assert read(client, k)
                assert get_file(api, k)[0] == 403
            assert get_file(api, "vendor/delta-v2.tar")[0] == 200
        return put(**kw)

    monkeypatch.setattr(client, "put_object", observe)
    assert update(run)(graph=graph(path, 2), embedding_version=2) == 4
    for k in keys:
        assert get_file(api, k)[0] == 200
