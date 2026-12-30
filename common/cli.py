"""배치 명령: python -m common.cli <명령>. Fargate 작업이 명령만 바꿔 같은 이미지를 쓴다."""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence

from bundle import assets_cli, preview, publish
from bundle import run as bundle
from bundle.review import run as review_package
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
    "daily": ("매일 도는 전체 배치(수집, 품목 표현과 정의 임베딩, 묶음)", _not_implemented),
    "migrate": ("중앙 DB 테이블 변경 적용", migrate.run),
    "bundle": ("배포 묶음 만들기와 서명", bundle.run),
    "check": ("DB, Neo4j, S3 연결 확인", check.run),
}


def _review_prefix(value):
    prefix = value.removesuffix("/")
    if (
        not prefix.isprintable()
        or "\\" in prefix
        or any(part.strip() in {"", ".", ".."} for part in prefix.split("/"))
    ):
        raise argparse.ArgumentTypeError("RAW_BUCKET 안의 작업 폴더 경로 필요")
    return prefix


def main(argv: Sequence[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(prog="venfit-central")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, (description, _) in COMMANDS.items():
        subparsers.add_parser(name, help=description)
    package = subparsers.add_parser(
        "bundle-review", help="추천 자료 검수 폴더 생성", allow_abbrev=False
    )
    package.add_argument("--preview", help="bundle-preview 성공 로그 파일")
    package.add_argument("--input-dir", help="추천 자료 입력 폴더")
    package.add_argument("--output-dir", help="새로 만들 검수 폴더")
    delta = subparsers.add_parser("bundle-delta", help="직전 업체 판본에 변경분 추가")
    delta.add_argument("--previous-contract", required=True, help="직전 배포 계약 판본")
    plan = subparsers.add_parser("bundle-preview", help="발행 전 업체 판본과 전체본 해시 확인")
    for cmd in (plan, package):
        cmd.add_argument("--s3-prefix", type=_review_prefix, help="RAW_BUCKET 안의 작업 폴더 경로")
    assets = subparsers.add_parser(
        "bundle-assets", help="검수한 업체와 추천 자료 통합 발행", allow_abbrev=False
    )
    source = assets.add_mutually_exclusive_group(required=True)
    source.add_argument("--review-dir", help="로컬 검수 폴더")
    source.add_argument("--review-s3-prefix", help="RAW_BUCKET 안의 검수 폴더 경로")
    assets.add_argument("--review-sha256", required=True, help="별도로 확인한 검수 목록 SHA-256")
    for command_parser in (plan, assets):
        mode = command_parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--initial", action="store_true", help="최초 공급에만 사용")
        mode.add_argument("--previous-contract", help="직전 배포 계약 판본")
    args = parser.parse_args(argv)
    command = args.command
    if command == "bundle-review":
        local = (args.preview, args.input_dir, args.output_dir)
        if args.s3_prefix is None and not all(local):
            package.error("로컬 미리보기와 입력·출력 폴더 또는 --s3-prefix 필요")
        if args.s3_prefix is not None and any(v is not None for v in local):
            package.error("로컬 경로와 --s3-prefix 동시 사용 불가")

    try:
        settings = load_settings(os.environ)
    except ConfigError as error:
        log.error(str(error))
        return 1

    if getattr(args, "s3_prefix", None) and (
        not settings.raw_bucket or settings.raw_bucket == settings.bundle_bucket
    ):
        log.error("별도 RAW_BUCKET 설정 필요")
        return 1

    log.info("시작", extra={"command": command})
    try:
        if command == "bundle-assets":
            ok = assets_cli.run(settings, args)
        elif command == "bundle-preview":
            ok = preview.run(settings, args.initial, args.previous_contract, args.s3_prefix)
        elif command == "bundle-delta":
            ok = publish.run(settings, args.previous_contract)
        elif command == "bundle-review":
            ok = review_package(settings, args)
        else:
            ok = COMMANDS[command][1](settings)
    except Exception:
        log.exception("예상하지 못한 오류", extra={"command": command})
        ok = False
    log.info("끝", extra={"command": command, "ok": ok})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
