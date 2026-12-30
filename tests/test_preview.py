import hashlib
import json
from functools import partial
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws
from test_delta import CONFIG, NEW, OLD

from bundle.manifest import ManifestError
from bundle.preview import preview_vendor
from bundle.publish import publish_delta
from bundle.run import MANIFEST_KEY, BundleError, publish_vendor, write_vendor_tar
from bundle.tables import load_tables
from common import cli


def db(rows):
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchmany.side_effect = [rows, [], []]
    return conn


@pytest.fixture
def job(tmp_path):
    path = tmp_path / "tables.toml"
    path.write_text(CONFIG, encoding="utf8")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="preview-test")
        kms = MagicMock()
        kms.sign.side_effect = lambda **kw: dict(KeyId="trusted", Signature=kw["Message"])
        kms.verify.side_effect = lambda **kw: dict(
            KeyId="trusted", SignatureValid=kw["Signature"] == kw["Message"]
        )
        yield s3, kms, dict(bucket="preview-test", key_id="trusted", tables=load_tables(path))


def test_preview_matches_full_and_delta(job, tmp_path, monkeypatch):
    s3, kms, opts = job
    check = partial(preview_vendor, s3=s3, kms=kms, **opts)

    def preview(rows, **mode):
        conn = db(rows)
        with monkeypatch.context() as patch:
            requests = []
            original = s3._make_api_call

            def only_read(operation, args):
                requests.append(operation)
                assert operation == "GetObject"
                return original(operation, args)

            patch.setattr(s3, "_make_api_call", only_read)
            signed = kms.sign.call_count
            result = check(conn, **mode)
            assert requests
            assert kms.sign.call_count == signed
        assert any("read only" in str(c.args[0]) for c in conn.execute.call_args_list)
        return result

    first = preview(OLD, initial=True)
    assert first[0] == 1 and first[2] == "initial"
    assert publish_vendor(db(OLD), s3, kms, **opts) == 1
    data = s3.get_object(Bucket=opts["bucket"], Key="vendor/full-v1.tar")["Body"].read()
    assert first[1] == hashlib.sha256(data).hexdigest()
    mode = dict(previous_contract="v6.0")
    assert preview(OLD, **mode) == (1, first[1], "unchanged")
    _, digest = write_vendor_tar(db(NEW), opts["tables"], tmp_path)
    assert preview(NEW, **mode) == (2, digest, "changed")
    assert publish_delta(db(NEW), s3, kms, **opts, **mode) == 2
    assert preview(NEW, **mode) == (2, digest, "unchanged")


def test_closed_on_missing_corrupt_or_wrong_mode(job):
    s3, kms, opts = job
    check = partial(preview_vendor, db(NEW), s3, kms, **opts)
    with pytest.raises(BundleError, match="누락"):
        check(previous_contract="v6.0")
    assert publish_vendor(db(OLD), s3, kms, **opts) == 1
    for mode in [
        {},
        dict(initial=True),
        dict(previous_contract="v5.6"),
        dict(initial=True, previous_contract="v6.0"),
    ]:
        with pytest.raises(BundleError):
            check(**mode)
    for key in ["vendor/full-v1.tar", MANIFEST_KEY]:
        s3.put_object(Bucket=opts["bucket"], Key=key, Body=b"bad")
        with pytest.raises((BundleError, ManifestError)):
            check(previous_contract="v6.0")


def test_cli_result(job, env, monkeypatch, capsys):
    s3, kms, opts = job
    env["BUNDLE_BUCKET"] = opts["bucket"]
    monkeypatch.setattr(cli.os, "environ", env)
    conn = MagicMock()
    conn.return_value.__enter__.return_value = db(OLD)
    monkeypatch.setattr(cli.preview, "connect_db", conn)
    monkeypatch.setattr(cli.preview, "load_tables", lambda: opts["tables"])
    monkeypatch.setattr(
        cli.preview, "aws_client", lambda _, service: {"s3": s3, "kms": kms}[service]
    )
    assert cli.main(["bundle-preview", "--initial"]) == 0
    entry = json.loads(capsys.readouterr().out.splitlines()[-2])
    assert entry["status"] == "initial" and entry["vendor_version"] == 1
    assert len(entry["vendor_sha256"]) == 64
    assert cli.main(["bundle-preview", "--previous-contract", "v6.0"]) == 1
    assert "vendor_sha256" not in capsys.readouterr().out
