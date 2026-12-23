"""PostgreSQL, Neo4j, AWS 연결."""

import boto3
import neo4j
import psycopg
from botocore.config import Config
from neo4j.exceptions import ServiceUnavailable

from common.config import DbSettings, Neo4jSettings, Settings
from common.retry import retry


def connect_db(db: DbSettings) -> psycopg.Connection:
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
        ),
        on=psycopg.OperationalError,
    )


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


def aws_client(settings: Settings, service: str):
    """노트북에서는 AWS_ENDPOINT_URL을 boto3가 읽어 대용 서버로 간다."""
    return boto3.client(
        service,
        region_name=settings.region,
        config=Config(
            connect_timeout=10,
            read_timeout=60,
            retries={"mode": "standard", "max_attempts": 5},
        ),
    )
