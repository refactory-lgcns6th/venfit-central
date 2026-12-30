"""저장소 밖의 로컬 인수 설정. 설정값은 오류 메시지에 포함하지 않는다."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path


class ProfileError(ValueError):
    """설정값을 노출하지 않는 안내 문구."""


@dataclass(frozen=True)
class SourceProfile:
    source: str
    host: str
    script_id: str
    id_path: list[str]
    document_suffix: str

    def product_id(self, data):
        try:
            for field in self.id_path:
                data = data[field]
        except (KeyError, TypeError):
            raise ProfileError(
                "HTML 상품 ID를 찾을 수 없습니다. 설정의 id_path를 확인하세요."
            ) from None
        return str(data)


def load_profile():
    location = os.environ["VENFIT_B_PROFILE"]
    if not location:
        raise ProfileError("VENFIT_B_PROFILE에 설정 파일 경로를 지정하세요.")
    try:
        path = Path(location).resolve(strict=True)
        if any((p / ".git").exists() for p in path.parents):
            raise ProfileError("저장소 내부 설정 금지. 저장소 밖의 설정 파일을 지정하세요.")
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ProfileError(
            "설정 파일을 찾을 수 없습니다. VENFIT_B_PROFILE 경로를 확인하세요."
        ) from None
    except OSError:
        raise ProfileError(
            "설정 파일을 읽을 수 없습니다. 파일 경로와 읽기 권한을 확인하세요."
        ) from None
    try:
        config = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProfileError("설정 JSON을 읽을 수 없습니다. 문법과 중첩 깊이를 확인하세요.") from None
    if not isinstance(config, dict):
        raise ProfileError("설정 파일의 최상위 값을 JSON 객체로 작성하세요.")
    for key in SourceProfile.__annotations__:
        if key not in config:
            raise ProfileError(f"필수 설정 항목 누락. {key} 값을 지정하세요.")
    profile = SourceProfile(**{key: config[key] for key in SourceProfile.__annotations__})
    if not (
        isinstance(profile.source, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", profile.source)
    ):
        raise ProfileError(
            "설정 source는 영문 소문자나 숫자로 시작하고 소문자, 숫자, _, -만 사용하세요."
        )
    if not isinstance(profile.host, str) or not re.fullmatch(r"[a-z0-9.-]+", profile.host):
        raise ProfileError("설정 host에는 영문 소문자, 숫자, 점, 하이픈만 사용하세요.")
    for key in ("script_id", "document_suffix"):
        if not isinstance(config[key], str) or not config[key].strip():
            raise ProfileError(f"설정 {key}에 비어 있지 않은 문자열을 입력하세요.")
    if not (
        isinstance(profile.id_path, list)
        and profile.id_path
        and all(isinstance(s, str) and s.strip() for s in profile.id_path)
    ):
        raise ProfileError("설정 id_path에 상품 ID까지의 항목 이름을 문자열 목록으로 지정하세요.")
    return profile
