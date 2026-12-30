"""별도로 확인한 검수 목록의 SHA-256으로 발행 입력을 고정한다."""

import hashlib
import json
import logging
from pathlib import Path

from bundle.assets import GraphFile, publish_assets
from bundle.publish import CONTRACT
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


def _inputs(settings, directory, expected):
    raw = _file(directory, "review.json").read_bytes()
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
    path = _file(directory, "graph.cypher" if info["delta"] else "graph.dump")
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

    vectors = _vectors(_file(directory, "vectors.jsonl"), review.pop("vectors_sha256"))
    return dict(**review, graph=graph, check_graph=checked, vectors=vectors)


def run(settings, args):
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        inputs = _inputs(settings, Path(args.review_dir), args.review_sha256)
        with connect_db(settings.db, autocommit=True) as conn:
            conn.read_only = True
            number = publish_assets(
                conn,
                aws_client(settings, "s3", max_retries=0),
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
