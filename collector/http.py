"""공공 API와 업체 홈페이지에서 가져오기: 호출 간격, 재시도, 크기·시간 제한.

- 공공 API 키가 주소에 들어가는 곳이 많아 로그와 오류에는 호스트만 남긴다.
- 홈페이지는 믿을 수 없는 곳이다. 내부 주소(Fargate 자격 증명 주소 등)로 넘겨도 따라가지 않는다.
"""

import ipaddress
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

import httpx

from common.retry import retry

USER_AGENT = "venfit-central/0.1 (+https://github.com/refactory-lgcns6th/venfit-central)"
MAX_REDIRECTS = 5
MAX_RETRY_AFTER = 60.0
_RETRY_STATUS = {429, 500, 502, 503, 504}


class FetchError(Exception):
    """가져오지 못했다. 메시지에 주소 전체를 넣지 않는다."""

    def __init__(self, host: str, reason: str, *, status: int | None = None):
        super().__init__(f"{host}: {reason}")
        self.host = host
        self.status = status


class TemporaryFetchError(FetchError):
    """잠시 뒤 다시 하면 될 수 있다. retry_after초는 기다린다."""

    retry_after: float = 0.0


@dataclass(frozen=True)
class Page:
    url: str = field(repr=False)  # 넘겨진 뒤의 마지막 주소. 키가 들어 있을 수 있다
    content_type: str
    body: bytes = field(repr=False)


def resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return (getattr(ip, "ipv4_mapped", None) or ip).is_global


def _retry_after(value: str | None) -> float:
    """Retry-After 헤더(초 또는 날짜). 읽을 수 없으면 0."""
    if not value:
        return 0.0
    try:
        seconds = float(value) if value.isdigit() else None
        if seconds is None:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
    except ValueError:
        return 0.0
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


class Fetcher:
    """`with Fetcher(...) as fetcher:`로 쓴다. 한 스레드에서만 쓴다."""

    def __init__(
        self,
        *,
        min_interval: float = 1.0,
        attempts: int = 4,
        max_bytes: int = 50 * 1024 * 1024,
        max_seconds: float = 120.0,
        transport: httpx.BaseTransport | None = None,
        resolve: Callable[[str], list[str]] = resolve,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._min_interval = min_interval
        self._attempts = attempts
        self._max_bytes = max_bytes
        self._max_seconds = max_seconds
        self._resolve = resolve
        self._clock = clock
        self._sleep = sleep
        self._last_call: dict[str, float] = {}
        self._client = httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=transport,
            trust_env=False,
        )

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *_: object) -> None:
        self._client.close()

    def get(self, url: str, params: Mapping[str, str] | None = None) -> Page:
        try:
            request = self._client.build_request("GET", url, params=params)
        except httpx.InvalidURL:
            raise FetchError("(주소 오류)", "주소를 읽을 수 없다") from None
        return retry(
            lambda: self._follow(request),
            on=TemporaryFetchError,
            attempts=self._attempts,
            sleep=self._sleep,
        )

    def _follow(self, request: httpx.Request) -> Page:
        for _ in range(MAX_REDIRECTS + 1):
            result = self._send(request)
            if isinstance(result, Page):
                return result
            request = result
        raise FetchError(request.url.host, "너무 여러 번 다른 주소로 넘긴다")

    def _send(self, request: httpx.Request) -> Page | httpx.Request:
        host = request.url.host
        self._require_public(request.url)
        self._wait_turn(host)
        deadline = self._clock() + self._max_seconds
        # httpx 오류에는 주소가 들어 있을 수 있어 원래 예외를 잇지 않는다(from None)
        try:
            response = self._client.send(request, stream=True)
            try:
                if response.next_request is not None:
                    return response.next_request
                self._require_ok(host, response)
                body = self._read(host, response, deadline)
            finally:
                response.close()
        except httpx.InvalidURL:
            raise FetchError(host, "넘겨진 주소를 읽을 수 없다") from None
        except (httpx.RemoteProtocolError, httpx.NetworkError, httpx.TimeoutException) as error:
            raise TemporaryFetchError(host, type(error).__name__) from None
        except httpx.HTTPError as error:
            raise FetchError(host, type(error).__name__) from None
        return Page(str(response.url), response.headers.get("content-type", ""), body)

    def _require_public(self, url: httpx.URL) -> None:
        if url.scheme not in {"http", "https"} or not url.host:
            raise FetchError(url.host or "(호스트 없음)", "http, https 주소가 아니다")
        try:
            addresses = self._resolve(url.host)
        except (OSError, UnicodeError):
            raise TemporaryFetchError(url.host, "호스트를 찾을 수 없다") from None
        # 확인한 뒤 DNS가 바뀌는 경우까지 막지는 못한다
        if not addresses or not all(_is_public(a) for a in addresses):
            raise FetchError(url.host, "공개 주소가 아니다")

    def _wait_turn(self, host: str) -> None:
        last = self._last_call.get(host)
        if last is not None:
            wait = last + self._min_interval - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last_call[host] = self._clock()

    def _require_ok(self, host: str, response: httpx.Response) -> None:
        status = response.status_code
        if status in _RETRY_STATUS:
            error = TemporaryFetchError(host, f"HTTP {status}", status=status)
            error.retry_after = _retry_after(response.headers.get("retry-after"))
            raise error
        if status != 200:
            raise FetchError(host, f"HTTP {status}", status=status)

    def _read(self, host: str, response: httpx.Response, deadline: float) -> bytes:
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > self._max_bytes:
                raise FetchError(host, f"{self._max_bytes}바이트보다 크다")
            if self._clock() > deadline:
                raise FetchError(host, f"{self._max_seconds:g}초 안에 받지 못했다")
        return bytes(body)
