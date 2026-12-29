"""검증한 업체 판본에 변경분만 이어 붙인다. 전체본 발행은 별도 명령이다."""

import base64
import hashlib
import json
import logging
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from botocore import exceptions as aws

from bundle.delta import write_vendor_delta
from bundle.manifest import ALGORITHM, ManifestError, build_payload, read_payload, sign
from bundle.restore import restore
from bundle.run import MANIFEST_KEY, BundleError, write_vendor_tar
from bundle.tables import TablesError, load_tables
from common.clients import LockedError, advisory_lock, aws_client, connect_db
from common.retry import retry

log = logging.getLogger(__name__)
CONTRACT = "v6.0"


class _RetryableRequest(BundleError):
    """개별 요청 대신 목록 확인부터 재시도할 오류."""


def _verified(raw, kms, key_id):
    try:
        envelope = json.loads(raw)
        signature = envelope["signature"]
        payload = base64.b64decode(envelope["payload"], validate=True)
        value = base64.b64decode(signature["value"], validate=True)
        if signature["alg"] != ALGORITHM or not signature["key_id"]:
            raise ManifestError("목록 서명 정보가 틀리다")
    except (ValueError, KeyError, TypeError) as error:
        raise ManifestError("목록 서명을 읽을 수 없다") from error
    result = kms.verify(
        KeyId=key_id,
        Message=hashlib.sha256(payload).digest(),
        MessageType="DIGEST",
        SigningAlgorithm=ALGORITHM,
        Signature=value,
    )
    if not result["SignatureValid"] or result["KeyId"] != signature["key_id"]:
        raise ManifestError("목록 서명 검증 실패")
    return read_payload(raw)


def _download(s3, bucket, key, path):
    digest = hashlib.sha256()
    with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as stream, path.open("wb") as file:
        while block := stream.read(1024 * 1024):
            file.write(block)
            digest.update(block)
    return digest.hexdigest()


def _baseline(s3, bucket, vendor, tables, root):
    if not isinstance(vendor, dict) or not isinstance(vendor.get("deltas"), list):
        raise BundleError("직전 업체 목록이 없다")
    full = vendor.get("full")
    number = full.get("version") if isinstance(full, dict) else None
    if type(number) is not int or number < 1:
        raise BundleError("전체본 번호가 틀리다")
    base = root / "base.tar"
    for index, entry in enumerate([full, *vendor["deltas"]]):
        kind = "delta" if index else "full"
        version = number + index
        key = f"vendor/{kind}-v{version}.tar"
        if (
            not isinstance(entry, dict)
            or type(entry.get("version")) is not int
            or entry["version"] != version
            or entry.get("key") != key
        ):
            raise BundleError("업체 판본 번호나 경로가 이어지지 않는다")
        path = root / "input.tar" if index else base
        if _download(s3, bucket, key, path) != entry.get("sha256"):
            raise BundleError(f"{key} 해시 불일치")
        if index:
            target = root / "next.tar"
            restore(base, path, target, tables)
            target.replace(base)
            path.unlink()
    return base, number + len(vendor["deltas"]) + 1


def _store(s3, bucket, key, path, sha):
    try:
        with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
            digest = hashlib.sha256()
            while block := body.read(1024 * 1024):
                digest.update(block)
            if digest.hexdigest() != sha:
                raise BundleError("같은 경로에 다른 변경분이 있다")
    except s3.exceptions.NoSuchKey:
        with path.open("rb") as file:
            s3.put_object(Bucket=bucket, Key=key, Body=file, IfNoneMatch="*")


def publish_delta(conn, s3, kms, *, bucket, key_id, tables, previous_contract):
    """같은 DB 스냅샷으로 재시도한다. 목록의 저장 응답이 유실되면 서명한 원본과 대조한다."""
    if previous_contract != CONTRACT or not tables:
        raise BundleError("직전 배포 계약이나 배포 표를 확인해야 한다")
    with advisory_lock(conn, "bundle"), TemporaryDirectory() as directory:
        root = Path(directory)
        etag = signed = result = None

        def attempt():
            nonlocal etag, signed, result
            answer = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
            with closing(answer["Body"]) as body:
                raw = body.read()
            payload = _verified(raw, kms, key_id)
            vendor = payload["datasets"].get("vendor")
            if etag is None:
                etag = answer["ETag"]
            elif etag != answer["ETag"] and raw != signed:
                raise BundleError("발행 중 목록이 바뀌었다")
            base, version = _baseline(s3, bucket, vendor, tables, root)
            if raw == signed:
                return payload["bundle_version"]
            if result is None:
                current, _ = write_vendor_tar(conn, tables, root)
                result = write_vendor_delta(
                    base,
                    current,
                    tables,
                    root,
                    previous_contract=previous_contract,
                    current_contract=CONTRACT,
                    version=version,
                )
            if result is None:
                return None
            path, sha = result
            key = f"vendor/{path.name}"
            vendor["deltas"].append({"version": version, "key": key, "sha256": sha})
            number = payload["bundle_version"] + 1
            if signed is None:
                updated = build_payload(
                    bundle_version=number,
                    created_at=datetime.now(UTC),
                    schemas=payload["schemas"],
                    datasets=payload["datasets"],
                )
                signed = sign(kms, key_id, updated)
            _store(s3, bucket, key, path, sha)
            s3.put_object(
                Bucket=bucket,
                Key=MANIFEST_KEY,
                Body=signed,
                IfMatch=etag,
                ContentType="application/json",
            )
            return number

        def checked():
            try:
                return attempt()
            except aws.ClientError as error:
                status = error.response["ResponseMetadata"]["HTTPStatusCode"]
                code = error.response["Error"]["Code"]
                reason = f"{error.operation_name} 요청 실패 ({code})"
                if (
                    status >= 500
                    or status == 429
                    or code in ("SlowDown", "RequestTimeout", "ThrottlingException")
                ):
                    raise _RetryableRequest(reason) from error
                raise BundleError(reason) from error

        return retry(
            checked,
            on=(
                _RetryableRequest,
                TimeoutError,
                ConnectionError,
                aws.ConnectionError,
                aws.HTTPClientError,
                aws.IncompleteReadError,
            ),
        )


def run(settings, previous_contract):
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        # 개별 PUT을 자동 반복하지 않고 목록과 파일부터 다시 확인한다.
        with connect_db(settings.db, autocommit=True) as conn:
            number = publish_delta(
                conn,
                aws_client(settings, "s3", max_retries=0),
                aws_client(settings, "kms", max_retries=0),
                bucket=settings.bundle_bucket,
                key_id=settings.signing_key_id,
                tables=load_tables(),
                previous_contract=previous_contract,
            )
    except (BundleError, LockedError, ManifestError, TablesError) as error:
        log.error(str(error))
        return False
    except Exception as error:
        log.error("업체 변경분 발행 중단", extra={"error": type(error).__name__})
        return False
    if number is None:
        log.info("업체 정보가 바뀌지 않아 묶음을 새로 내지 않는다")
    else:
        log.info("업체 변경분을 올렸다", extra={"version": number})
    return True
