"""환경 변수 읽기.

이름은 venfit-infra-central batch.tf의 작업 정의와 같다. 한쪽을 바꾸면 다른 쪽도 바꾼다.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field


class ConfigError(Exception):
    """환경 변수가 없거나 형식이 틀리다. 메시지에 값은 넣지 않는다."""


@dataclass(frozen=True)
class DbSettings:
    host: str
    port: int
    name: str
    user: str
    password: str = field(repr=False)
    sslmode: str = "require"


@dataclass(frozen=True)
class Neo4jSettings:
    uri: str
    user: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class Settings:
    region: str
    raw_bucket: str
    bundle_bucket: str
    signing_key_id: str
    signals_prefix: str
    graph_prefix: str
    schema_prefix: str
    signal_min_customers: int
    spec_model_id: str
    schema_model_id: str
    fallback_model_id: str
    embedding_model_id: str
    embedding_dimensions: int
    llm_daily_call_limit: int
    public_api_keys: Mapping[str, str] = field(repr=False)
    # 인프라에서 enable_central_db, enable_central_neo4j로 끄면 주소가 오지 않는다
    db: DbSettings | None
    neo4j: Neo4jSettings | None


class _Reader:
    """문제를 모아 두었다가 한 번에 알린다."""

    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.problems: list[str] = []

    def text(self, name: str) -> str:
        value = self.env.get(name, "").strip()
        if not value:
            self.problems.append(f"{name}: 값이 없다")
        return value

    def positive_int(self, name: str) -> int:
        value = self.text(name)
        if not value:
            return 0
        if not (value.isascii() and value.isdigit()) or int(value) < 1:
            self.problems.append(f"{name}: 1 이상의 정수여야 한다")
            return 0
        return int(value)

    def json_strings(self, name: str, required: tuple[str, ...] = ()) -> dict[str, str]:
        value = self.text(name)
        if not value:
            return {}
        try:
            data = json.loads(value)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            self.problems.append(f"{name}: 값이 문자열인 JSON 객체여야 한다")
            return {}
        missing = [key for key in required if not data.get(key)]
        if missing:
            self.problems.append(f"{name}: {', '.join(missing)} 값이 없다")
        return data


def _read_db(r: _Reader) -> DbSettings | None:
    if not r.env.get("DB_HOST"):
        return None
    # RDS가 관리하는 비밀 값
    credentials = r.json_strings("DB_CREDENTIALS", required=("username", "password"))
    return DbSettings(
        host=r.text("DB_HOST"),
        port=r.positive_int("DB_PORT"),
        name=r.text("DB_NAME"),
        user=credentials.get("username", ""),
        password=credentials.get("password", ""),
        # 노트북 PostgreSQL만 disable로 둔다. AWS에서는 넣지 않아 require가 된다
        sslmode=r.env.get("DB_SSLMODE") or "require",
    )


def _read_neo4j(r: _Reader) -> Neo4jSettings | None:
    if not r.env.get("NEO4J_URI"):
        return None
    return Neo4jSettings(
        uri=r.text("NEO4J_URI"),
        user=r.text("NEO4J_USER"),
        password=r.text("NEO4J_PASSWORD"),
    )


def load_settings(env: Mapping[str, str]) -> Settings:
    r = _Reader(env)
    settings = Settings(
        # Fargate는 AWS_REGION을 넣어 주지만 boto3는 AWS_DEFAULT_REGION만 읽어서 직접 넘긴다
        region=env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or "ap-northeast-2",
        raw_bucket=r.text("RAW_BUCKET"),
        bundle_bucket=r.text("BUNDLE_BUCKET"),
        signing_key_id=r.text("SIGNING_KEY_ID"),
        signals_prefix=r.text("SIGNALS_PREFIX"),
        graph_prefix=r.text("GRAPH_PREFIX"),
        schema_prefix=r.text("SCHEMA_PREFIX"),
        signal_min_customers=r.positive_int("SIGNAL_MIN_CUSTOMERS"),
        spec_model_id=r.text("SPEC_MODEL_ID"),
        schema_model_id=r.text("SCHEMA_MODEL_ID"),
        fallback_model_id=r.text("FALLBACK_MODEL_ID"),
        embedding_model_id=r.text("EMBEDDING_MODEL_ID"),
        embedding_dimensions=r.positive_int("EMBEDDING_DIMENSIONS"),
        llm_daily_call_limit=r.positive_int("SPEC_LLM_DAILY_CALL_LIMIT"),
        public_api_keys=r.json_strings("PUBLIC_API_KEYS"),
        db=_read_db(r),
        neo4j=_read_neo4j(r),
    )
    if r.problems:
        raise ConfigError("환경 변수를 확인한다: " + "; ".join(r.problems))
    return settings
