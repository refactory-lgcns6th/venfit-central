import pytest

from common.config import ConfigError, load_settings


def test_reads_task_definition_values(env):
    settings = load_settings(env)
    assert settings.db.user == "venfit_admin"
    assert settings.db.password == "db-pass"
    assert settings.db.sslmode == "require"
    assert settings.neo4j.uri == "bolt://10.0.0.1:7687"
    assert settings.embedding_dimensions == 1024
    assert settings.region == "ap-northeast-2"


def test_secrets_are_not_in_repr(env):
    text = repr(load_settings(env))
    for secret in ("db-pass", "neo4j-pass", "api-key"):
        assert secret not in text


def test_db_and_neo4j_can_be_turned_off(env):
    del env["DB_HOST"], env["NEO4J_URI"]
    settings = load_settings(env)
    assert settings.db is None
    assert settings.neo4j is None


def test_reports_all_problems_at_once_without_values(env):
    del env["RAW_BUCKET"]
    env["SIGNAL_MIN_CUSTOMERS"] = "0"
    env["DB_CREDENTIALS"] = "secret-but-not-json"
    with pytest.raises(ConfigError) as error:
        load_settings(env)
    message = str(error.value)
    for name in ("RAW_BUCKET", "SIGNAL_MIN_CUSTOMERS", "DB_CREDENTIALS"):
        assert name in message
    assert "secret-but-not-json" not in message


@pytest.mark.parametrize("value", ['{"username":"a"}', "{}", "[]", '{"username":"a","password":1}'])
def test_rejects_incomplete_db_credentials(env, value):
    env["DB_CREDENTIALS"] = value
    with pytest.raises(ConfigError, match="DB_CREDENTIALS"):
        load_settings(env)
