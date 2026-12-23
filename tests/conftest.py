import pytest


@pytest.fixture
def env() -> dict[str, str]:
    """AWS 작업 정의가 넣어 주는 값과 같은 모양."""
    return {
        "DB_HOST": "db.example",
        "DB_PORT": "5432",
        "DB_NAME": "venfit",
        "DB_CREDENTIALS": '{"username":"venfit_admin","password":"db-pass"}',
        "NEO4J_URI": "bolt://10.0.0.1:7687",
        "NEO4J_USER": "neo4j",
        "NEO4J_PASSWORD": "neo4j-pass",
        "RAW_BUCKET": "raw",
        "BUNDLE_BUCKET": "bundle",
        "SIGNING_KEY_ID": "arn:aws:kms:ap-northeast-2:000000000000:key/test",
        "SIGNALS_PREFIX": "signals/",
        "SIGNAL_MIN_CUSTOMERS": "3",
        "GRAPH_PREFIX": "graph/",
        "SCHEMA_PREFIX": "schema/",
        "SPEC_MODEL_ID": "spec",
        "SCHEMA_MODEL_ID": "schema",
        "FALLBACK_MODEL_ID": "fallback",
        "EMBEDDING_MODEL_ID": "embedding",
        "EMBEDDING_DIMENSIONS": "1024",
        "SPEC_LLM_DAILY_CALL_LIMIT": "500",
        "PUBLIC_API_KEYS": '{"data_go_kr":"api-key"}',
    }
