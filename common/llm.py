"""Bedrock 호출 틀: 하루 상한, 같은 요청은 한 번만, 장애 때만 대체 모델.

LLM에 보내는 것은 공개 부품 스펙뿐이다. 임베딩에는 품목 정의와 고객사가 동의한 입고 품목명도 보낸다.
그 밖의 고객사 정보와 개인정보는 넣지 않는다.
요청 형식 출처: Bedrock 사용 설명서의 structured-output, 모델 카드(claude-haiku-5-5, gpt-6-luna),
model-parameters-titan-embed-text
"""

import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import psycopg
from botocore.exceptions import ClientError, ConnectionError, HTTPClientError, ReadTimeoutError
from psycopg.types.json import Jsonb

from common.clients import aws_client
from common.config import Settings
from common.retry import retry

log = logging.getLogger(__name__)

# 모델 쪽 장애. 재시도해도 이러면 대체 모델로 바꾼다
_OUTAGE = {
    "InternalServerException",
    "ModelErrorException",
    "ModelNotReadyException",
    "ModelTimeoutException",
    "ServiceUnavailableException",
}
_BUSY = {"ThrottlingException"}
ATTEMPTS = 3


class DailyLimitError(Exception):
    """오늘 부를 수 있는 횟수를 다 썼다. 남은 일은 다음 날 이어서 한다."""


class OutputError(Exception):
    """답이 중간에 끊겼거나 거절됐거나 JSON이 아니다. 저장하지 않는다."""


class _TemporaryError(Exception):
    def __init__(self, cause: Exception, *, outage: bool):
        super().__init__(type(cause).__name__)
        self.cause = cause
        self.outage = outage


def bedrock_client(settings: Settings):
    # boto3가 몰래 재시도하면 상한에서 빠지므로 끄고, 여기서 세면서 재시도한다.
    # 새 스키마의 첫 호출은 90초쯤 걸릴 수 있다
    return aws_client(settings, "bedrock-runtime", max_retries=0, read_timeout=180)


class Llm:
    """conn은 autocommit이어야 한다. 뒤에서 실패해도 센 횟수와 받은 결과가 남는다."""

    def __init__(
        self,
        settings: Settings,
        conn: psycopg.Connection,
        bedrock,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not conn.autocommit:
            raise ValueError("autocommit 연결이 필요하다")
        self._settings = settings
        self._conn = conn
        self._bedrock = bedrock
        self._sleep = sleep
        self._down: set[str] = set()  # 이번 실행에서 장애를 본 모델

    def ask_json(
        self,
        *,
        model_id: str,
        system: str,
        text: str,
        schema_name: str,
        schema: dict[str, Any],
        max_tokens: int = 16_000,
    ) -> Any:
        """schema에 맞는 JSON을 받는다. max_tokens에는 모델이 생각하는 데 쓰는 양도 들어간다.

        schema의 object마다 additionalProperties: false를 적고, 모든 필드를 required에 넣는다.
        대체 모델이 답한 결과도 저장하고 다시 쓴다. 다시 받으려면 llm_results에서 model_id로 지운다.
        """
        request = {
            "system": [{"text": system}],
            "messages": [{"role": "user", "content": [{"text": text}]}],
            "inferenceConfig": {"maxTokens": max_tokens},
            "outputConfig": {
                "textFormat": {
                    "type": "json_schema",
                    "structure": {
                        "jsonSchema": {
                            "name": schema_name,
                            "schema": json.dumps(schema, ensure_ascii=False),
                        }
                    },
                }
            },
        }
        return self._once(
            {"model": model_id, "converse": request},
            lambda: self._converse_with_fallback(model_id, request),
        )

    def embed(self, text: str) -> list[float]:
        """정의 임베딩. 고객사와 값이 같아야 하므로 대체 모델을 쓰지 않는다."""
        model_id = self._settings.embedding_model_id
        dimensions = self._settings.embedding_dimensions
        body = {"inputText": text, "dimensions": dimensions, "normalize": True}

        def call():
            answer = self._call(
                lambda: self._bedrock.invoke_model(
                    modelId=model_id,
                    body=json.dumps(body, ensure_ascii=False),
                    accept="application/json",
                    contentType="application/json",
                )
            )
            data = json.loads(answer["body"].read())
            if len(data["embedding"]) != dimensions:
                raise OutputError(f"임베딩이 {dimensions}차원이 아니다")
            return model_id, data["embedding"], data["inputTextTokenCount"], 0

        try:
            return self._once({"model": model_id, "invoke": body}, call)
        except _TemporaryError as error:
            raise error.cause from None

    def _once(self, request: dict, call: Callable[[], tuple[str, Any, int, int]]) -> Any:
        text = json.dumps(request, ensure_ascii=False, sort_keys=True)
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        saved = self._conn.execute(
            "select result from llm_results where request_hash = %s", (key,)
        ).fetchone()
        if saved:
            return saved[0]
        model_id, result, input_tokens, output_tokens = call()
        self._conn.execute(
            "insert into llm_results (request_hash, model_id, result, input_tokens, output_tokens)"
            " values (%s, %s, %s, %s, %s) on conflict do nothing",
            (key, model_id, Jsonb(result), input_tokens, output_tokens),
        )
        return result

    def _converse_with_fallback(self, model_id: str, request: dict):
        fallback = self._settings.fallback_model_id
        if model_id not in self._down:
            try:
                return self._converse(model_id, request)
            except _TemporaryError as error:
                if not error.outage or model_id == fallback:
                    raise error.cause from None
            self._down.add(model_id)
            log.warning(
                "모델이 장애라 이번 실행에서는 대체 모델을 쓴다",
                extra={"model_id": model_id, "fallback_model_id": fallback},
            )
        try:
            return self._converse(fallback, request)
        except _TemporaryError as error:
            raise error.cause from None

    def _converse(self, model_id: str, request: dict):
        if "openai." in model_id:
            # GPT-6 Luna는 Converse에서 이 값을 따로 줘야 스키마를 지킨다
            strict = {"text": {"format": {"strict": True}}}
            request = request | {"additionalModelRequestFields": strict}
        answer = self._call(lambda: self._bedrock.converse(modelId=model_id, **request))
        if answer["stopReason"] != "end_turn":
            raise OutputError(f"답이 끝까지 오지 않았다: {answer['stopReason']}")
        # 생각한 내용(reasoningContent)이 앞에 올 수 있다
        content = answer["output"]["message"]["content"]
        text = "".join(block["text"] for block in content if "text" in block)
        try:
            result = json.loads(text)
        except ValueError:
            raise OutputError("답이 JSON이 아니다") from None
        return model_id, result, answer["usage"]["inputTokens"], answer["usage"]["outputTokens"]

    def _call(self, call: Callable[[], dict]) -> dict:
        def attempt():
            self._count()
            try:
                return call()
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code in _OUTAGE or code in _BUSY:
                    raise _TemporaryError(error, outage=code in _OUTAGE) from error
                raise
            except (HTTPClientError, ConnectionError) as error:
                # 연결 실패는 우리 쪽 네트워크 문제일 수 있어 장애로 보지 않는다
                outage = isinstance(error, ReadTimeoutError)
                raise _TemporaryError(error, outage=outage) from error

        return retry(
            attempt, on=_TemporaryError, attempts=ATTEMPTS, base_delay=2.0, sleep=self._sleep
        )

    def _count(self) -> None:
        """부르기 전에 센다. 실패한 호출도 비용이 들 수 있어 되돌리지 않는다."""
        limit = self._settings.llm_daily_call_limit
        counted = None
        if limit > 0:
            counted = self._conn.execute(
                """
                insert into llm_call_days as d (day, calls)
                values ((now() at time zone 'Asia/Seoul')::date, 1)
                on conflict (day) do update set calls = d.calls + 1 where d.calls < %s
                returning calls
                """,
                (limit,),
            ).fetchone()
        if counted is None:
            raise DailyLimitError(f"오늘 LLM 호출 {limit}회를 다 썼다")
