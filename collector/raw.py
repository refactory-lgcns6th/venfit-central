"""수집한 원문을 S3 raw 버킷에 둔다.

같은 자리에 덮어쓴다. 직전 원문은 버킷의 버전 관리가 30일 동안 남긴다(venfit-infra-central s3.tf).
"""

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import quote

from botocore.exceptions import ClientError

_SEGMENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class RawObject:
    key: str
    sha256: str
    changed: bool  # 지난번과 내용이 같으면 False. 다시 처리하지 않아도 된다


class RawStore:
    def __init__(self, s3, bucket: str):
        self._s3 = s3
        self._bucket = bucket

    def save(
        self, source: str, entity: str, label: str, body: bytes, content_type: str
    ) -> RawObject:
        """source: 출처(예: nts), entity: 업체나 묶음(예: 사업자번호), label: 그 안에서 원문 하나의 이름.

        label에는 페이지 주소나 요청 조건을 넣는다. S3에 그대로 남으므로 API 키를 넣지 않는다.
        """
        for segment in (source, entity):
            if not _SEGMENT.fullmatch(segment):
                raise ValueError(f"영문 소문자, 숫자, -, _만 쓸 수 있다: {segment!r}")
        name = hashlib.sha256(label.encode("utf-8")).hexdigest()
        key = f"{source}/{entity}/{name}"
        digest = hashlib.sha256(body).hexdigest()
        if self._saved_digest(key) == digest:
            return RawObject(key, digest, changed=False)
        self._s3.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=body,
            ContentType=content_type or "application/octet-stream",
            # 메타데이터는 ASCII만, 모두 합쳐 2KB까지다
            Metadata={"sha256": digest, "label": quote(label, safe="/:?&=")[:1024]},
        )
        return RawObject(key, digest, changed=True)

    def _saved_digest(self, key: str) -> str | None:
        try:
            head = self._s3.head_object(Bucket=self._bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return None
            raise
        return head["Metadata"].get("sha256")
