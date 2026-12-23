"""배치가 쓰는 곳에 연결되는지 본다. 아무것도 바꾸지 않는다."""

import logging
from collections.abc import Callable

from common.clients import aws_client, connect_db, connect_neo4j
from common.config import Settings

log = logging.getLogger(__name__)


def _check_db(settings: Settings) -> None:
    with connect_db(settings.db) as conn:
        conn.execute("select 1")


def _check_neo4j(settings: Settings) -> None:
    with connect_neo4j(settings.neo4j):
        pass


def _check_s3(settings: Settings) -> None:
    s3 = aws_client(settings, "s3")
    for bucket in (settings.raw_bucket, settings.bundle_bucket):
        s3.head_bucket(Bucket=bucket)


def run(settings: Settings) -> bool:
    targets: dict[str, Callable[[Settings], None] | None] = {
        "db": _check_db if settings.db else None,
        "neo4j": _check_neo4j if settings.neo4j else None,
        "s3": _check_s3,
    }
    ok = True
    for name, check in targets.items():
        if check is None:
            log.info("주소가 없어 건너뛴다", extra={"target": name})
            continue
        try:
            check(settings)
        except Exception:  # 하나가 실패해도 나머지를 마저 본다
            log.exception("연결 실패", extra={"target": name})
            ok = False
        else:
            log.info("연결 확인", extra={"target": name})
    return ok
