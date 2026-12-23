"""로그를 한 줄 JSON으로 표준 출력에 쓴다(CloudWatch Logs에서 필드로 찾는다)."""

import json
import logging
import sys
from datetime import UTC, datetime

_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # extra로 넘긴 값. 기본 필드를 덮지 못하게 먼저 넣는다
        entry = {k: v for k, v in vars(record).items() if k not in _STANDARD}
        entry |= {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 기본 인코딩에서 한글이 깨진다
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # Neo4j 드라이버는 연결 실패를 스스로도 적는다. 우리 로그와 겹치지 않게 한다
    logging.getLogger("neo4j").setLevel(logging.ERROR)
    logging.getLogger("botocore").setLevel(logging.WARNING)
    # httpx는 INFO로 주소 전체를 적는다. 공공 API 키가 주소에 들어 있다
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
