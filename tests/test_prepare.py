import tarfile
from unittest.mock import MagicMock

import psycopg
import pyarrow.parquet as pq
import pytest
from psycopg.pq import TransactionStatus

from bundle.prepare import prepare_approved
from bundle.run import write_vendor_tar
from bundle.tables import load_tables
from common.clients import LockedError, advisory_lock, connect_db
from common.migrate import apply, load_migrations

LOCATIONS = {1: "p1", 2: '{"path":"offers.seller.name"}'}
TERM = "6f1c1e0a-3c55-4b0e-9d3e-0c8b1b1f2a10"


def approvals():
    ids = {t.name: [1] for t in load_tables() if t.name != "supply_summary"}
    ids.update(
        evidence=[1, 2],
        supply_relation=[2],
        business_registration=["0123456789"],
        expression=[TERM],
    )
    return ids


@pytest.fixture
def connection():
    conn = MagicMock(autocommit=True, broken=False)
    conn.info.transaction_status = TransactionStatus.IDLE
    return conn


@pytest.mark.parametrize(
    "changes",
    [
        {"vendor": [True]},
        {"vendor": [1, 1]},
        {"vendor": [1.0]},
        {"vendor": [None]},
        {"vendor": [2**63]},
        {"vendor": "1"},
        {"vendor": {}},
        {"business_registration": [123456789]},
        {"business_registration": ["０１２３４５６７８９"]},
        {"expression": ["unknown"]},
        {"expression": ["00000000-0000-0000-0000-000000000000"]},
        {"supply_summary": []},
        {"vendor_meta": []},
    ],
)
def test_reject_before_sql(connection, changes):
    with pytest.raises(ValueError):
        prepare_approved(connection, approvals() | changes, approved_locators=LOCATIONS)
    connection.execute.assert_not_called()


def test_empty_or_missing(connection):
    ids = approvals()
    del ids["site"]
    for invalid in (ids, None):
        with pytest.raises(ValueError, match="승인 표"):
            prepare_approved(connection, invalid, approved_locators=LOCATIONS)
    with pytest.raises(ValueError, match="전체"):
        prepare_approved(connection, {k: [] for k in approvals()}, approved_locators={})
    connection.execute.assert_not_called()


@pytest.mark.parametrize(
    "locations", [None, {}, {1: "p1"}, LOCATIONS | {3: "p3"}, {True: "p1", 2: "p2"}]
)
def test_exact_evidence_list(connection, locations):
    with pytest.raises(ValueError):
        prepare_approved(connection, approvals(), approved_locators=locations)
    connection.execute.assert_not_called()


@pytest.mark.parametrize(
    "unsafe",
    [
        None,
        " ",
        " \ufeff ",
        '{"review":"private"}',
        '{"role_review":{"memo":"private"}}',
        '{"items":[{"ReViEw_MeMo":"private"}]}',
        '{"items":[{"ReViEwS":["private"]}]}',
        '[{"nested":{"FACTS":[]}}]',
        '\ufeff{"review":0}',
        r'{"nested":{"rev\u0069ew":1},"nested":{}}',
        '{"invalid":"private"',
    ],
)
def test_reject_internal_fields_without_logging_values(connection, unsafe):
    with pytest.raises(ValueError) as error:
        prepare_approved(connection, approvals(), approved_locators=LOCATIONS | {1: unsafe})
    assert "private" not in str(error.value)
    connection.execute.assert_not_called()


def test_nested(connection):
    connection.info.transaction_status = TransactionStatus.INTRANS
    with pytest.raises(ValueError):
        prepare_approved(connection, approvals(), approved_locators=LOCATIONS)
    connection.execute.assert_not_called()


def test_inputs_frozen_before_lock(connection):
    ids, locations = approvals(), LOCATIONS.copy()

    def change_inputs():
        ids["vendor"].append(2)
        locations[1] = "changed"
        return (True,)

    connection.execute.return_value.fetchone.side_effect = change_inputs
    connection.execute.return_value.__iter__.return_value = [(1, "p1")]
    prepare_approved(connection, ids, approved_locators=locations)
    call = next(c for c in connection.execute.call_args_list if "refresh_approved" in c.args[0])
    assert call.args[1][0].obj == approvals()


@pytest.fixture
def ledger(database):
    with connect_db(database, autocommit=True) as conn:
        assert database.name.startswith("test_")
        apply(conn, load_migrations())
        conn.execute("""
            insert into venfit.processing_run(stage, started_at) values ('L4', now());
            insert into venfit.source(source_name) values ('합성');
            insert into venfit.listing(source_id, source_listing_key) values (1, 'L1');
            insert into venfit.product default values;
            insert into venfit.listing_item(listing_id, raw_item_name, product_id) values (1, '부품', 1);
            insert into venfit.evidence(source_id, s3_uri, captured_at, locator, listing_item_id)
                values (1, 's3://synthetic/a', now(), 'p1', 1),
                       (1, 's3://synthetic/b', now(), '{"path":"offers.seller.name"}', 1),
                       (1, 's3://synthetic/c', now(), '{"review":"private"}', 1);
            insert into venfit.vendor(vendor_name, run_id, evidence_id)
                values ('공개', 1, 1), ('미승인', 1, 3);
            insert into venfit.metadata_fact
                (vendor_id, meta_code, meta_version, subject_type, value, checked_at, evidence_id, run_id)
                values (1, 'company_name_en', 1, 'vendor', '"Demo"', now(), 1, 1);
            insert into venfit.business_registration values ('0123456789', 1, 1, 1);
            insert into venfit.business_status values (default, 1, 1, '0123456789', '합성', now());
            insert into venfit.site values (default, 1, '합성', true, 1, 1);
            insert into venfit.site_capability(run_id,evidence_id,site_id,process_name)
                values (1,1,1,'절삭');
            insert into venfit.certification(run_id,evidence_id,vendor_id,certification_type,
                certification_name,site_id) values (1,1,1,'합성','시험',1);
            insert into venfit.financial_record(run_id,evidence_id,vendor_id,period_start,
                period_end,amount_unit,revenue) values (1,1,1,'2025-01-01','2025-12-31','KRW',0);
            insert into venfit.graph_schema_version(version_tag,schema_data) values ('v1','{}');
            insert into venfit.product_spec values (default,1,1,'지름','8 mm','수치','{"value":8}',1,1);
            insert into venfit.source_vendor(source_id, vendor_id, raw_vendor_name)
                values (1, 1, '업체');
            insert into venfit.supply_relation(run_id,evidence_id,source_id,listing_id,
                listing_item_id,source_vendor_id,role_code,vendor_id)
                values (1,1,1,1,1,1,'manufacturer',1), (1,2,1,1,1,1,'seller',1);
        """)
        conn.execute(
            """
            insert into venfit.expression(term_id,source_id,expression_type,raw_text,context,definition)
            values (%s,1,'item','부품','{}','합성 정의')
        """,
            (TERM,),
        )
        yield conn


@pytest.mark.services
def test_review_matches_approved_snapshot(ledger, database, tmp_path, monkeypatch, env):
    from test_assets import MODEL
    from test_review import inputs, preview_log, write_plan

    from bundle import review
    from bundle.run import BundleError
    from common.config import load_settings

    source, plan, output = tmp_path / "source", tmp_path / "plan", tmp_path / "review"
    prepare_approved(ledger, approvals(), approved_locators=LOCATIONS)
    inputs(source, term=TERM, schema_id=1)
    events = preview_log()
    events[1]["vendor_sha256"] = write_vendor_tar(ledger, load_tables(), tmp_path)[1]
    write_plan(plan, events)
    settings = load_settings(dict(env, EMBEDDING_MODEL_ID=MODEL, EMBEDDING_DIMENSIONS="2"))
    monkeypatch.setattr(review, "connect_db", lambda _, **kw: connect_db(database, **kw))
    assert review.prepare(settings, plan, source, output)["vectors"] == 1
    before = (output / "review.json").read_bytes()
    prepare_approved(
        ledger, approvals() | {"supply_relation": [], "evidence": [1]}, approved_locators={1: "p1"}
    )
    with pytest.raises(BundleError, match="업체 전체본 변경"):
        review.prepare(settings, plan, source, tmp_path / "stale")
    assert not (tmp_path / "stale").exists()
    assert (output / "review.json").read_bytes() == before


@pytest.mark.services
def test_replay_withdrawal_and_role_evidence(ledger, tmp_path):
    ids = approvals()
    tables = load_tables()
    prepare_approved(ledger, ids, approved_locators=LOCATIONS)
    path, digest = write_vendor_tar(ledger, tables, tmp_path)
    with tarfile.open(path) as tar:
        assert tar.getnames() == [f"{t.name}.parquet" for t in tables]
        for table in tables:
            data = pq.ParquetFile(tar.extractfile(f"{table.name}.parquet"))
            assert data.schema_arrow == table.schema
            assert data.metadata.num_rows == len(ids.get(table.name, []))
            if table.name == "vendor":
                assert data.read()["vendor_name"].to_pylist() == ["공개"]
            if table.name == "business_registration":
                assert data.read()["registration_no"].to_pylist() == ["0123456789"]
            if table.name == "evidence":
                assert data.read()["locator"].to_pylist() == list(LOCATIONS.values())
            if table.name == "supply_relation":
                assert data.read(["role_code", "evidence_id"]).to_pylist() == [
                    {"role_code": "seller", "evidence_id": 2}
                ]
    prepare_approved(ledger, ids, approved_locators=LOCATIONS)
    assert write_vendor_tar(ledger, tables, tmp_path)[1] == digest
    prepare_approved(
        ledger, ids | {"supply_relation": [], "evidence": [1]}, approved_locators={1: "p1"}
    )
    assert ledger.execute("select count(*) from c02_wire.supply_relation").fetchone() == (0,)
    assert ledger.execute("select count(*) from venfit.supply_relation").fetchone() == (2,)
    assert ledger.execute("select count(*) from venfit.evidence").fetchone() == (3,)
    assert ledger.execute("select count(*) from c02_wire.evidence").fetchone() == (1,)


@pytest.mark.services
def test_failed_snapshot_preserves_previous_and_releases_lock(ledger, database, tmp_path):
    ids = approvals()
    tables = load_tables()
    prepare_approved(ledger, ids, approved_locators=LOCATIONS)
    _, digest = write_vendor_tar(ledger, tables, tmp_path)
    for changes, error in [
        ({"metadata_fact": [99]}, psycopg.errors.RaiseException),
        ({"vendor": [99]}, psycopg.errors.RaiseException),
        ({"source_vendor": []}, psycopg.errors.ForeignKeyViolation),
        ({"vendor": [1, 1]}, ValueError),
    ]:
        with pytest.raises(error):
            prepare_approved(ledger, ids | changes, approved_locators=LOCATIONS)
        assert write_vendor_tar(ledger, tables, tmp_path)[1] == digest
    ledger.execute("update venfit.expression set definition=null")
    with pytest.raises(psycopg.errors.NotNullViolation):
        prepare_approved(ledger, ids, approved_locators=LOCATIONS)
    assert write_vendor_tar(ledger, tables, tmp_path)[1] == digest
    ledger.execute("update venfit.expression set definition='합성 정의'")
    ledger.execute(
        """update venfit.evidence set locator='{"facts":"private"}' where evidence_id=2"""
    )
    with pytest.raises(ValueError, match="승인한 내용"):
        prepare_approved(ledger, ids, approved_locators=LOCATIONS)
    assert write_vendor_tar(ledger, tables, tmp_path)[1] == digest
    with connect_db(database, autocommit=True) as second:
        with advisory_lock(second, "bundle"), pytest.raises(LockedError):
            prepare_approved(ledger, ids, approved_locators=LOCATIONS)
        assert write_vendor_tar(ledger, tables, tmp_path)[1] == digest
        ledger.execute("update venfit.evidence set locator=%s where evidence_id=2", (LOCATIONS[2],))
        prepare_approved(second, ids, approved_locators=LOCATIONS)
        assert write_vendor_tar(second, tables, tmp_path)[1] == digest


@pytest.mark.services
@pytest.mark.parametrize("from_s3", [False, True])
def test_approved_snapshot_to_assets_cli(
    ledger, database, tmp_path, monkeypatch, env, capsys, from_s3
):
    import json

    import boto3
    from moto import mock_aws
    from test_assets import BUCKET, MODEL, LocalKey, read
    from test_assets_cli import PREFIX, digest, prepare, upload

    from bundle import assets_cli, preview
    from bundle.manifest import read_payload
    from common import cli

    prepare_approved(ledger, approvals(), approved_locators=LOCATIONS)
    env.update(
        BUNDLE_BUCKET=BUCKET,
        SIGNING_KEY_ID="local",
        EMBEDDING_MODEL_ID=MODEL,
        EMBEDDING_DIMENSIONS="2",
    )
    monkeypatch.setattr(cli.os, "environ", env)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        clients = {"s3": s3, "kms": LocalKey()}
        for module in (preview, assets_cli):
            monkeypatch.setattr(module, "connect_db", lambda _, **kw: connect_db(database, **kw))
            monkeypatch.setattr(module, "aws_client", lambda _, name, **kw: clients[name])
        assert cli.main(["bundle-preview", "--initial"]) == 0
        plan = json.loads(capsys.readouterr().out.splitlines()[-2])
        doc = prepare(tmp_path)
        doc["schemas"] = [dict(doc["schemas"][0], graphSchemaVersionId=1)]
        row = json.dumps(dict(term_id=TERM, definition="합성 정의", vector=[1.0, 0.0])).encode()
        (tmp_path / "vectors.jsonl").write_bytes(row)
        doc.update(
            vendor_version=plan["vendor_version"],
            vendor_sha256=plan["vendor_sha256"],
            vectors_sha256=digest(row),
        )
        raw = json.dumps(doc).encode()
        if from_s3:
            s3.create_bucket(Bucket=env["RAW_BUCKET"])
            upload(s3, tmp_path, doc)
            source = ["--review-s3-prefix", PREFIX]
        else:
            (tmp_path / "review.json").write_bytes(raw)
            source = ["--review-dir", str(tmp_path)]
        assert (
            cli.main(
                [
                    "bundle-assets",
                    "--initial",
                    *source,
                    "--review-sha256",
                    digest(raw),
                ]
            )
            == 0
        )
        data = read_payload(read(s3))
        assert data["datasets"]["vendor"]["full"]["sha256"] == plan["vendor_sha256"]
        assert set(data["datasets"]) == {"vendor", "graph", "term_embedding"}
