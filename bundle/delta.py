"""같은 계약의 로컬 vendor 전체본 두 개를 비교한다. 발행과 판본 선택은 호출자가 맡는다."""

import hashlib
import os
import tarfile
from contextlib import ExitStack, contextmanager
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


def _ordered(parquet, table):
    # 전체본 작성기는 기본 키로 정렬한다. 입력 순서가 다른 경우에만 재정렬한다.
    previous = None
    for batch in parquet.iter_batches(batch_size=ROWS_PER_BATCH, columns=list(table.key)):
        for key in zip(*(batch.column(k).to_pylist() for k in table.key), strict=True):
            if None in key:
                raise BundleError(f"{table.name}: 비어 있는 기본 키")
            if previous is not None and key < previous:
                return False
            previous = key
    return True


@contextmanager
def _snapshot(tar, table, path):
    with tar.extractfile(f"{table.name}.parquet") as source:
        parquet = pq.ParquetFile(source)
        if parquet.schema_arrow != table.schema:
            raise BundleError(f"{table.name}: 전체본의 열 구성이 배포 설정과 다르다")
        if _ordered(parquet, table):
            yield parquet
        else:
            # shortcut: 순서가 뒤섞인 외부 입력은 한 표씩 정렬한다. 한 표도 크면 외부 정렬로 바꾼다.
            keys = [(k, "ascending") for k in table.key]
            pq.write_table(parquet.read().sort_by(keys), path, row_group_size=ROWS_PER_BATCH)
            with pq.ParquetFile(path) as ordered:
                yield ordered
            path.unlink()


def _rows(parquet, table):
    previous = None
    for batch in parquet.iter_batches(batch_size=ROWS_PER_BATCH):
        for row in batch.to_pylist():
            key = tuple(row[name] for name in table.key)
            if None in key or key == previous:
                raise BundleError(f"{table.name}: 비어 있거나 중복된 기본 키")
            previous = key
            yield key, row


@contextmanager
def _output(path, schema):
    rows = []
    writer = None

    def flush():
        nonlocal writer
        if writer is None:
            writer = stack.enter_context(pq.ParquetWriter(path, schema, compression="zstd"))
        writer.write_table(pa.Table.from_pylist(rows, schema=schema))
        rows.clear()

    def append(row):
        rows.append(row)
        if len(rows) == ROWS_PER_BATCH:
            flush()

    with ExitStack() as stack:
        yield append
        if rows:
            flush()


def _write_changes(tar, table, before, after, directory):
    upserts = directory / f"{table.name}.upsert.parquet"
    deletes = directory / f"{table.name}.delete.parquet"
    key_schema = pa.schema([table.schema.field(name) for name in table.key])
    with (
        _snapshot(before, table, directory / "before.parquet") as old,
        _snapshot(after, table, directory / "after.parquet") as new,
        _output(upserts, table.schema) as upsert,
        _output(deletes, key_schema) as delete,
    ):
        previous = _rows(old, table)
        current = _rows(new, table)
        left, right = next(previous, None), next(current, None)
        while left or right:
            if not right or (left and left[0] < right[0]):
                delete(dict(zip(table.key, left[0], strict=True)))
                left = next(previous, None)
            elif not left or right[0] < left[0]:
                upsert(right[1])
                right = next(current, None)
            else:
                if left[1] != right[1]:
                    upsert(right[1])
                left, right = next(previous, None), next(current, None)
        counts = old.metadata.num_rows, new.metadata.num_rows
    for path in (upserts, deletes):
        if path.exists():
            add_parquet(tar, path)
    return counts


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
