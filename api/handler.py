"""배포 API (AWS Lambda). 명세는 contracts/distribution-api.md.

Lambda에는 이 파일만 올린다(venfit-infra-central api.tf: handler.handler, Python 3.12).
그래서 common/을 쓰지 않고, Lambda에 들어 있는 boto3 말고는 다른 패키지도 쓰지 않는다.
"""

import base64
import datetime
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

# 서명 URL은 리전 엔드포인트(<버킷>.s3.<리전>.amazonaws.com)로 만든다. 기본 클라이언트는 전역 엔드포인트
# (<버킷>.s3.amazonaws.com)로 서명해, 새로 만든 서울 버킷에서 "region is wrong; expecting us-east-1"(400)이 났다(12/20).
_REGION = os.environ.get("AWS_REGION", "ap-northeast-2")
s3 = boto3.client(
    "s3",
    region_name=_REGION,
    endpoint_url=f"https://s3.{_REGION}.amazonaws.com",
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)
sm = boto3.client("secretsmanager")
BUCKET = os.environ["BUNDLE_BUCKET"]
TTL = int(os.environ.get("URL_TTL_SECONDS", "300"))
SIGNALS_PREFIX = os.environ.get("SIGNALS_PREFIX", "signals/")
CONSENT_PREFIX = os.environ.get("CONSENT_PREFIX", "consent/")

SIGNAL_FIELDS = {"business_no", "item_name", "spec", "evidence", "base_month"}
SPEC_FIELDS = {"axis", "value"}  # unit은 있어도 되고 없어도 된다
EVIDENCE_TYPES = {"goods_received"}  # 입고 완료
# 하나라도 있으면 요청 전체를 거부한다(고객사 거래 정보는 중앙으로 올리지 않는다)
FORBIDDEN_FIELDS = {
    "customer_name",
    "customer_id",
    "internal_item_name",
    "item_code",
    "quantity",
    "unit_price",
    "due_date",
    "transaction_date",
    "po_number",
}
MAX_SIGNALS = 500
MAX_SPECS = 10
MAX_BODY_BYTES = 256 * 1024
KST = datetime.timezone(datetime.timedelta(hours=9))
BUSINESS_NO = re.compile(r"[0-9]{10}")
# 0000년은 PostgreSQL date에 없다
BASE_MONTH = re.compile(r"(?!0000)[0-9]{4}-(0[1-9]|1[0-2])")
CONSENT_FIELDS = {"request_id", "action", "requested_at"}
CONSENT_STATUS = {"GRANT": "GRANTED", "REVOKE": "REVOKED"}
UUID_TEXT = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# 시간대가 꼭 있어야 한다
ISO_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}([.,][0-9]+)?)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)"
)
KEYS_TTL_SECONDS = 300  # 고객사 키를 지우면 이 시간 안에 적용된다

_keys = None
_keys_loaded_at = 0.0
_ref_key = None


def _customer_keys():
    global _keys, _keys_loaded_at
    if _keys is None or time.monotonic() - _keys_loaded_at > KEYS_TTL_SECONDS:
        raw = (
            sm.get_secret_value(SecretId=os.environ["CUSTOMER_KEYS_SECRET"]).get("SecretString")
            or "{}"
        )
        _keys = json.loads(raw)
        _keys_loaded_at = time.monotonic()
    return _keys


def _customer_ref(cid):
    """고객사 ID 대신 S3에 남기는 가명. 키를 바꾸면 같은 고객사가 둘로 세어지므로 바꾸지 않는다."""
    global _ref_key
    if _ref_key is None:
        # 값이 아직 없으면 오류로 멈춘다. 빈 키로 가명을 만들지 않는다
        secret = sm.get_secret_value(SecretId=os.environ["CUSTOMER_REF_HMAC_SECRET"])
        _ref_key = secret["SecretString"].encode("utf-8")
    return hmac.new(_ref_key, cid.encode("utf-8"), hashlib.sha256).hexdigest()


def _resp(code, body):
    return {
        "statusCode": code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def _authorized_customer(headers):
    cid, key = headers.get("x-customer-id", ""), headers.get("x-customer-key", "")
    want = _customer_keys().get(cid)
    got = hashlib.sha256(key.encode()).hexdigest()
    if not cid or not want or not hmac.compare_digest(want, got):
        return None
    return cid


def _read_manifest():
    """S3의 manifest.json. 아직 없으면 None."""
    try:
        body = s3.get_object(Bucket=BUCKET, Key="manifest.json")["Body"].read()
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        # 역할에 버킷 목록 권한이 없어, 없는 파일도 S3가 AccessDenied로 답한다
        if code not in {"NoSuchKey", "AccessDenied"}:
            raise
        log.warning(json.dumps({"manifest": code}))
        return None
    return json.loads(body)


def _signed_url(key):
    return s3.generate_presigned_url(
        "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=TTL
    )


def _get_manifest():
    # 없는 파일의 주소를 주면 고객사는 S3의 403만 본다. 먼저 읽어 보고 없으면 404로 알린다
    if _read_manifest() is None:
        return _resp(404, {"error": "no bundle"})
    return _resp(200, {"manifest_url": _signed_url("manifest.json"), "expires_in": TTL})


def _listed_keys(manifest):
    """목록에 적힌 파일 키. 형식은 contracts/bundle-manifest.md."""
    payload = json.loads(base64.b64decode(manifest["payload"]))
    entries = list(payload["schemas"])
    for dataset in payload["datasets"].values():
        entries += [dataset["full"], *dataset["deltas"]]
    return {entry["key"] for entry in entries}


def _get_file(event):
    key = (event.get("queryStringParameters") or {}).get("key")
    manifest = _read_manifest() if key else None
    if manifest is None or key not in _listed_keys(manifest):
        return _resp(403, {"error": "forbidden"})
    return _resp(200, {"file_url": _signed_url(key), "expires_in": TTL})


def _forbidden_keys(value):
    """중첩된 곳까지 금지 필드 이름을 찾는다."""
    found = set()
    if isinstance(value, dict):
        found |= FORBIDDEN_FIELDS & set(value)
        for v in value.values():
            found |= _forbidden_keys(v)
    elif isinstance(value, list):
        for v in value:
            found |= _forbidden_keys(v)
    return found


def _text(value):
    """중앙 DB에 저장할 수 있는, 비어 있지 않은 문자열인지 본다. 길이는 본문 크기로만 막는다."""
    # PostgreSQL의 text와 jsonb는 NUL을 저장하지 못한다. 지우면 원문이 바뀌므로 거부한다
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # "\\ud800"처럼 짝이 없는 문자는 저장할 수 없다
        return False
    return True


def _spec_value(value):
    """규격 값이면 True. 8과 "8", 1과 true는 서로 다른 값이라 형을 바꾸지 않는다."""
    if isinstance(value, float):
        return math.isfinite(value)  # json.loads는 NaN, Infinity를 받고 1e999를 무한대로 읽는다
    return isinstance(value, (bool, int)) or _text(value)


def _clean_spec(spec):
    """[{axis, value, unit?}]를 다듬는다. 틀리면 None. 규격이 없으면 빈 목록이다."""
    if not isinstance(spec, list) or len(spec) > MAX_SPECS:
        return None
    clean = []
    for item in spec:
        if not isinstance(item, dict) or set(item) - {"unit"} != SPEC_FIELDS:
            return None
        axis, value, unit = item["axis"], item["value"], item.get("unit")
        if not _text(axis) or not _spec_value(value) or not (unit is None or _text(unit)):
            return None
        clean.append(
            {
                "axis": axis.strip(),
                "value": value.strip() if isinstance(value, str) else value,
                "unit": None if unit is None else unit.strip(),
            }
        )
    if len({item["axis"] for item in clean}) != len(clean):
        return None
    return clean


def _validate_signals(payload, now):
    """다섯 필드만 남았는지 확인한다. 문제가 있으면 (None, 이유)를 돌려준다."""
    forbidden = _forbidden_keys(payload)
    if forbidden:
        return None, f"금지 필드가 있어 전체를 거부한다: {', '.join(sorted(forbidden))}"
    if not isinstance(payload, dict) or set(payload) != {"signals"}:
        return None, "본문은 signals 하나만 담아야 한다"
    signals = payload["signals"]
    if not isinstance(signals, list) or not 1 <= len(signals) <= MAX_SIGNALS:
        return None, f"signals는 1~{MAX_SIGNALS}개 목록이어야 한다"
    this_month = f"{now.astimezone(KST):%Y-%m}"
    clean = []
    for i, s in enumerate(signals):
        if not isinstance(s, dict) or set(s) != SIGNAL_FIELDS:
            return (
                None,
                f"signals[{i}]: 필드는 {', '.join(sorted(SIGNAL_FIELDS))} 다섯 개만 쓴다",
            )
        bno = s["business_no"]
        if not isinstance(bno, str) or not BUSINESS_NO.fullmatch(bno.replace("-", "")):
            return None, f"signals[{i}].business_no: 사업자번호 10자리여야 한다"
        if not _text(s["item_name"]):
            return None, f"signals[{i}].item_name: NUL이 없고 비어 있지 않은 문자열이어야 한다"
        spec = _clean_spec(s["spec"])
        if spec is None:
            return (
                None,
                f"signals[{i}].spec: [{{axis, value, unit?}}] 목록, {MAX_SPECS}개까지, "
                "축은 겹치지 않고 value는 문자열·숫자·불리언, 글자에는 NUL이 없어야 한다",
            )
        if not isinstance(s["evidence"], str) or s["evidence"] not in EVIDENCE_TYPES:
            return (
                None,
                f"signals[{i}].evidence: {', '.join(sorted(EVIDENCE_TYPES))}(입고 완료)만 받는다",
            )
        month = s["base_month"]
        if not isinstance(month, str) or not BASE_MONTH.fullmatch(month) or month > this_month:
            return None, f"signals[{i}].base_month: YYYY-MM 형식, 0001년부터 이번 달까지여야 한다"
        clean.append(
            {
                "business_no": bno.replace("-", ""),
                # ERP 품목명 원문. 공백도 자모도 바꾸지 않는다. 비교는 배치가 한다
                "item_name": s["item_name"],
                "spec": spec,
                "evidence": s["evidence"],
                "base_month": month,
            }
        )
    return clean, None


def _validate_consent(payload, _now):
    """다듬은 동의 기록을 돌려준다. 문제가 있으면 (None, 이유)를 돌려준다."""
    if not isinstance(payload, dict) or set(payload) != CONSENT_FIELDS:
        return None, f"필드는 {', '.join(sorted(CONSENT_FIELDS))} 세 개만 쓴다"
    request_id, action, requested_at = (
        payload[k] for k in ("request_id", "action", "requested_at")
    )
    # S3 키가 되므로 표준 모양만 받는다
    if not isinstance(request_id, str) or not UUID_TEXT.fullmatch(request_id.lower()):
        return None, "request_id: UUID여야 한다"
    if not isinstance(action, str) or action not in CONSENT_STATUS:
        return None, f"action: {', '.join(CONSENT_STATUS)} 가운데 하나여야 한다"
    try:
        if not isinstance(requested_at, str) or not ISO_TIME.fullmatch(requested_at):
            raise ValueError
        when = datetime.datetime.fromisoformat(requested_at).astimezone(datetime.UTC)
    except (ValueError, OverflowError):  # 없는 날짜, UTC로 바꾸면 범위를 넘는 시각
        return None, "requested_at: 시간대가 있는 ISO 8601 시각이어야 한다"
    return {
        "request_id": request_id.lower(),
        "action": action,
        "requested_at": when.isoformat(),
    }, None


def _post(event, cid, validate, store):
    """본문을 읽고 검사한 뒤 저장한다. 검사에 걸리면 아무것도 저장하지 않는다."""
    raw = event.get("body") or ""
    now = datetime.datetime.now(datetime.UTC)
    try:
        body = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode("utf-8")
        if len(body) > MAX_BODY_BYTES:
            return _resp(413, {"error": "too large"})
        clean, reason = validate(json.loads(body.decode("utf-8")), now)
    except (ValueError, RecursionError):  # base64·UTF-8·JSON 오류, 지나치게 깊은 중첩
        return _resp(400, {"error": "invalid json"})
    if clean is None:
        return _resp(400, {"error": "rejected", "reason": reason})
    return store(event, cid, clean, now)


def _store_signals(event, cid, signals, now):
    # 요청마다 파일 하나. 다시 온 신호도 그대로 남기고, 중복은 수집 배치가 셀 때 없앤다.
    # 고객사는 경로의 가명으로만 구분한다. 고객사 ID는 S3에 남기지 않는다
    request_id = (event.get("requestContext") or {}).get("requestId") or uuid.uuid4().hex
    day = f"{now.astimezone(KST):%Y-%m-%d}"
    s3.put_object(
        Bucket=BUCKET,
        Key=f"{SIGNALS_PREFIX}{_customer_ref(cid)}/{day}/{request_id}.json",
        Body=json.dumps(
            {"received_at": now.isoformat(), "signals": signals}, ensure_ascii=False
        ).encode("utf-8"),
        ContentType="application/json",
    )
    return _resp(202, {"received": len(signals)})


def _put_once(key, body):
    """없을 때만 쓴다(S3 조건부 쓰기). 이미 있으면 덮지 않고 False."""
    for attempt in range(2):
        try:
            s3.put_object(
                Bucket=BUCKET,
                Key=key,
                Body=json.dumps(body).encode("utf-8"),
                ContentType="application/json",
                IfNoneMatch="*",
            )
            return True
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            if code == "PreconditionFailed":
                return False
            # 같은 키를 동시에 쓰면 S3가 409를 준다. 한 번 더 해 보고, 그래도 안 되면 5xx로 끝낸다.
            # 이것을 409로 돌려주면 고객사가 내용이 다르다고 오해한다
            if code != "ConditionalRequestConflict" or attempt == 1:
                raise


def _store_consent(_event, cid, consent, now):
    """request_id마다 처음 한 번만 저장한다. 현재 동의 상태는 배치가 정한다."""
    key = f"{CONSENT_PREFIX}{consent['request_id']}.json"
    record = {**consent, "customer_ref": _customer_ref(cid)}
    if not _put_once(key, {**record, "received_at": now.isoformat()}):
        saved = json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
        if any(saved[k] != v for k, v in record.items()):
            return _resp(409, {"error": "conflict"})
    return _resp(202, {"status": CONSENT_STATUS[consent["action"]]})


def _route(event, method, path):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    cid = _authorized_customer(headers)
    if cid is None:
        return None, _resp(401, {"error": "unauthorized"})
    if method == "GET" and path == "/manifest":
        return cid, _get_manifest()
    if method == "GET" and path == "/files":
        return cid, _get_file(event)
    if method == "POST" and path == "/signals":
        return cid, _post(event, cid, _validate_signals, _store_signals)
    if method == "POST" and path == "/signals/consent":
        return cid, _post(event, cid, _validate_consent, _store_consent)
    return cid, _resp(404, {"error": "not found"})


def handler(event, _context):
    method = ((event.get("requestContext") or {}).get("http") or {}).get("method", "GET")
    path = event.get("rawPath", "/")
    cid, response = _route(event, method, path)
    # 키, 신호와 동의 내용(request_id 포함), 서명 URL은 남기지 않는다
    log.info(
        json.dumps(
            {"customer": cid, "method": method, "path": path, "status": response["statusCode"]}
        )
    )
    return response
