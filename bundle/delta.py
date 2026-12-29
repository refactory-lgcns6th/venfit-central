"""같은 계약의 로컬 vendor 전체본 두 개를 비교한다. 발행과 판본 선택은 호출자가 맡는다."""

import hashlib
import os
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.parquet as pq

from bundle.run import ROWS_PER_BATCH, BundleError, add_parquet
from bundle.tables import Table


def _check_files(tar: tarfile.TarFile, tables: tuple[Table, ...]) -> None:
    expected = {f"{table.name}.parquet" for table in tables}
    members = tar.getmembers()
    if (
        len(members) != len(expected)
        or any(not member.isfile() for member in members)
        or {member.name for member in members} != expected
    ):
        raise BundleError("전체본의 파일 목록이 배포 설정과 다르다")


def _rows(tar: tarfile.TarFile, table: Table) -> dict:
    rows = {}
    with tar.extractfile(f"{table.name}.parquet") as source:
        parquet = pq.ParquetFile(source)
        if parquet.schema_arrow != table.schema:
            raise BundleError(f"{table.name}: 전체본의 열 구성이 배포 설정과 다르다")
        for batch in parquet.iter_batches(batch_size=ROWS_PER_BATCH):
            for row in batch.to_pylist():
                key = tuple(row[name] for name in table.key)
                if None in key or key in rows:
                    raise BundleError(f"{table.name}: 비어 있거나 중복된 기본 키")
                rows[key] = row
    return rows


def _write_changes(tar, table, before, after, directory):
    # 한 번에 한 표만 비교한다. 입력 행 순서가 달라도 결과는 기본 키 순서로 쓴다.
    old = _rows(before, table)
    new = _rows(after, table)
    changed = sorted(key for key, row in new.items() if old.get(key) != row)
    upserts = [new[key] for key in changed]
    deletes = [dict(zip(table.key, key, strict=True)) for key in sorted(old.keys() - new.keys())]
    key_schema = pa.schema([table.schema.field(name) for name in table.key])
    for action, rows, schema in (
        ("upsert", upserts, table.schema),
        ("delete", deletes, key_schema),
    ):
        if rows:
            path = directory / f"{table.name}.{action}.parquet"
            pq.write_table(pa.Table.from_pylist(rows, schema=schema), path, compression="zstd")
            add_parquet(tar, path)
    return len(old), len(new)


def write_vendor_delta(
    previous: Path,
    current: Path,
    tables: tuple[Table, ...],
    directory: Path,
    *,
    previous_contract: str,
    current_contract: str,
    version: int,
) -> tuple[Path, str] | None:
    """전체본에는 계약 판본이 없어 호출자가 각 판본을 명시한다. 무변경이면 None."""
    if (
        not isinstance(previous_contract, str)
        or not previous_contract.strip()
        or previous_contract != current_contract
    ):
        raise BundleError("계약 판본이 다르거나 없으면 전체본이 필요하다")
    if type(version) is not int or version < 2:
        raise BundleError("변경분 버전이 올바르지 않다")

    target = directory / f"delta-v{version}.tar"
    with TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / target.name
        with (
            tarfile.open(previous, "r:") as before,
            tarfile.open(current, "r:") as after,
            tarfile.open(path, "w") as delta,
        ):
            _check_files(before, tables)
            _check_files(after, tables)
            old_count = new_count = 0
            for table in tables:
                old, new = _write_changes(delta, table, before, after, path.parent)
                old_count += old
                new_count += new
            if not old_count or not new_count:
                raise BundleError("모든 테이블이 비어 있는 전체본")
            if not delta.members:
                return None

        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        # 검사를 모두 통과한 파일만 노출하고 이미 있는 버전은 덮어쓰지 않는다.
        if os.name == "nt":
            path.rename(target)
        else:
            os.link(path, target)
        return target, digest
