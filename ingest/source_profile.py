"""저장소 밖의 로컬 인수 설정. 설정값은 오류 메시지에 포함하지 않는다."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SourceProfile:
    source: str
    host: str
    script_id: str
    id_path: list[str]
    document_suffix: str

    def product_id(self, data):
        for field in self.id_path:
            data = data[field]
        return str(data)


def load_profile():
    path = Path(os.environ["VENFIT_B_PROFILE"]).resolve(strict=True)
    if any((p / ".git").exists() for p in path.parents):
        raise ValueError("저장소 내부 설정 금지")
    config = json.loads(path.read_bytes())
    profile = SourceProfile(**{key: config[key] for key in SourceProfile.__annotations__})
    if not (
        re.fullmatch(r"[a-z0-9][a-z0-9_-]*", profile.source)
        and re.fullmatch(r"[a-z0-9.-]+", profile.host)
        and isinstance(profile.id_path, list)
        and profile.id_path
        and all(
            isinstance(s, str) and s.strip()
            for s in (profile.script_id, profile.document_suffix, *profile.id_path)
        )
    ):
        raise ValueError("인수 설정 오류")
    return profile
