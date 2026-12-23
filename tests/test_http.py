import json
import logging
import uuid

import httpx
import pytest

from collector.http import Fetcher, FetchError, TemporaryFetchError
from common.logs import setup_logging

ADDRESSES = {
    "api.example": ["93.184.216.34"],
    "other.example": ["93.184.216.35"],
    "inside.example": ["10.0.0.5"],
    "mixed.example": ["93.184.216.34", "127.0.0.1"],
    "mapped.example": ["::ffff:169.254.170.2"],
}


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def resolve(host):
    if host in ADDRESSES:
        return ADDRESSES[host]
    if host.replace(".", "").isdigit():
        return [host]
    raise OSError("없는 호스트")


def fetcher(handler, **options):
    fake = FakeTime()
    options = {"resolve": resolve, "clock": fake.clock, "sleep": fake.sleep} | options
    return Fetcher(transport=httpx.MockTransport(handler), **options), fake


def test_returns_page():
    client, _ = fetcher(
        lambda r: httpx.Response(200, content=b"ok", headers={"content-type": "text/html"})
    )
    page = client.get("https://api.example/a", {"q": "볼트"})
    assert (page.body, page.content_type) == (b"ok", "text/html")


def test_waits_between_calls_to_same_host_only():
    client, fake = fetcher(lambda r: httpx.Response(200), min_interval=2)
    client.get("https://api.example/1")
    client.get("https://other.example/1")
    assert fake.sleeps == []
    client.get("https://api.example/2")
    assert fake.sleeps == [2]


def test_retries_temporary_errors_and_obeys_retry_after():
    answers = [
        httpx.Response(429, headers={"retry-after": "30"}),
        httpx.Response(503, headers={"retry-after": "99999"}),
        httpx.Response(200, content=b"ok"),
    ]
    client, fake = fetcher(lambda r: answers.pop(0), min_interval=0)
    assert client.get("https://api.example/").body == b"ok"
    assert fake.sleeps == [30, 60]


def test_gives_up_after_all_attempts():
    calls = []

    def broken(request):
        calls.append(1)
        raise httpx.ConnectError("끊김", request=request)

    client, _ = fetcher(broken, attempts=3)
    with pytest.raises(TemporaryFetchError):
        client.get("https://api.example/")
    assert len(calls) == 3


def test_does_not_retry_permanent_errors():
    calls = []
    client, _ = fetcher(lambda r: calls.append(1) or httpx.Response(404))
    with pytest.raises(FetchError) as error:
        client.get("https://api.example/")
    assert error.value.status == 404
    assert len(calls) == 1


def test_follows_redirect_and_stops_loops():
    def handler(request):
        if request.url.path == "/a":
            return httpx.Response(302, headers={"location": "https://other.example/b"})
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"location": "/loop"})
        return httpx.Response(200, content=b"b")

    client, _ = fetcher(handler)
    assert client.get("https://api.example/a").url == "https://other.example/b"
    with pytest.raises(FetchError, match="여러 번"):
        client.get("https://api.example/loop")


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.170.2/v2/credentials",
        "http://127.0.0.1:5000/",
        "http://inside.example/",
        "http://mixed.example/",
        "http://mapped.example/",
        "file:///etc/passwd",
    ],
)
def test_never_calls_internal_addresses(target):
    called = []

    def handler(request):
        called.append(request.url.host)
        return httpx.Response(302, headers={"location": target})

    client, _ = fetcher(handler)
    with pytest.raises(FetchError):
        client.get(target)
    assert called == []
    with pytest.raises(FetchError):
        client.get("https://api.example/")
    assert called == ["api.example"]


def test_stops_large_or_slow_bodies():
    client, _ = fetcher(lambda r: httpx.Response(200, content=b"x" * 11), max_bytes=10)
    with pytest.raises(FetchError, match="크다"):
        client.get("https://api.example/")

    fake = FakeTime()

    def slow():
        for _ in range(100):
            fake.now += 10
            yield b"x"

    client, _ = fetcher(
        lambda r: httpx.Response(200, content=slow()),
        clock=fake.clock,
        sleep=fake.sleep,
        max_seconds=60,
    )
    with pytest.raises(FetchError, match="60초"):
        client.get("https://api.example/")


@pytest.mark.parametrize("failure", ["status", "network", "ok"])
def test_api_key_is_never_logged(capsys, failure):
    def handler(request):
        if failure == "network":
            raise httpx.ReadTimeout(f"실패 {request.url}", request=request)
        return httpx.Response(500 if failure == "status" else 200)

    # 오류 기록에는 소스 줄도 찍히므로 키를 코드에 적지 않는다
    key = uuid.uuid4().hex
    setup_logging()
    client, _ = fetcher(handler, attempts=2)
    try:
        client.get(f"https://api.example/v1/{key}", {"serviceKey": key})
    except FetchError:
        logging.getLogger("test").exception("수집 실패")
    logging.getLogger("test").info("끝")
    out = capsys.readouterr().out
    assert [json.loads(line) for line in out.splitlines()]
    assert key not in out
