"""직전 업체 전체본에 변경분 한 판을 기본 키 순서로 반영한다."""

import tarfile
from contextlib import ExitStack
from dataclasses import replace
from heapq import merge
from itertools import groupby
from operator import itemgetter

import pyarrow as pa
import pyarrow.parquet as pq

from bundle.delta import _check_files, _output, _rows, _snapshot
from bundle.run import BundleError, add_parquet


def _source(stack, archive, spec, directory):
    stream = stack.enter_context(_snapshot(archive, spec, directory / (spec.name + ".sorted")))
    return _rows(stream, spec)


def restore(base, patch, target, tables):
    with (
        tarfile.open(base, "r:") as old,
        tarfile.open(patch, "r:") as changes,
        tarfile.open(target, "w") as out,
    ):
        _check_files(old, tables)
        allowed = {f"{t.name}.{op}.parquet" for t in tables for op in ("upsert", "delete")}
        names = changes.getnames()
        if (
            not names
            or len(names) != len(set(names))
            or set(names) - allowed
            or any(not m.isfile() for m in changes)
        ):
            raise BundleError("변경분의 파일 목록이 틀리다")
        for t in tables:
            path = target.parent / f"{t.name}.parquet"
            with ExitStack() as stack:
                previous = _source(stack, old, t, target.parent)
                updates = deletes = ()
                if f"{t.name}.upsert.parquet" in names:
                    updates = _source(
                        stack, changes, replace(t, name=t.name + ".upsert"), target.parent
                    )
                if f"{t.name}.delete.parquet" in names:
                    schema = pa.schema([t.schema.field(k) for k in t.key])
                    deletes = _source(
                        stack,
                        changes,
                        replace(t, name=t.name + ".delete", schema=schema),
                        target.parent,
                    )
                combined = merge(
                    ((key, 0, row) for key, row in previous),
                    ((key, 1, row) for key, row in updates),
                    ((key, 2, row) for key, row in deletes),
                    key=itemgetter(0),
                )
                with _output(path, t.schema) as append:
                    for _, group in groupby(combined, key=itemgetter(0)):
                        rows = {op: row for _, op, row in group}
                        if 2 in rows:
                            if 1 in rows or 0 not in rows:
                                raise BundleError("삭제 대상이 없거나 수정 대상과 겹친다")
                        else:
                            append(rows[1] if 1 in rows else rows[0])
            if not path.exists():
                pq.write_table(t.schema.empty_table(), path, compression="zstd")
            add_parquet(out, path)
