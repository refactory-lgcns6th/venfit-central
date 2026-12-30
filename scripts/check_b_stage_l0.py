"""기존 L0 함수를 가져와 실제 출력과 대조한다. DB와 네트워크는 사용하지 않는다."""

import argparse
import csv
import sys
from pathlib import Path


def offline(event, args):
    if event.startswith(("socket.", "sqlite3.connect", "subprocess.")):
        raise RuntimeError("외부 연결·DB·하위 프로세스 차단")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--handoff", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ingest.source_profile import load_profile

    profile = load_profile()
    sys.path.insert(0, str(args.handoff.resolve()))
    from scripts.run_batch import index
    from scripts.run_l0_to_l2 import documents, originals

    root = args.output
    products, links, files = index(root)
    with (root / "products.csv").open(encoding="utf-8-sig", newline="") as stream:
        count = len(list(csv.DictReader(stream)))
    if not (count == len(products) == len(files) == 100 and products.keys() == links.keys()):
        raise ValueError("L0 색인 수량 또는 상품 집합 불일치")
    seen = set()
    for key in products:
        (original,) = originals(root, links, files, key)
        (doc,) = documents(root, links, files, key, profile.source)
        pid = profile.product_id(doc["data"])
        if (
            key != f"{profile.source}:{pid}"
            or doc["l0_ref"] != original[2] + "#" + profile.document_suffix
            or doc["url"] != original[1]["URL"]
            or doc["document_type"] != "json"
        ):
            raise ValueError("L0 상품 또는 원문 연결 오류")
        seen.add(original[1]["SHA256"])
    if seen != set(files):
        raise ValueError("미연결 객체 발견")
    print(f"index={len(products)} originals={len(seen)} documents={count} id_matches={count}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # 외부 L0 리더의 예외에 원문 경로나 상품 정보가 포함될 수 있다.
        sys.exit(f"L0 대조 실패 ({type(exc).__name__})")
