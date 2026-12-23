import pytest

from common.retry import retry


def flaky(failures, error=ConnectionError):
    calls = []

    def call():
        calls.append(1)
        if len(calls) <= failures:
            raise error("끊김")
        return "ok"

    return call, calls


def test_retries_with_growing_delay():
    call, calls = flaky(2)
    delays = []
    assert retry(call, on=ConnectionError, base_delay=1, sleep=delays.append) == "ok"
    assert len(calls) == 3
    assert 0.5 <= delays[0] <= 1 <= delays[1] <= 2


def test_raises_last_error_after_all_attempts():
    call, calls = flaky(9)
    with pytest.raises(ConnectionError):
        retry(call, on=ConnectionError, attempts=3, sleep=lambda _: None)
    assert len(calls) == 3


def test_other_errors_are_not_retried():
    call, calls = flaky(1, ValueError)
    with pytest.raises(ValueError):
        retry(call, on=ConnectionError, sleep=lambda _: None)
    assert len(calls) == 1
