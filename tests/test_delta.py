import hashlib
import tarfile
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bundle import delta as delta_module
from bundle.delta import write_vendor_delta
from bundle.run import BundleError, write_vendor_tar
from bundle.tables import load_tables

CONFIG = """
[[tables]]
name = "parts"
key = ["id"]
[tables.columns]
id = "int64"
name = "string"
stock = "int64"

[[tables]]
name = "links"
key = ["code", "id"]
[tables.columns]
id = "int64"
code = "string"
"""
OLD = [(3, "철회", 0), (2, "수정", 1), (1, "유지", None)]
NEW = [(4, "추가", 0), (1, "유지", None), (2, "수정", None)]


@pytest.fixture
def tables(tmp_path):
    path = tmp_path / "tables.toml"
    path.write_text(CONFIG, encoding="utf-8")
    return load_tables(path)


def full(directory, tables, *rows):
    directory.mkdir()
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchmany.side_effect = [
        batch for data in rows for batch in ([data, []] if data else [[]])
    ]
    return write_vendor_tar(conn, tables, directory)[0]


def delta(directory, tables, old, new, previous_contract="v6.0"):
    return write_vendor_delta(
        old,
        new,
        tables,
        directory,
        previous_contract=previous_contract,
        current_contract="v6.0",
        version=2,
    )


def read(path):
    with tarfile.open(path, "r:") as tar:
        return {m.name: pq.ParquetFile(tar.extractfile(m)).read() for m in tar}


def by_key(data, table, suffix=""):
    name = table.name + suffix + ".parquet"
    if name not in data:
        return {}
    return {tuple(row[k] for k in table.key): row for row in data[name].to_pylist()}


def assert_replay(tables, old, new, files):
    before, after = read(old), read(new)
    for table in tables:
        applied = by_key(before, table)
        for _ in range(2):
            for key in by_key(files, table, ".delete"):
                applied.pop(key, None)
            applied.update(by_key(files, table, ".upsert"))
            assert applied == by_key(after, table)


def test_replay_and_reproducible_hash(tmp_path, tables):
    old = full(tmp_path / "old", tables, OLD, [(1, "01"), (2, "01")])
    new = full(tmp_path / "new", tables, NEW, [(1, "01")])
    path, digest = delta(tmp_path, tables, old, new)
    assert path.name == "delta-v2.tar"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    files = read(path)
    assert list(files) == ["parts.upsert.parquet", "parts.delete.parquet", "links.delete.parquet"]
    assert files["parts.upsert.parquet"].schema == tables[0].schema
    assert files["parts.upsert.parquet"].to_pylist() == [
        {"id": 2, "name": "수정", "stock": None},
        {"id": 4, "name": "추가", "stock": 0},
    ]
    assert files["parts.delete.parquet"].to_pylist() == [{"id": 3}]
    assert files["links.delete.parquet"].column_names == ["code", "id"]
    assert files["links.delete.parquet"].to_pylist() == [{"code": "01", "id": 2}]
    assert_replay(tables, old, new, files)

    assert delta(new.parent, tables, old, new)[1] == digest
    other = full(tmp_path / "other", tables, NEW[::-1], [(1, "01")])
    assert delta(other.parent, tables, old, other)[1] == digest
    with pytest.raises(FileExistsError):
        delta(tmp_path, tables, new, old)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_repository_schemas(tmp_path):
    tables = load_tables()

    def snapshot(value):
        rows = []
        for table in tables:
            row = {}
            for name in table.key:
                row[name] = (
                    str(value) if pa.types.is_string(table.schema.field(name).type) else value
                )
            rows.append([tuple(row.get(name) for name in table.schema.names)])
        return full(tmp_path / str(value), tables, *rows)

    old, new = snapshot(1), snapshot(2)
    path, digest = delta(tmp_path, tables, old, new)
    files = read(path)
    assert_replay(tables, old, new, files)
    assert delta(new.parent, tables, old, new)[1] == digest
    for table in tables:
        assert files[f"{table.name}.upsert.parquet"].schema == table.schema
        assert files[f"{table.name}.delete.parquet"].column_names == list(table.key)


def test_unchanged_and_contract_switch(tmp_path, tables):
    old = full(tmp_path / "old", tables, OLD, [])
    new = full(tmp_path / "new", tables, OLD[::-1], [])
    assert delta(tmp_path, tables, old, new) is None
    with pytest.raises(BundleError, match="판본"):
        delta(tmp_path, tables, old, new, previous_contract="v5.6")
    assert not (tmp_path / "delta-v2.tar").exists()


def test_batch_boundaries_and_shuffled_keys(tmp_path, tables, monkeypatch):
    monkeypatch.setattr(delta_module, "ROWS_PER_BATCH", 2)
    before = [(i, "old", i) for i in range(1, 9)]
    after = [(i, "new", i) for i in range(6, 12)]
    links = [(1, "A"), (2, "A"), (1, "B")]
    old = full(tmp_path / "old", tables, before, links)
    new = full(tmp_path / "new", tables, after, links[:1])
    path, digest = delta(tmp_path, tables, old, new)
    files = read(path)
    assert_replay(tables, old, new, files)
    with tarfile.open(path) as tar:
        for action in ("upsert", "delete"):
            metadata = pq.ParquetFile(tar.extractfile(f"parts.{action}.parquet")).metadata
            assert metadata.num_row_groups == 3
            assert all(metadata.row_group(i).num_rows <= 2 for i in range(3))
    shuffled = full(tmp_path / "shuffled", tables, before[2:] + before[:2], links[::-1])
    reversed_new = full(tmp_path / "reversed", tables, after[::-1], links[:1])
    assert delta(new.parent, tables, shuffled, reversed_new)[1] == digest
    assert delta(old.parent, tables, shuffled, old) is None


@pytest.mark.parametrize("ids", [(1, 2, 2), (1, 2, 3, 4, 1)])
def test_duplicate_across_batches_discards_output(tmp_path, tables, monkeypatch, ids):
    monkeypatch.setattr(delta_module, "ROWS_PER_BATCH", 2)
    old = full(tmp_path / "old", tables, OLD, [])
    new = full(tmp_path / "new", tables, NEW, [(i, "A") for i in ids])
    original = set(tmp_path.iterdir())
    with pytest.raises(BundleError, match="기본 키"):
        delta(tmp_path, tables, old, new)
    assert set(tmp_path.iterdir()) == original


@pytest.mark.parametrize("bad_side", ["previous", "current"])
@pytest.mark.parametrize(
    "error", ["duplicate", "null", "missing_key", "type", "missing_file", "extra", "repeat"]
)
def test_invalid_snapshot_leaves_no_partial_delta(tmp_path, tables, bad_side, error):
    old = full(tmp_path / "old", tables, OLD, [])
    new = full(tmp_path / "new", tables, NEW, [])
    bad = old if bad_side == "previous" else new
    # 두 번째 표 오류가 첫 번째 표 변경분까지 폐기하는지 확인한다.
    files = read(bad)
    links = pa.table({"id": [1], "code": ["01"]})
    if error == "duplicate":
        links = pa.concat_tables([links, links])
    elif error == "null":
        links = pa.table({"id": [1], "code": [None]}, schema=tables[1].schema)
    elif error == "missing_key":
        links = links.drop(["code"])
    elif error == "type":
        links = pa.table({"id": ["1"], "code": ["01"]})
    with tarfile.open(bad, "w") as tar:
        for name, data in [("parts.parquet", files["parts.parquet"]), ("links.parquet", links)]:
            if error == "missing_file" and name == "links.parquet":
                continue
            path = tmp_path / name
            pq.write_table(data, path)
            tar.add(path, arcname=name)
        if error in {"extra", "repeat"}:
            tar.add(path, arcname="extra.parquet" if error == "extra" else "links.parquet")
    with pytest.raises(BundleError):
        delta(tmp_path, tables, old, new)
    assert not (tmp_path / "delta-v2.tar").exists()
