"""별도로 확인한 검수 목록의 SHA-256으로 발행 입력을 고정한다."""

import hashlib
import json
import logging
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from bundle.assets import GraphFile, publish_assets
from bundle.publish import CONTRACT, _download
from bundle.run import BundleError
from common.clients import aws_client, connect_db

log = logging.getLogger(__name__)


def _file(directory, name):
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise BundleError("검수 파일 누락 또는 잘못된 경로")
    return path


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise BundleError("검수 자료의 JSON 키 중복")
    return result


def _vectors(path, expected):
    # 발행기는 모든 행을 소비한 다음에만 서명·저장한다. 읽은 바이트를 그대로 검증한다.
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for line in stream:
            digest.update(line)
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
            if (
                not isinstance(row, dict)
                or row.keys() != {"term_id", "definition", "vector"}
                or not isinstance(row["vector"], list)
            ):
                raise BundleError("벡터 행 형식 오류")
            yield row["term_id"], row["definition"], row["vector"]
    if digest.hexdigest() != expected:
        raise BundleError("벡터 파일 해시 불일치")


def _inputs(settings, directory, expected, *, s3, prefix):
    def file(name, sha256):
        # 목록의 경로를 신뢰하지 않고 두 입력 방식에 같은 고정 파일명만 사용한다.
        if prefix is not None:
            key = f"{prefix}/{name}"
            if _download(s3, settings.raw_bucket, key, directory / name) != sha256:
                raise BundleError(f"검수 파일 해시 불일치 ({name})")
        return _file(directory, name)

    raw = file("review.json", expected).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise BundleError("검수 목록 해시 불일치")
    review = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(review, dict) or review.keys() != {
        "vendor_version",
        "vendor_sha256",
        "graph",
        "schemas",
        "model_id",
        "dimension",
        "embedding_version",
        "vectors_sha256",
    }:
        raise BundleError("검수 목록 형식 오류")
    if (
        review["model_id"] != settings.embedding_model_id
        or review["dimension"] != settings.embedding_dimensions
    ):
        raise BundleError("검수 모델 또는 차원 불일치")

    info = review.pop("graph")
    for field in ("labels", "relationships"):
        names = info[field]
        if not isinstance(names, list) or len(set(names)) != len(names):
            raise BundleError("그래프 이름 목록 오류")
        info[field] = tuple(names)
    if type(info["delta"]) is not bool:
        raise BundleError("그래프 종류 오류")
    path = file("graph.cypher" if info["delta"] else "graph.dump", info["sha256"])
    graph = GraphFile(path=path, **info)

    def checked(_path, dataset, vendor_sha256):
        entry = (dataset["deltas"] or [dataset["full"]])[-1]
        return (
            vendor_sha256 == review["vendor_sha256"]
            and entry["version"] == graph.version
            and entry["sha256"] == graph.sha256
            and entry["node_count"] == graph.nodes
            and entry["relationship_count"] == graph.edges
        )

    vectors_sha = review.pop("vectors_sha256")
    vectors = _vectors(file("vectors.jsonl", vectors_sha), vectors_sha)
    return dict(**review, graph=graph, check_graph=checked, vectors=vectors)


def run(settings, args):
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        with ExitStack() as stack:
            prefix = args.review_s3_prefix
            s3 = None
            if prefix is None:
                directory = Path(args.review_dir)
            else:
                prefix = prefix.removesuffix("/")
                if (
                    not prefix.isprintable()
                    or "\\" in prefix
                    or any(part.strip() in {"", ".", ".."} for part in prefix.split("/"))
                ):
                    raise BundleError("RAW_BUCKET 안의 검수 폴더 경로 오류")
                directory = Path(stack.enter_context(TemporaryDirectory()))
                s3 = aws_client(settings, "s3", max_retries=0)
            inputs = _inputs(settings, directory, args.review_sha256, s3=s3, prefix=prefix)
            # 벡터 검증이 행 중간에서 멈춰도 임시 폴더보다 파일을 먼저 닫는다.
            stack.callback(inputs["vectors"].close)
            conn = stack.enter_context(connect_db(settings.db, autocommit=True))
            conn.read_only = True
            number = publish_assets(
                conn,
                s3 or aws_client(settings, "s3", max_retries=0),
                aws_client(settings, "kms", max_retries=0),
                bucket=settings.bundle_bucket,
                key_id=settings.signing_key_id,
                initial=args.initial,
                previous_contract=CONTRACT if args.initial else args.previous_contract,
                **inputs,
            )
    except BundleError as error:
        log.error(str(error))
        return False
    except Exception as error:
        log.error("통합 발행 중단", extra={"error": type(error).__name__})
        return False
    if number is None:
        log.info("변경 없음")
    else:
        log.info("업체와 추천 자료 발행 완료", extra={"version": number})
    return True
