"""발행 전에 검수할 업체 전체본의 판본과 SHA-256을 계산한다."""

import hashlib
import json
import logging
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from bundle.delta import write_vendor_delta
from bundle.publish import CONTRACT, _baseline, _verified
from bundle.run import MANIFEST_KEY, BundleError, _store, write_vendor_tar
from bundle.tables import load_tables
from common.clients import advisory_lock, aws_client, connect_db

log = logging.getLogger(__name__)


def preview_vendor(conn, s3, kms, *, bucket, key_id, tables, initial=False, previous_contract=None):
    if (
        not tables
        or type(initial) is not bool
        or (previous_contract is not None if initial else previous_contract != CONTRACT)
    ):
        raise BundleError("최초 공급 여부와 직전 배포 계약을 확인해야 한다")

    with advisory_lock(conn, "bundle"), TemporaryDirectory() as directory:
        root = Path(directory)
        try:
            answer = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
        except s3.exceptions.NoSuchKey as error:
            if not initial:
                raise BundleError("직전 목록 누락") from error
            _, digest = write_vendor_tar(conn, tables, root)
            return 1, digest, "initial"

        with closing(answer["Body"]) as body:
            if initial:
                raise BundleError("이미 발행한 목록이 있다")
            payload = _verified(body.read(), kms, key_id)
        base, version = _baseline(s3, bucket, payload["datasets"].get("vendor"), tables, root)
        current, digest = write_vendor_tar(conn, tables, root)
        change = write_vendor_delta(
            base,
            current,
            tables,
            root,
            previous_contract=previous_contract,
            current_contract=CONTRACT,
            version=version,
        )
        if change is None:
            return version - 1, digest, "unchanged"
        return version, digest, "changed"


def run(settings, initial, previous_contract, s3_prefix=None):
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        s3 = aws_client(settings, "s3")
        with connect_db(settings.db, autocommit=True) as conn:
            conn.read_only = True
            version, digest, status = preview_vendor(
                conn,
                s3,
                aws_client(settings, "kms"),
                bucket=settings.bundle_bucket,
                key_id=settings.signing_key_id,
                tables=load_tables(),
                initial=initial,
                previous_contract=previous_contract,
            )
        result = dict(vendor_version=version, vendor_sha256=digest, status=status)
        if s3_prefix is not None:
            with TemporaryDirectory() as directory:
                path = Path(directory) / "preview.json"
                raw = json.dumps(result, sort_keys=True).encode()
                path.write_bytes(raw)
                _store(
                    s3,
                    settings.raw_bucket,
                    f"{s3_prefix}/preview.json",
                    path,
                    hashlib.sha256(raw).hexdigest(),
                )
    except BundleError as error:
        log.error(str(error))
        return False
    except Exception as error:
        log.error("업체 판본 확인 중단", extra={"error": type(error).__name__})
        return False
    log.info("발행 전 업체 판본 확인", extra=result)
    return True
