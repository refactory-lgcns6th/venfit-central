"""PostgreSQL, Neo4j, AWS 연결."""

from collections.abc import Iterator
from contextlib import contextmanager

import boto3
import neo4j
import psycopg
from botocore.config import Config
from neo4j.exceptions import ServiceUnavailable

from common.config import DbSettings, Neo4jSettings, Settings
from common.retry import retry


class LockedError(Exception):
    """같은 일을 하는 다른 작업이 돌고 있다."""


def connect_db(db: DbSettings, *, autocommit: bool = False) -> psycopg.Connection:
    """`with connect_db(...) as conn:`으로 쓴다. 정상이면 커밋, 예외면 롤백하고 닫힌다."""
    return retry(
        lambda: psycopg.connect(
            host=db.host,
            port=db.port,
            dbname=db.name,
            user=db.user,
            password=db.password,
            sslmode=db.sslmode,
            connect_timeout=10,
            application_name="venfit-central",
            autocommit=autocommit,
        ),
        on=psycopg.OperationalError,
    )


@contextmanager
def advisory_lock(conn: psycopg.Connection, name: str) -> Iterator[None]:
    """같은 이름의 일이 두 번 겹쳐 돌지 않게 한다. 기다리지 않고 LockedError를 낸다.

    연결이 끊기면 PostgreSQL이 스스로 푼다. conn은 autocommit이어야 한다.
    """
    key = f"venfit-central:{name}"
    locked = conn.execute("select pg_try_advisory_lock(hashtextextended(%s, 0))", (key,))
    if not locked.fetchone()[0]:
        raise LockedError(f"다른 {name} 작업이 돌고 있다")
    try:
        yield
    finally:
        if not conn.broken:
            conn.execute("select pg_advisory_unlock(hashtextextended(%s, 0))", (key,))


def connect_neo4j(settings: Neo4jSettings) -> neo4j.Driver:
    """`with connect_neo4j(...) as driver:`로 쓴다."""
    driver = neo4j.GraphDatabase.driver(
        settings.uri, auth=(settings.user, settings.password), connection_timeout=10
    )
    try:
        retry(driver.verify_connectivity, on=ServiceUnavailable)
    except Exception:
        driver.close()
        raise
    return driver


def aws_client(settings: Settings, service: str, *, max_retries: int = 5, read_timeout: float = 60):
    """노트북에서는 AWS_ENDPOINT_URL을 boto3가 읽어 대용 서버로 간다."""
    return boto3.client(
        service,
        region_name=settings.region,
        config=Config(
            connect_timeout=10,
            read_timeout=read_timeout,
            retries={"mode": "standard", "max_attempts": max_retries},
        ),
    )
