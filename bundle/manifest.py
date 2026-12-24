"""묶음 목록(manifest) 만들기와 서명. 형식은 contracts/bundle-manifest.md."""

import base64
import hashlib
import json
from datetime import UTC, datetime

ALGORITHM = "ECDSA_SHA_256"


class ManifestError(Exception):
    """이미 올린 manifest를 읽을 수 없다."""


def build_payload(
    *, bundle_version: int, created_at: datetime, schemas: list[dict], datasets: dict[str, dict]
) -> bytes:
    payload = {
        "bundle_version": bundle_version,
        "created_at": created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schemas": schemas,
        "datasets": datasets,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def sign(kms, key_id: str, payload: bytes) -> bytes:
    """서명한 목록(manifest.json 내용)을 돌려준다."""
    # 원문으로 서명하면 크기 제한(4KB)에 걸리므로 다이제스트로 서명한다
    answer = kms.sign(
        KeyId=key_id,
        Message=hashlib.sha256(payload).digest(),
        MessageType="DIGEST",
        SigningAlgorithm=ALGORITHM,
    )
    manifest = {
        "payload": base64.b64encode(payload).decode(),
        "signature": {
            "alg": ALGORITHM,
            "key_id": answer["KeyId"],
            "value": base64.b64encode(answer["Signature"]).decode(),
        },
    }
    return json.dumps(manifest, indent=2).encode("utf-8")


def last_version(dataset: dict) -> int:
    """데이터셋의 지금 버전. 변경분이 있으면 마지막 변경분의 버전이다."""
    return (dataset["deltas"] or [dataset["full"]])[-1]["version"]


def read_payload(manifest: bytes) -> dict:
    """이미 올린 목록의 안쪽. 이어서 쓸 값(번호, 데이터셋)이 맞는 모양인지 본다."""
    try:
        payload = json.loads(base64.b64decode(json.loads(manifest)["payload"], validate=True))
        versions = [payload["bundle_version"], *map(last_version, payload["datasets"].values())]
        schemas = payload["schemas"]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ManifestError("이미 올린 manifest를 읽을 수 없다") from error
    if not isinstance(schemas, list) or any(type(v) is not int or v < 1 for v in versions):
        raise ManifestError("이미 올린 manifest의 번호나 스키마 목록이 틀리다")
    return payload
