"""어떤 테이블의 어떤 열을 내보낼지(tables.toml) 읽는다."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa

TABLES_FILE = Path(__file__).resolve().parent / "tables.toml"

COLUMN_TYPES = {
    "string": pa.string(),
    "int64": pa.int64(),
    "float64": pa.float64(),
    "bool": pa.bool_(),
    "date": pa.date32(),
    "timestamp": pa.timestamp("us", tz="UTC"),
}
_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")


class TablesError(Exception):
    """tables.toml이 틀리다."""


@dataclass(frozen=True)
class Table:
    name: str
    key: tuple[str, ...]
    schema: pa.Schema


@dataclass(frozen=True)
class Tables:
    mirror_schema: str
    tables: tuple[Table, ...]


def _table(data: dict) -> Table:
    name, key, columns = data.get("name"), data.get("key"), data.get("columns")
    if set(data) != {"name", "key", "columns"} or not isinstance(columns, dict):
        raise TablesError(f"{name}: name, key, columns를 모두 적는다")
    for value in (name, *columns):
        if not isinstance(value, str) or not _NAME.fullmatch(value):
            raise TablesError(f"{name}: 영문 소문자, 숫자, _로 된 이름이어야 한다: {value!r}")
    unknown = {str(t) for t in columns.values()} - set(COLUMN_TYPES)
    if unknown:
        raise TablesError(f"{name}: 모르는 열 종류: {', '.join(sorted(unknown))}")
    if not isinstance(key, list) or not key or not set(key) <= set(columns):
        raise TablesError(f"{name}: key는 columns에 있는 열이어야 한다")
    schema = pa.schema([(column, COLUMN_TYPES[kind]) for column, kind in columns.items()])
    return Table(name, tuple(key), schema)


def load_tables(path: Path = TABLES_FILE) -> Tables:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    tables = tuple(_table(t) for t in data["tables"])
    if len({t.name for t in tables}) != len(tables):
        raise TablesError("같은 테이블을 두 번 적었다")
    return Tables(data["mirror_schema"], tables)
