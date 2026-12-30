"""`bundle` 명령: 업체 정보 전체(vendor/full-vN.tar)를 만들고, 서명한 목록과 함께 S3에 올린다.

manifest.json을 맨 마지막에 바꾼다. 그 전에 실패하면 고객사는 이전 묶음을 그대로 본다.
"""

import hashlib
import logging
import tarfile
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg import sql

from bundle.manifest import ManifestError, build_payload, last_version, read_payload, sign
from bundle.tables import Table, TablesError, load_tables
from common.clients import LockedError, advisory_lock, aws_client, connect_db
from common.config import Settings

log = logging.getLogger(__name__)

MANIFEST_KEY = "manifest.json"
# 배포용 뷰만 있는 스키마. venfit(원장)과 c02_stage(준비 표)는 읽지 않는다
SCHEMA = "c02_wire"
ROWS_PER_BATCH = 10_000
PART_SIZE = 16 * 1024 * 1024


class BundleError(Exception):
    """내보내면 안 되는 상태라 올리지 않는다."""


def write_table(conn: psycopg.Connection, table: Table, path: Path) -> int:
    """테이블을 key 순서로 Parquet 파일에 쓰고 행 수를 돌려준다. 트랜잭션 안에서 부른다."""
    query = sql.SQL("select {} from {} order by {}").format(
        sql.SQL(", ").join(map(sql.Identifier, table.schema.names)),
        sql.Identifier(SCHEMA, table.name),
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


def _multipart(s3, bucket, key, path, size):
    # 전체 파일이 한 번에 메모리에 오르지 않도록 최대 10,000개로 나눈다.
    chunk = max(PART_SIZE, (size + 9999) // 10000)
    upload = s3.create_multipart_upload(Bucket=bucket, Key=key)
    args = dict(Bucket=bucket, Key=key, UploadId=upload["UploadId"])
    parts = []
    try:
        with path.open("rb") as file:
            while data := file.read(chunk):
                number = len(parts) + 1
                part = s3.upload_part(**args, PartNumber=number, Body=data)
                parts.append({"PartNumber": number, "ETag": part["ETag"]})
        s3.complete_multipart_upload(**args, MultipartUpload={"Parts": parts}, IfNoneMatch="*")
    except Exception:
        try:
            s3.abort_multipart_upload(**args)
        except Exception:
            log.warning("분할 업로드 정리 결과 확인 필요")
        raise


def _store(s3, bucket, key, path, sha):
    try:
        with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
            digest = hashlib.sha256()
            while block := body.read(1024 * 1024):
                digest.update(block)
            if digest.hexdigest() != sha:
                raise BundleError("같은 경로에 다른 변경분이 있다")
    except s3.exceptions.NoSuchKey:
        size = path.stat().st_size
        if size > PART_SIZE:
            return _multipart(s3, bucket, key, path, size)
        with path.open("rb") as file:
            s3.put_object(Bucket=bucket, Key=key, Body=file, IfNoneMatch="*")


def require_vendor_only(payload):
    if payload["schemas"] or {"graph", "term_embedding"} & payload["datasets"].keys():
        raise BundleError("추천 자료가 있는 목록은 업체와 함께 발행해야 한다")


def _current_payload(s3, bucket: str):
    try:
        answer = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
    except s3.exceptions.NoSuchKey:
        return {"bundle_version": 0, "schemas": [], "datasets": {}}, None
    with closing(answer["Body"]) as body:
        return read_payload(body.read()), answer["ETag"]


def add_parquet(tar: tarfile.TarFile, parquet: Path) -> None:
    # 시각과 소유자를 적지 않는다. 내용이 같으면 sha256도 같아야 바뀌었는지 알 수 있다
    entry = tarfile.TarInfo(parquet.name)
    entry.size = parquet.stat().st_size
    with parquet.open("rb") as file:
        tar.addfile(entry, file)
    parquet.unlink()


def write_vendor_tar(
    conn: psycopg.Connection, tables: tuple[Table, ...], directory: Path
) -> tuple[Path, str]:
    """표마다 <표>.parquet을 만들어 압축하지 않은 tar 하나로 묶는다. (경로, sha256)을 돌려준다."""
    path = directory / "vendor.tar"
    total = 0
    with conn.transaction(), tarfile.open(path, "w") as tar:
        # 모든 테이블을 같은 시점으로 읽는다
        conn.execute("set transaction isolation level repeatable read, read only")
        for table in tables:
            parquet = directory / f"{table.name}.parquet"
            total += write_table(conn, table, parquet)
            add_parquet(tar, parquet)
    if not total:
        raise BundleError("모든 테이블이 비어 있다")
    with path.open("rb") as file:
        return path, hashlib.file_digest(file, "sha256").hexdigest()


def publish_vendor(
    conn: psycopg.Connection, s3, kms, *, bucket: str, key_id: str, tables: tuple[Table, ...]
) -> int | None:
    """업체 정보 전체를 새 버전으로 올린다. 새 묶음 번호를, 바뀐 것이 없으면 None을 돌려준다.

    conn은 autocommit이어야 한다. 추천 자료가 있는 목록에는 업체만 발행할 수 없다.
    """
    with advisory_lock(conn, "bundle"), tempfile.TemporaryDirectory() as directory:
        current, etag = _current_payload(s3, bucket)
        require_vendor_only(current)
        path, digest = write_vendor_tar(conn, tables, Path(directory))
        before = current["datasets"].get("vendor")
        if before and not before["deltas"] and before["full"]["sha256"] == digest:
            return None

        version = last_version(before) + 1 if before else 1
        full = {"version": version, "key": f"vendor/full-v{version}.tar", "sha256": digest}
        bundle_version = current["bundle_version"] + 1
        payload = build_payload(
            bundle_version=bundle_version,
            created_at=datetime.now(UTC),
            schemas=current["schemas"],
            datasets=current["datasets"] | {"vendor": {"full": full, "deltas": []}},
        )
        manifest = sign(kms, key_id, payload)
        _store(s3, bucket, full["key"], path, digest)
        s3.put_object(
            Bucket=bucket,
            Key=MANIFEST_KEY,
            Body=manifest,
            ContentType="application/json",
            **({"IfMatch": etag} if etag else {"IfNoneMatch": "*"}),
        )
        return bundle_version


def run(settings: Settings) -> bool:
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        tables = load_tables()
        if not tables:
            log.error("내보낼 테이블이 없다. bundle/tables.toml을 채운다")
            return False
        with connect_db(settings.db, autocommit=True) as conn:
            version = publish_vendor(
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
    if version is None:
        log.info("업체 정보가 바뀌지 않아 묶음을 새로 내지 않는다")
    else:
        log.info("묶음을 올렸다", extra={"version": version, "tables": len(tables)})
    return True
