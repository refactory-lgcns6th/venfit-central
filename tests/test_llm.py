import io
import json
from dataclasses import replace

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from botocore.stub import Stubber

from common.clients import connect_db
from common.config import load_settings
from common.llm import DailyLimitError, Llm, OutputError, bedrock_client
from common.migrate import apply, load_migrations

pytestmark = pytest.mark.services

HAIKU = "global.anthropic.claude-haiku-5-5"
LUNA = "global.openai.gpt-6-luna"
TITAN = "amazon.titan-embed-text-v2:0"
SCHEMA = {
    "type": "object",
    "properties": {"length": {"type": "string"}},
    "required": ["length"],
    "additionalProperties": False,
}


def answer(result='{"length": "20mm"}', stop="end_turn"):
    return {
        "output": {
            "message": {
                "role": "assistant",
                "content": [
                    {"reasoningContent": {"reasoningText": {"text": "생각"}}},
                    {"text": result},
                ],
            }
        },
        "stopReason": stop,
        "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        "metrics": {"latencyMs": 1},
    }


def failure(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


class FakeBedrock:
    """모델마다 돌려줄 답을 차례로 준다. 마지막 답은 되풀이한다."""

    def __init__(self, **answers):
        self.answers = {"haiku": [answer()], "luna": [answer()]} | answers
        self.calls = []

    def converse(self, *, modelId, **request):
        self.calls.append(modelId)
        answers = self.answers["haiku" if modelId == HAIKU else "luna"]
        result = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def conn(database):
    with connect_db(database, autocommit=True) as connection:
        apply(connection, load_migrations())
        yield connection


@pytest.fixture
def make(conn, env):
    def build(bedrock, limit=500):
        settings = replace(
            load_settings(env),
            fallback_model_id=LUNA,
            embedding_model_id=TITAN,
            embedding_dimensions=1024,
            llm_daily_call_limit=limit,
        )
        return Llm(settings, conn, bedrock, sleep=lambda _: None)

    return build


def ask(llm, text="M8 x 20mm"):
    return llm.ask_json(
        model_id=HAIKU, system="나눈다", text=text, schema_name="spec", schema=SCHEMA
    )


def counted(conn):
    return conn.execute("select coalesce(sum(calls), 0) from llm_call_days").fetchone()[0]


def test_same_request_is_called_once(make, conn):
    bedrock = FakeBedrock()
    assert ask(make(bedrock)) == {"length": "20mm"}
    assert ask(make(bedrock)) == {"length": "20mm"}  # 다음 실행에서도
    assert bedrock.calls == [HAIKU]
    ask(make(bedrock), "M10")
    assert counted(conn) == len(bedrock.calls) == 2


def test_daily_limit_includes_retries_and_keeps_saved_results(make, conn):
    bedrock = FakeBedrock(haiku=[answer(), failure("ThrottlingException")])
    llm = make(bedrock, limit=3)
    ask(llm)
    with pytest.raises(DailyLimitError):
        ask(llm, "M10")
    assert len(bedrock.calls) == counted(conn) == 3
    assert ask(llm) == {"length": "20mm"}

    conn.execute("update llm_call_days set day = day - 1")
    bedrock.answers["haiku"] = [answer()]
    ask(llm, "M10")


def test_zero_limit_blocks_every_call(make):
    bedrock = FakeBedrock()
    with pytest.raises(DailyLimitError):
        ask(make(bedrock, limit=0))
    assert bedrock.calls == []


@pytest.mark.parametrize(
    "error", [failure("ServiceUnavailableException"), ReadTimeoutError(endpoint_url="x")]
)
def test_fallback_only_during_outage(make, conn, error):
    bedrock = FakeBedrock(haiku=[error])
    llm = make(bedrock)
    ask(llm)
    ask(llm, "M10")  # 한 번 장애를 보면 이번 실행에서는 Haiku를 다시 부르지 않는다
    assert bedrock.calls == [HAIKU] * 3 + [LUNA] * 2
    assert conn.execute("select distinct model_id from llm_results").fetchall() == [(LUNA,)]


@pytest.mark.parametrize(
    ("error", "calls"),
    [
        (failure("ThrottlingException"), 3),
        (EndpointConnectionError(endpoint_url="x"), 3),
        (failure("AccessDeniedException"), 1),
        (failure("ValidationException"), 1),
    ],
)
def test_no_fallback_for_other_errors(make, error, calls):
    bedrock = FakeBedrock(haiku=[error])
    with pytest.raises(type(error)):
        ask(make(bedrock))
    assert bedrock.calls == [HAIKU] * calls


@pytest.mark.parametrize(
    "bad", [answer(stop="max_tokens"), answer(stop="content_filtered"), answer("아니오")]
)
def test_bad_output_is_not_saved(make, conn, bad):
    with pytest.raises(OutputError):
        ask(make(FakeBedrock(haiku=[bad])))
    assert conn.execute("select count(*) from llm_results").fetchone() == (0,)


def expected(**extra):
    return {
        "system": [{"text": "나눈다"}],
        "messages": [{"role": "user", "content": [{"text": "M8 x 20mm"}]}],
        "inferenceConfig": {"maxTokens": 16_000},
        "outputConfig": {
            "textFormat": {
                "type": "json_schema",
                "structure": {"jsonSchema": {"name": "spec", "schema": json.dumps(SCHEMA)}},
            }
        },
    } | extra


def test_requests_match_bedrock_api(make):
    """Stubber는 boto3가 가진 API 정의로 요청과 응답 형식을 검사한다."""
    client = boto3.client(
        "bedrock-runtime",
        region_name="ap-northeast-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
        config=boto3.session.Config(retries={"max_attempts": 0}),
    )
    vector = [0.5] * 1024
    with Stubber(client) as stub:
        for _ in range(3):
            stub.add_client_error(
                "converse",
                "ServiceUnavailableException",
                http_status_code=503,
                expected_params=expected(modelId=HAIKU),
            )
        strict = {"text": {"format": {"strict": True}}}
        stub.add_response(
            "converse", answer(), expected(modelId=LUNA, additionalModelRequestFields=strict)
        )
        body = json.dumps({"embedding": vector, "inputTextTokenCount": 3}).encode()
        stub.add_response(
            "invoke_model",
            {"body": io.BytesIO(body), "contentType": "application/json"},
            {
                "modelId": TITAN,
                "body": '{"inputText": "볼트", "dimensions": 1024, "normalize": true}',
                "accept": "application/json",
                "contentType": "application/json",
            },
        )
        llm = make(client)
        assert ask(llm) == {"length": "20mm"}
        assert llm.embed("볼트") == vector
        assert llm.embed("볼트") == vector
        stub.assert_no_pending_responses()


def test_client_does_not_retry_by_itself(env):
    config = bedrock_client(load_settings(env)).meta.config
    assert (config.retries["total_max_attempts"], config.read_timeout) == (1, 180)
