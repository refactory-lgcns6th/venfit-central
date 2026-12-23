"""배치 명령: python -m common.cli <명령>. Fargate 작업이 명령만 바꿔 같은 이미지를 쓴다."""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence

from bundle import run as bundle
from common import check, migrate
from common.config import ConfigError, Settings, load_settings
from common.logs import setup_logging

log = logging.getLogger(__name__)


def _not_implemented(_settings: Settings) -> bool:
    # 성공으로 끝내면 스케줄이 잘 돈 것처럼 보이므로 실패로 끝낸다
    log.error("아직 구현하지 않은 명령이다")
    return False


# 명령 -> (설명, 함수). 함수는 성공이면 True를 돌려준다
COMMANDS: dict[str, tuple[str, Callable[[Settings], bool]]] = {
    "daily": ("매일 도는 전체 배치(수집, 용어집, 묶음)", _not_implemented),
    "migrate": ("중앙 DB 테이블 변경 적용", migrate.run),
    "glossary": ("품목 용어집 생성", _not_implemented),
    "bundle": ("배포 묶음 만들기와 서명", bundle.run),
    "check": ("DB, Neo4j, S3 연결 확인", check.run),
}


def main(argv: Sequence[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(prog="venfit-central")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, (description, _) in COMMANDS.items():
        subparsers.add_parser(name, help=description)
    command = parser.parse_args(argv).command

    try:
        settings = load_settings(os.environ)
    except ConfigError as error:
        log.error(str(error))
        return 1

    log.info("시작", extra={"command": command})
    try:
        ok = COMMANDS[command][1](settings)
    except Exception:
        log.exception("예상하지 못한 오류", extra={"command": command})
        ok = False
    log.info("끝", extra={"command": command, "ok": ok})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
