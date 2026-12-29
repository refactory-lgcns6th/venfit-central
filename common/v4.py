"""비공개 문서의 고정 판본에서 중앙 V4 한 파일만 가져온다."""

import hashlib
import subprocess
import sys
from pathlib import Path

FILE = "V4__central_schema_v6_0.sql"
SHA256 = "21fa6cfc89e7c1b9860e09bbc5b284c0394b236bf950fc4a6a365229526e7335"
REVISION = "0773c844b1f501f5d80dc08838430a0f47590273"


def docs_repo() -> Path:
    # .agents/docs-sync.sh와 같이 연결된 작업 폴더가 아닌 본 저장소 옆에서 읽는다.
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], encoding="utf-8"
    )
    return Path(common.strip()).parent.parent / "venfit-docs"


def install(directory: Path, data: bytes) -> None:
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("중앙 V4 설치 파일의 해시가 다르다")
    target = directory / FILE
    if target.exists():
        if target.read_bytes() != data:
            raise ValueError("기존 V4가 다르므로 덮어쓰지 않는다")
        return
    with target.open("xb") as out:
        out.write(data)


if __name__ == "__main__":
    path = f"db/migrations/{FILE}"
    if sys.argv[1:] == ["--ci"]:
        command = [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/refactory-lgcns6th/venfit-docs/contents/{path}?ref={REVISION}",
        ]
    else:
        command = ["git", "-C", str(docs_repo()), "show", f"{REVISION}:{path}"]
    install(Path("migrations"), subprocess.check_output(command))
