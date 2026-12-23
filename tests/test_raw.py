import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from collector.raw import RawStore


@pytest.fixture
def s3(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test")
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    with mock_aws():
        client = boto3.client("s3", region_name="ap-northeast-2")
        client.create_bucket(
            Bucket="raw", CreateBucketConfiguration={"LocationConstraint": "ap-northeast-2"}
        )
        client.put_bucket_versioning(Bucket="raw", VersioningConfiguration={"Status": "Enabled"})
        yield client


def versions(s3):
    return len(s3.list_object_versions(Bucket="raw").get("Versions", []))


def test_same_content_is_not_written_again(s3):
    store = RawStore(s3, "raw")
    page = ("homepage", "1248100998", "https://a.example/제품?p=1")
    first = store.save(*page, b"one", "text/html")
    again = store.save(*page, b"one", "text/html")
    assert (first.changed, again.changed) == (True, False)
    assert versions(s3) == 1

    changed = store.save(*page, b"two", "text/html")
    assert changed.changed and changed.key == first.key
    assert versions(s3) == 2
    saved = s3.get_object(Bucket="raw", Key=first.key)
    assert (saved["Body"].read(), saved["ContentType"]) == (b"two", "text/html")


def test_labels_do_not_collide_and_can_be_long(s3):
    store = RawStore(s3, "raw")
    keys = {store.save("nts", "all", label, b"x", "").key for label in ("가", "나", "나" * 2000)}
    assert len(keys) == 3


@pytest.mark.parametrize("segment", ["", "../x", "a/b", "A", "가"])
def test_rejects_unsafe_segments(s3, segment):
    with pytest.raises(ValueError):
        RawStore(s3, "raw").save(segment, "a", "l", b"", "")


def test_other_s3_errors_are_not_hidden(s3):
    with pytest.raises(ClientError):
        RawStore(s3, "missing").save("a", "b", "l", b"x", "")
