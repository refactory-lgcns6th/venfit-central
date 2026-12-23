"""AWS 대용 서버에 버킷과 서명 키를 만든다. 여러 번 돌려도 된다. 진짜 AWS에는 쓰지 않는다."""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.clients import aws_client  # noqa: E402
from common.config import load_settings  # noqa: E402


def is_local(endpoint: str) -> bool:
    return urlsplit(endpoint).hostname in {"127.0.0.1", "localhost"}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if not is_local(os.environ.get("AWS_ENDPOINT_URL", "")):
        print("AWS_ENDPOINT_URL이 내 컴퓨터가 아니라 멈춘다")
        return 1
    settings = load_settings(os.environ)

    s3 = aws_client(settings, "s3")
    existing = {bucket["Name"] for bucket in s3.list_buckets()["Buckets"]}
    for bucket in (settings.raw_bucket, settings.bundle_bucket):
        if bucket not in existing:
            s3.create_bucket(
                Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": settings.region}
            )

    # 진짜 키와 같은 종류(venfit-infra-central kms.tf)
    kms = aws_client(settings, "kms")
    aliases = {a["AliasName"] for a in kms.list_aliases()["Aliases"]}
    if settings.signing_key_id not in aliases:
        key = kms.create_key(KeyUsage="SIGN_VERIFY", KeySpec="ECC_NIST_P256")
        kms.create_alias(AliasName=settings.signing_key_id, TargetKeyId=key["KeyMetadata"]["KeyId"])
    print("버킷과 서명 키 준비 완료")
    return 0


if __name__ == "__main__":
    sys.exit(main())
