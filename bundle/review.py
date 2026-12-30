"""검수 후보를 생성한다. 승인·서명·발행은 하지 않는다."""

import hashlib
import json
import logging
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from bundle.assets import (
    GraphFile,
    _digest,
    _require,
    _schemas,
    _validate_graph_metadata,
    _validated_vectors,
    _vendor_refs,
)
from bundle.publish import _download
from bundle.run import BundleError, _store, write_vendor_tar
from bundle.tables import load_tables
from common.clients import aws_client, connect_db

log = logging.getLogger(__name__)


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "입력 JSON 키 중복")
    return result


def _input(path):
    _require(not path.is_symlink() and path.is_file(), "입력 파일 누락 또는 경로 오류")
    return path


def _preview(path):
    with _input(path).open(encoding="utf-8-sig") as stream:
        events = [json.loads(line, object_pairs_hook=_unique) for line in stream if line.strip()]
    results = [e for e in events if "vendor_version" in e]
    _require(
        len(results) == 1
        and results[0].get("logger") == "bundle.preview"
        and events[0].get("command") == "bundle-preview"
        and "ok" not in events[0]
        and events[-1].get("command") == "bundle-preview"
        and events[-1].get("ok") is True
        and sum(e.get("command") == "bundle-preview" for e in events) == 2,
        "미리보기 성공 결과 한 건 필요",
    )
    return results[0]


def _validate_plan(plan):
    status = plan["status"]
    version = plan["vendor_version"]
    _require(
        type(version) is int
        and 0 < version < 2**63
        and status in ("initial", "changed", "unchanged")
        and (status != "initial" or version == 1)
        and (status != "changed" or version > 1),
        "미리보기 판본 오류",
    )


def _copy_vectors(source, target, terms, dimension):
    digest = hashlib.sha256()
    with source.open("rb") as stream, target.open("xb") as out:

        def rows():
            for line in stream:
                row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
                _require(
                    isinstance(row, dict)
                    and row.keys() == {"term_id", "definition", "vector"}
                    and isinstance(row["vector"], list),
                    "벡터 행 형식 오류",
                )
                digest.update(line)
                out.write(line)
                yield row["term_id"], row["definition"], row["vector"]

        for _ in _validated_vectors(terms, rows(), dimension):
            pass
    return digest.hexdigest()


def prepare(settings, preview, source, output):
    return _prepare(settings, _preview(preview), lambda name: _input(source / name), output)


def _prepare(settings, plan, get_file, output):
    _require(not output.exists() and not output.is_symlink(), "이미 존재하는 출력 경로")
    _validate_plan(plan)
    meta = json.loads(
        get_file("metadata.json").read_text(encoding="utf-8"), object_pairs_hook=_unique
    )
    _require(
        meta.keys() == {"graph", "schemas", "model_id", "dimension", "embedding_version"},
        "추천 자료 항목 오류",
    )
    _require(
        isinstance(meta["model_id"], str)
        and meta["model_id"].strip()
        and meta["model_id"] == settings.embedding_model_id
        and meta["dimension"] == settings.embedding_dimensions,
        "임베딩 모델 또는 차원 불일치",
    )
    embedding = meta["embedding_version"]
    _require(type(embedding) is int and 0 < embedding < 2**63, "임베딩 판본 오류")
    info = meta["graph"]
    for key in ("labels", "relationships"):
        names = info[key]
        _require(isinstance(names, list) and len(set(names)) == len(names), "그래프 이름 목록 오류")
        info[key] = tuple(names)
    _require(type(info["delta"]) is bool, "그래프 종류 오류")
    name = "graph.cypher" if info["delta"] else "graph.dump"
    graph = GraphFile(path=get_file(name), sha256="", **info)
    _validate_graph_metadata(graph)
    _require(not graph.delta or graph.version > 1, "변경문 기준 판본 누락")
    if plan["status"] == "initial":
        _require(embedding == graph.version == 1, "최초 추천 자료 판본 오류")

    # 임시 업체 전체본과 검사용 스키마 파일은 최종 폴더 밖에 둔다.
    with TemporaryDirectory(dir=output.parent) as directory:
        root = Path(directory)
        tables = load_tables()
        with connect_db(settings.db, autocommit=True) as conn:
            conn.read_only = True
            tar, digest = write_vendor_tar(conn, tables, root)
        _require(digest == plan["vendor_sha256"], "미리보기 이후 업체 전체본 변경")
        terms, ids = _vendor_refs(tar, tables, root)
        _schemas(meta["schemas"], ids, root, {})
        tar.unlink()
        package = root / "package"
        package.mkdir(mode=0o700)
        shutil.copyfile(graph.path, package / name)
        _require((package / name).stat().st_size > 0, "빈 그래프 파일")
        info["sha256"] = _digest(package / name)
        vectors = _copy_vectors(
            get_file("vectors.jsonl"), package / "vectors.jsonl", terms, meta["dimension"]
        )
        meta.update(
            vendor_version=plan["vendor_version"], vendor_sha256=digest, vectors_sha256=vectors
        )
        raw = json.dumps(
            meta, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        (package / "review.json").write_bytes(raw)
        package.rename(output)
    return dict(
        vendor_version=plan["vendor_version"],
        graph_version=graph.version,
        embedding_version=embedding,
        schemas=len(meta["schemas"]),
        vectors=len(terms),
        review_sha256=hashlib.sha256(raw).hexdigest(),
    )


def _prepare_s3(settings, prefix):
    bucket = settings.raw_bucket
    s3 = aws_client(settings, "s3")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        output = root / "review"
        _download(s3, bucket, f"{prefix}/preview.json", root / "preview.json")
        plan = json.loads((root / "preview.json").read_bytes(), object_pairs_hook=_unique)
        _require(set(plan) == {"status", "vendor_version", "vendor_sha256"}, "미리보기 형식 오류")

        def get_file(name):
            path = root / name
            _download(s3, bucket, f"{prefix}/input/{name}", path)
            return path

        result = _prepare(settings, plan, get_file, output)
        doc = json.loads((output / "review.json").read_bytes())
        graph = "graph.cypher" if doc["graph"]["delta"] else "graph.dump"
        # 검수 목록을 마지막에 저장해야 중단된 작업이 검수 대상으로 보이지 않는다.
        for name, sha in (
            (graph, doc["graph"]["sha256"]),
            ("vectors.jsonl", doc["vectors_sha256"]),
            ("review.json", result["review_sha256"]),
        ):
            _store(s3, bucket, f"{prefix}/review/{name}", output / name, sha)
        return result


def run(settings, args):
    if settings.db is None:
        log.error("DB 주소가 없다")
        return False
    try:
        if args.s3_prefix is not None:
            result = _prepare_s3(settings, args.s3_prefix)
        else:
            result = prepare(
                settings, Path(args.preview), Path(args.input_dir), Path(args.output_dir)
            )
    except BundleError as error:
        log.error(str(error))
        return False
    except Exception as error:
        log.error("검수 폴더 생성 중단", extra={"error": type(error).__name__})
        return False
    log.info("검수 후보 생성 완료. 별도 승인 필요", extra=result)
    return True
