"""`bundle` 명령: 전체 스냅샷을 만들어 서명하고 S3에 올린다.

manifest.json을 맨 마지막에 바꾼다. 그 전에 실패하면 고객사는 이전 묶음을 그대로 본다.
"""

import hashlib
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg import sql

from bundle.manifest import BundleFile, ManifestError, build_payload, read_version, sign
from bundle.tables import Table, Tables, TablesError, load_tables
from common.clients import LockedError, advisory_lock, aws_client, connect_db
from common.config import Settings

log = logging.getLogger(__name__)

MANIFEST_KEY = "manifest.json"
ROWS_PER_BATCH = 10_000


class BundleError(Exception):
    """내보내면 안 되는 상태라 올리지 않는다."""


def write_table(conn: psycopg.Connection, table: Table, path: Path) -> int:
    """테이블을 key 순서로 Parquet 파일에 쓰고 행 수를 돌려준다. 트랜잭션 안에서 부른다."""
    query = sql.SQL("select {} from {} order by {}").format(
        sql.SQL(", ").join(map(sql.Identifier, table.schema.names)),
        sql.Identifier(table.name),
        sql.SQL(", ").join(map(sql.Identifier, table.key)),
    )
    count = 0
    # 이름이 있는 커서는 서버에 두고 나눠 받는다. 큰 테이블도 메모리에 다 올리지 않는다
    with (
        conn.cursor(name="bundle") as cursor,
        pq.ParquetWriter(path, table.schema, compression="zstd") as writer,
    ):
        cursor.execute(query)
        while rows := cursor.fetchmany(ROWS_PER_BATCH):
            columns = [
                pa.array(values, type=column.type)
                for values, column in zip(zip(*rows, strict=True), table.schema, strict=True)
            ]
            batch = pa.record_batch(columns, schema=table.schema)
            if any(batch.column(name).null_count for name in table.key):
                raise BundleError(f"{table.name}: key 열이 비어 있는 행이 있다")
            writer.write_batch(batch)
            count += len(rows)
    return count


def _current_version(s3, bucket: str) -> int:
    try:
        answer = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
    except s3.exceptions.NoSuchKey:
        return 0
    return read_version(answer["Body"].read())


def publish_snapshot(
    conn: psycopg.Connection, s3, kms, *, bucket: str, key_id: str, tables: Tables
) -> int:
    """새 묶음 번호를 돌려준다. conn은 autocommit이어야 한다."""
    with advisory_lock(conn, "bundle"), tempfile.TemporaryDirectory() as directory:
        version = _current_version(s3, bucket) + 1
        files: list[tuple[Path, BundleFile]] = []
        with conn.transaction():
            # 모든 테이블을 같은 시점으로 읽는다
            conn.execute("set transaction isolation level repeatable read, read only")
            for table in tables.tables:
                path = Path(directory) / f"{table.name}.parquet"
                rows = write_table(conn, table, path)
                with path.open("rb") as file:
                    digest = hashlib.file_digest(file, "sha256").hexdigest()
                key = f"snapshots/{version:06d}/{path.name}"
                size = path.stat().st_size
                files.append((path, BundleFile(key, table.name, "upsert", rows, size, digest)))
        if not any(entry.rows for _, entry in files):
            raise BundleError("모든 테이블이 비어 있다")

        payload = build_payload(
            version=version,
            previous_version=None,
            mirror_schema=tables.mirror_schema,
            files=[entry for _, entry in files],
            created_at=datetime.now(UTC),
        )
        manifest = sign(kms, key_id, payload)
        for path, entry in files:
            s3.upload_file(str(path), bucket, entry.key)
        s3.put_object(
            Bucket=bucket, Key=MANIFEST_KEY, Body=manifest, ContentType="application/json"
        )
        return version


def run(settings: Settings) -> bool:
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        tables = load_tables()
        if not tables.tables:
            log.error("내보낼 테이블이 없다. bundle/tables.toml을 채운다")
            return False
        with connect_db(settings.db, autocommit=True) as conn:
            version = publish_snapshot(
                conn,
                aws_client(settings, "s3"),
                aws_client(settings, "kms"),
                bucket=settings.bundle_bucket,
                key_id=settings.signing_key_id,
                tables=tables,
            )
    except (BundleError, LockedError, ManifestError, TablesError) as error:
        log.error(str(error))
        return False
    log.info("묶음을 올렸다", extra={"version": version, "tables": len(tables.tables)})
    return True
