import base64
import datetime
import hashlib
import importlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from moto import mock_aws

BUCKET = "bundle"
KEY = "customer-key"
CONTRACT = Path(__file__).resolve().parent.parent / "contracts" / "distribution-api.md"
SIGNAL = {
    "business_no": "1234567890",
    "item_concept": "육각 볼트",
    "spec": {"axis": "나사 지름", "value": "M8"},
    "evidence": "goods_received",
    "base_month": "2026-11",
}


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


def stored_keys():
    return [o["Key"] for o in boto3.client("s3").list_objects_v2(Bucket=BUCKET).get("Contents", [])]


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


def test_manifest_url_uses_regional_endpoint(api):
    status, body = call(api, "GET", "/manifest")
    url = urlsplit(body["manifest_url"])
    assert (status, body["expires_in"]) == (200, 300)
    # 전역 주소로 서명하면 새 서울 버킷에서 400이 난다(12/20 사전 점검)
    assert url.netloc == f"{BUCKET}.s3.ap-northeast-2.amazonaws.com"
    assert url.path == "/manifest.json"
    assert parse_qs(url.query)["X-Amz-Expires"] == ["300"]


@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/manifest"), ("GET", "/signals"), ("GET", "/")]
)
def test_unknown_route(api, method, path):
    assert call(api, method, path)[0] == 404


def test_contract_example_is_accepted(api, monkeypatch):
    text = CONTRACT.read_text(encoding="utf-8")
    example = re.search(r'```json\n(\{"signals".+?)\n```', text, re.S).group(1)
    canonical = re.search(r'```\n(\{"base_month".+?)\n```', text).group(1)
    signal_id = json.loads(example)["signals"][0]["signal_id"]
    assert hashlib.sha256(canonical.encode()).hexdigest() == signal_id
    set_now(monkeypatch, api, 2026, 12, 23)
    assert call(api, "POST", "/signals", example)[0] == 202


def test_stores_only_allowed_fields(api, monkeypatch):
    set_now(monkeypatch, api, 2026, 12, 22, 15, 30)  # 한국은 12/23 00:30
    dirty = SIGNAL | {"business_no": "123-45-67890", "item_concept": " 육각 볼트 "}
    status, body = post(api, dirty, SIGNAL)
    assert status == 202
    assert (body["accepted"], body["stored"], body["duplicates"]) == (1, 1, 0)

    marker, key = sorted(stored_keys(), key=lambda k: "_ids" not in k)
    signal_id = marker.removeprefix("signals/_ids/mock-a/")
    assert key == f"signals/mock-a/2026-12-23/{signal_id}.json"
    saved = json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read())
    assert saved.pop("received_at") == "2026-12-22T15:30:00+00:00"
    assert saved == SIGNAL | {"signal_id": signal_id}


def test_same_signal_on_another_day_is_stored_once_per_customer(api, monkeypatch):
    set_now(monkeypatch, api, 2026, 12, 22)
    post(api, SIGNAL)
    set_now(monkeypatch, api, 2026, 12, 23)
    assert post(api, SIGNAL)[1] | {"id": ""} == {
        "accepted": 1,
        "stored": 0,
        "duplicates": 1,
        "id": "",
    }
    assert post(api, SIGNAL, customer="mock-b")[1]["stored"] == 1
    assert len([k for k in stored_keys() if "_ids" not in k]) == 2


def test_resend_finishes_signal_that_stopped_after_marker(api, monkeypatch):
    set_now(monkeypatch, api, 2026, 12, 22)
    post(api, SIGNAL)
    key = next(k for k in stored_keys() if "_ids" not in k)
    boto3.client("s3").delete_object(Bucket=BUCKET, Key=key)
    set_now(monkeypatch, api, 2026, 12, 23)
    assert post(api, SIGNAL)[1]["stored"] == 1
    assert key in stored_keys()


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
    nested = SIGNAL | {"spec": SIGNAL["spec"] | {field: "x"}}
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
        {"item_concept": "  "},
        {"item_concept": "가" * 101},
        {"item_concept": "\ud800"},
        {"spec": {"axis": "나사 지름"}},
        {"spec": "M8"},
        {"evidence": "quoted"},
        {"evidence": ["goods_received"]},
        {"base_month": "2026-13"},
        {"base_month": "2026-11\n"},
        {"base_month": "2999-01"},
        {"signal_id": "0" * 64},
        {"signal_id": None},
    ],
)
def test_invalid_signal_rejects_whole_request(api, change):
    status, body = post(api, SIGNAL, SIGNAL | change)
    assert (status, body["error"]) == (400, "rejected")
    assert stored_keys() == []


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
    call(api, "GET", "/manifest")
    post(api, SIGNAL)
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "root")
    assert '"status": 202' in text
    for secret in (KEY, SIGNAL["business_no"], "X-Amz-Signature"):
        assert secret not in text
