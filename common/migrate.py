"""중앙 DB 테이블 변경 적용. migrations/V<번호>__<내용>.sql을 번호 순서대로 한 번씩 적용한다."""

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

from common import v4
from common.clients import LockedError, advisory_lock, connect_db
from common.config import Settings

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_FILE_NAME = re.compile(r"V([1-9][0-9]*)__([a-z0-9_]+)\.sql")
# 파일 하나를 트랜잭션 하나로 적용하므로 파일 안에서 트랜잭션을 끊으면 안 된다.
# PL/pgSQL 블록의 BEGIN에는 세미콜론이 붙지 않아 걸리지 않는다
_TRANSACTION_COMMAND = re.compile(
    r"^\s*(begin|start\s+transaction|commit|end\s+transaction|rollback)\b[^;\n]*;",
    re.IGNORECASE | re.MULTILINE,
)


class MigrationError(Exception):
    """파일이나 적용 기록이 맞지 않아 적용하지 않는다."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    checksum: str


def load_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    migrations = []
    for path in directory.glob("*.sql"):
        match = _FILE_NAME.fullmatch(path.name)
        if not match:
            raise MigrationError(f"{path.name}: V<번호>__<영문 소문자·숫자·_>.sql 형식이어야 한다")
        # 줄바꿈은 LF로 읽힌다. Windows에서 받은 파일도 해시가 같다
        sql = path.read_text(encoding="utf-8")
        if _TRANSACTION_COMMAND.search(sql):
            raise MigrationError(f"{path.name}: BEGIN, COMMIT, ROLLBACK을 쓰지 않는다")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        migrations.append(Migration(int(match[1]), path.name, sql, checksum))
    migrations.sort(key=lambda m: m.version)
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"번호는 1부터 빠짐없이 하나씩 늘어야 한다: {versions}")
    if directory.resolve() == MIGRATIONS_DIR and (
        len(migrations) < 4 or migrations[3].name != v4.FILE or migrations[3].checksum != v4.SHA256
    ):
        raise MigrationError("중앙 DB v6.0 설치 파일을 확인한다. migrations/README.md 참고")
    return migrations


def _pending(conn: psycopg.Connection, migrations: list[Migration]) -> list[Migration]:
    """적용 기록이 파일과 같은지 보고, 아직 적용하지 않은 것을 돌려준다."""
    applied = conn.execute(
        "select version, name, checksum from public.schema_migrations order by version"
    ).fetchall()
    if len(applied) > len(migrations):
        raise MigrationError("DB가 이 이미지보다 새 버전이다. 최신 이미지로 돌린다")
    for (version, name, checksum), migration in zip(applied, migrations, strict=False):
        if version != migration.version or checksum != migration.checksum:
            raise MigrationError(
                f"{name}: 이미 적용한 파일이 바뀌었다. 되돌리고 다음 번호로 새로 만든다"
            )
    return migrations[len(applied) :]


def apply(conn: psycopg.Connection, migrations: list[Migration]) -> int:
    """적용한 개수를 돌려준다. conn은 autocommit이어야 파일마다 따로 커밋된다."""
    with advisory_lock(conn, "migrate"):
        conn.execute(
            """
            create table if not exists public.schema_migrations (
                version integer primary key,
                name text not null,
                checksum text not null,
                applied_at timestamptz not null default now()
            )
            """
        )
        pending = _pending(conn, migrations)
        for migration in pending:
            with conn.transaction():
                conn.execute(migration.sql)
                conn.execute(
                    "insert into public.schema_migrations (version, name, checksum)"
                    " values (%s, %s, %s)",
                    (migration.version, migration.name, migration.checksum),
                )
            log.info("적용했다", extra={"migration": migration.name})
        return len(pending)


def run(settings: Settings) -> bool:
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        migrations = load_migrations()
        with connect_db(settings.db, autocommit=True) as conn:
            count = apply(conn, migrations)
    except (MigrationError, LockedError) as error:
        log.error(str(error))
        return False
    log.info("마이그레이션 끝", extra={"applied": count, "total": len(migrations)})
    return True
