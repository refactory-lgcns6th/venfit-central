"""중앙 DB v6.0(migrations/V4)과 배포 표(bundle/tables.toml)가 서로 맞는지 본다."""

import importlib
import json
import tarfile
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from psycopg.types.json import Jsonb

from bundle.run import SCHEMA, write_vendor_tar
from bundle.tables import load_tables
from common.clients import connect_db
from common.migrate import apply, load_migrations

pytestmark = pytest.mark.services

NOW = datetime(2026, 12, 1, tzinfo=UTC)
SPEC = [{"axis": "나사 지름", "value": 8, "unit": "mm"}]
SIGNAL = {
    "business_no": "1234567890",
    "item_name": "SUS 볼트 M8",
    "spec": SPEC,
    "evidence": "goods_received",
    "base_month": "2026-11",
}
# 배포 준비 표 17개에 한 행씩 넣는다. supply_summary는 신호에서 나온다
STAGE_ROWS = """
insert into c02_stage.source values (1, '합성 출처');
insert into c02_stage.listing values
    (1, 1, 'L-1', 'https://example.com/1', '[["부품", "볼트"]]');
insert into c02_stage.product values (1);
insert into c02_stage.listing_item values (1, 1, 1, '볼트', 'M8', null);
insert into c02_stage.evidence values
    (1, 1, 'https://example.com/1', '2026-12-01 09:00+09', 'p1', 1);
insert into c02_stage.graph_schema_version values (1, 'v1');
insert into c02_stage.product_spec values (1, 1, 1, '지름', '8 mm', '수치', '{"value": 8}', 1);
insert into c02_stage.vendor values (1, '합성 업체', 1);
insert into c02_stage.business_registration values ('1234567890', 1, 1);
insert into c02_stage.business_status values
    (1, 1, '1234567890', '계속사업자', '2026-12-01 09:00+09');
insert into c02_stage.source_vendor values (1, 1, 1, '합성 업체');
insert into c02_stage.site values (1, 1, '합성 주소', true, 1);
insert into c02_stage.supply_relation values (1, 1, 1, 1, 1, 1, '제조', 1, 1);
insert into c02_stage.site_capability values (1, 1, 1, '절삭', null, null, null, null);
insert into c02_stage.certification values (1, 1, 1, 'ISO', 'ISO 9001', null, 1, null, null);
insert into c02_stage.financial_record values
    (1, 1, 1, '2025-01-01', '2025-12-31', 'KRW', 1000.50, null, null, null, null);
insert into c02_stage.expression values
    ('6f1c1e0a-3c55-4b0e-9d3e-0c8b1b1f2a10', 1, 'item', '볼트', '{}', '나사 부품');
"""


@pytest.fixture
def conn(database):
    with connect_db(database, autocommit=True) as conn:
        migrations = load_migrations()
        assert apply(conn, migrations) == len(migrations)
        yield conn


def consent(conn, customer, action, at):
    conn.execute(
        "select venfit.record_consent(%s, %s, %s, %s, %s)", (customer, uuid.uuid4(), action, at, at)
    )


def ingest(conn, customer, signals, key):
    return conn.execute(
        "select * from venfit.ingest_signals(%s, %s, %s, %s)",
        (customer, Jsonb({"signals": signals}), NOW, key),
    ).fetchone()


def confirm_for(conn, customers):
    """고객사마다 신호를 하나씩 받아 모두 같은 품목 그룹으로 판정한다."""
    group = conn.execute(
        "insert into venfit.signal_group (business_no, item_concept, spec, item_name)"
        " values ('1234567890', 'bolt', venfit.normalize_signal_spec(%s), '육각 볼트')"
        " returning summary_id",
        (Jsonb(SPEC),),
    ).fetchone()[0]
    for customer in customers:
        assert ingest(conn, customer, [SIGNAL], f"signals/{customer}.json") == (1, 1, 0)
    conn.execute(
        "select venfit.confirm_signal(inbox_id, %s, 'test') from venfit.signal_inbox", (group,)
    )
    return group


def summaries(conn):
    return conn.execute("select * from c02_wire.supply_summary").fetchall()


def test_second_run_applies_nothing(conn):
    assert apply(conn, load_migrations()) == 0


@pytest.mark.parametrize("version", [3, 4])
def test_indexes_preserve_prepared_bundle(database, tmp_path, version):
    migrations = load_migrations()[:version]
    with connect_db(database, autocommit=True) as conn:
        assert apply(conn, migrations[:2]) == 2
        conn.execute(STAGE_ROWS)
        # V2와 V3에는 이전 배포 열만 있다. 인덱스 적용 전후 같은 열로 비교한다.
        added = {"name_evidence_id", "model_evidence_id", "valid_from", "valid_until"}
        tables = tuple(
            replace(t, schema=pa.schema([f for f in t.schema if f.name not in added]))
            for t in load_tables()
            if t.name != "metadata_fact"
        )
        assert (len(tables), sum(len(t.schema) for t in tables)) == (18, 98)
        _, digest = write_vendor_tar(conn, tables, tmp_path)
        assert apply(conn, migrations) == version - 2
        assert apply(conn, migrations) == 0
        # 같은 FK로 시작해도 뒤의 검색 열이 다르면 두 인덱스가 모두 필요할 수 있다.
        # 정확히 같은 키나 더 긴 인덱스에 포함된 단독 FK 인덱스는 중복이다.
        missing_or_redundant = conn.execute("""
            select fk.conrelid::regclass, fk.conname
            from pg_constraint fk
            left join pg_index i on i.indrelid = fk.conrelid
              and i.indisvalid and i.indpred is null
              and i.indnkeyatts >= cardinality(fk.conkey)
              and i.indkey[0:cardinality(fk.conkey)-1] = fk.conkey
            where fk.connamespace = 'c02_stage'::regnamespace and fk.contype = 'f'
            group by fk.oid
            having count(i.indexrelid) = 0
                or count(i.indexrelid) > count(distinct i.indkey)
                or (count(*) > 1 and bool_or(
                    not i.indisunique and i.indnkeyatts = cardinality(fk.conkey)
                ))
        """).fetchall()
        assert not missing_or_redundant
        assert write_vendor_tar(conn, tables, tmp_path)[1] == digest


def test_v4_rejects_unrelated_evidence_and_invalid_dates(conn):
    conn.execute(STAGE_ROWS)
    conn.execute("update c02_stage.listing_item set name_evidence_id = 1, model_evidence_id = 1")
    with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
        conn.execute("""
            insert into c02_stage.listing_item (listing_item_id, listing_id, model_evidence_id)
            values (2, 1, 1)
        """)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("""
            update c02_stage.certification set valid_from='2027-01-02', valid_until='2027-01-01'
        """)


def test_tables_file_matches_views(conn):
    kinds = {
        "bigint": "int64",
        "integer": "int64",
        "text": "string",
        "boolean": "bool",
        "date": "date32[day]",
        "timestamp with time zone": "timestamp[us, tz=UTC]",
    }
    views = {}
    for table, column, kind in conn.execute(
        "select table_name, column_name, data_type from information_schema.columns"
        " where table_schema = %s order by table_name, ordinal_position",
        (SCHEMA,),
    ):
        views.setdefault(table, {})[column] = kinds.get(kind, kind)
    listed = {t.name: {column.name: str(column.type) for column in t.schema} for t in load_tables()}
    assert {name: list(cols.items()) for name, cols in views.items()} == {
        name: list(cols.items()) for name, cols in listed.items()
    }


def test_tar_has_every_table(conn, tmp_path):
    conn.execute(STAGE_ROWS)
    conn.execute("""
        insert into c02_stage.metadata_fact
            (fact_id, vendor_id, meta_code, meta_version, subject_type, value, checked_at, evidence_id)
        values (1, 1, 'company_name_en', 1, 'vendor', '"Demo"', now(), 1)
    """)
    # 원장에만 있고 준비 표에 없는 행은 나가지 않는다
    conn.execute("insert into venfit.source (source_name) values ('승인 전'), ('승인 전')")
    customers = ["a", "b", "c"]
    for customer in customers:
        consent(conn, customer, "GRANT", NOW)
    group = confirm_for(conn, customers)

    tables = load_tables()
    path, digest = write_vendor_tar(conn, tables, tmp_path)
    with tarfile.open(path, "r:") as tar:
        files = {m.name.removesuffix(".parquet"): pq.read_table(tar.extractfile(m)) for m in tar}
    assert list(files) == [t.name for t in tables]
    assert len(files) == 19
    for table in tables:
        assert files[table.name].schema.equals(table.schema)
    rows = {name: file.to_pylist() for name, file in files.items()}
    assert {name: len(found) for name, found in rows.items()} == dict.fromkeys(rows, 1)

    assert json.loads(rows["metadata_fact"][0]["value"]) == "Demo"
    assert rows["metadata_fact"][0]["meta_version"] == 1
    # jsonb, uuid, numeric은 글자로 나간다
    assert rows["listing"][0]["category_paths"] == '[["부품", "볼트"]]'
    assert rows["product_spec"][0]["spec_data"] == '{"value": 8}'
    assert rows["expression"][0]["term_id"] == "6f1c1e0a-3c55-4b0e-9d3e-0c8b1b1f2a10"
    financial = rows["financial_record"][0]
    assert (financial["period_start"], financial["revenue"]) == (date(2025, 1, 1), "1000.50")
    assert rows["evidence"][0]["captured_at"] == datetime(2026, 12, 1, tzinfo=UTC)
    # 고객사가 보낸 품목명이 아니라 중앙이 정한 품목명이 나간다
    summary = rows["supply_summary"][0]
    assert json.loads(summary.pop("spec")) == SPEC
    assert summary == {
        "summary_id": str(group),
        "business_no": "1234567890",
        "item_name": "육각 볼트",
        "evidence": "goods_received",
    }

    assert write_vendor_tar(conn, tables, tmp_path)[1] == digest
    consent(conn, "a", "REVOKE", NOW + timedelta(hours=1))
    assert write_vendor_tar(conn, tables, tmp_path)[1] != digest


def test_summary_needs_three_consenting_customers(conn):
    confirm_for(conn, ["a", "b", "c"])
    assert summaries(conn) == []
    consent(conn, "a", "GRANT", NOW)
    consent(conn, "b", "GRANT", NOW)
    assert summaries(conn) == []
    consent(conn, "c", "GRANT", NOW)
    assert len(summaries(conn)) == 1
    consent(conn, "b", "REVOKE", NOW + timedelta(hours=1))
    assert summaries(conn) == []
    consent(conn, "b", "GRANT", NOW + timedelta(hours=2))
    assert len(summaries(conn)) == 1


def test_database_takes_what_the_api_accepts(conn, monkeypatch):
    monkeypatch.setenv("BUNDLE_BUCKET", "bundle")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-2")
    handler = importlib.import_module("api.handler")

    values = [0, -0.0, 8.50, 1e308, 5e-324, -(10**400), True, False, "8", " 8 ", "\u3000M8\u3000"]
    changes = [
        {"business_no": "123-45-67890"},
        {"base_month": "0001-01"},
        {"base_month": "2026-12"},  # 이번 달
        {"spec": []},
        {"spec": [{"axis": f"축{i}", "value": i} for i in range(10)]},
        {"spec": [{"axis": "a", "value": 1}, {"axis": "A", "value": 1}]},
        {"spec": [{"axis": "\u3000재질\t", "value": "SUS", "unit": None}]},
        {"spec": [{"axis": "길이", "value": 1, "unit": " mm "}]},
        *(
            {"item_name": name}
            for name in ("  볼트\t", "\u1107\u1169\u11af", "🔩", "\x01", "가" * 9999)
        ),
        *({"spec": [{"axis": "값", "value": value}]} for value in values),
    ]
    body = json.dumps({"signals": [SIGNAL | change for change in changes]})
    clean, reason = handler._validate_signals(json.loads(body), NOW)
    assert reason is None
    # 하나씩 넣어 어느 값이 막혔는지 바로 보이게 한다
    for i, signal in enumerate(clean):
        assert ingest(conn, "a", [signal], f"signals/{i}.json") == (1, 1, 0), changes[i]
    names = conn.execute("select item_name from venfit.signal_inbox order by inbox_id").fetchall()
    assert [name for (name,) in names] == [signal["item_name"] for signal in clean]

    many, reason = handler._validate_signals({"signals": [SIGNAL] * handler.MAX_SIGNALS}, NOW)
    assert reason is None
    assert ingest(conn, "a", many, "signals/many.json") == (500, 500, 0)
    assert ingest(conn, "a", many, "signals/many.json") == (500, 0, 500)
