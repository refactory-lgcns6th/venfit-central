"""묶음 목록(manifest) 만들기와 서명. 형식은 contracts/bundle-manifest.md."""

import base64
import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

FORMAT = "venfit-bundle-manifest"
FORMAT_VERSION = 0
ALGORITHM = "ECDSA_SHA_256"


class ManifestError(Exception):
    """이미 올린 manifest를 읽을 수 없다."""


@dataclass(frozen=True)
class BundleFile:
    key: str
    table: str
    kind: Literal["upsert", "delete"]
    rows: int
    bytes: int
    sha256: str


def build_payload(
    *,
    version: int,
    previous_version: int | None,
    mirror_schema: str,
    files: Sequence[BundleFile],
    created_at: datetime,
) -> bytes:
    """previous_version이 None이면 전체 스냅샷, 있으면 그 번호에 이어 붙는 변경분이다."""
    payload = {
        "version": version,
        "previous_version": previous_version,
        "type": "snapshot" if previous_version is None else "delta",
        "created_at": created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mirror_schema": mirror_schema,
        "files": [asdict(f) for f in files],
        "deleted_count": sum(f.rows for f in files if f.kind == "delete"),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def sign(kms, key_id: str, payload: bytes) -> bytes:
    """서명한 봉투(manifest.json 내용)를 돌려준다."""
    # 원문으로 서명하면 크기 제한(4KB)에 걸리므로 다이제스트로 서명한다
    answer = kms.sign(
        KeyId=key_id,
        Message=hashlib.sha256(payload).digest(),
        MessageType="DIGEST",
        SigningAlgorithm=ALGORITHM,
    )
    envelope = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "payload": base64.b64encode(payload).decode(),
        "key_id": answer["KeyId"],
        "signing_algorithm": ALGORITHM,
        "signature": base64.b64encode(answer["Signature"]).decode(),
    }
    return json.dumps(envelope, indent=2).encode("utf-8")


def read_version(envelope: bytes) -> int:
    try:
        data = json.loads(envelope)
        if (data["format"], data["format_version"]) != (FORMAT, FORMAT_VERSION):
            raise ManifestError("이미 올린 manifest의 형식 버전이 다르다")
        version = json.loads(base64.b64decode(data["payload"], validate=True))["version"]
    except (ValueError, KeyError, TypeError) as error:
        raise ManifestError("이미 올린 manifest를 읽을 수 없다") from error
    if type(version) is not int or version < 1:
        raise ManifestError("이미 올린 manifest의 번호가 틀리다")
    return version
