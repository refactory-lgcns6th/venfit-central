"""잠깐 끊긴 연결을 다시 시도한다. AWS 호출은 boto3가 스스로 재시도하므로 여기 쓰지 않는다."""

import logging
import random
import time
from collections.abc import Callable

log = logging.getLogger(__name__)


def retry[T](
    call: Callable[[], T],
    *,
    on: type[Exception] | tuple[type[Exception], ...],
    attempts: int = 4,
    base_delay: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """`on` 예외일 때만 간격을 두 배씩 늘려 다시 부른다. 마지막 실패는 그대로 올린다.

    예외에 retry_after(초)가 있으면 적어도 그만큼 기다린다.
    """
    if attempts < 1:
        raise ValueError("attempts는 1 이상이어야 한다")
    for attempt in range(1, attempts):
        try:
            return call()
        except on as error:
            delay = base_delay * 2 ** (attempt - 1) * random.uniform(0.5, 1.0)
            delay = max(delay, getattr(error, "retry_after", 0.0))
            log.warning(
                "다시 시도한다",
                extra={"attempt": attempt, "error": type(error).__name__, "delay": round(delay, 2)},
            )
            sleep(delay)
    return call()
