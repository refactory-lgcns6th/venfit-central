"""C v3.5.1. Preserve existing holds. Only public GET 504s have a longer retry budget."""

import math
import socket
import time
from datetime import datetime
from urllib.parse import urlsplit

from deployment import KOM_HOSTS
from engine import LocalInterrupt, Network, OriginHold, _disk, digest, now, save

DNS_WAIT = (60, 180, 600)
GATEWAY_WAIT = (600, 1800, 3600, 7200)


def reserve_existing_504(st, *, url_hash=None):
    """Caller confirms public C GET evidence and persists any change before network use."""
    reason = st.get("stop")
    if (
        st.get("inflight")
        or not isinstance(reason, str)
        or not reason.startswith("HTTP 504 ")
        or st.get("blocked")
        or st.get("denied")
        or st.get("type_stops")
    ):
        return False
    try:
        stamp = datetime.fromisoformat(reason[9:].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return False
        failed = stamp.timestamp()
    except (ValueError, OverflowError, OSError):
        return False
    previous = st.get("recovery", {})
    history = st.get("retry504", [])
    last = st.get("last", 0)
    until = st.get("cooldown_until", 0)
    if (
        not isinstance(previous, dict)
        or not isinstance(history, list)
        or not all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in (last, until))
        or failed <= 0
        or failed > time.time() + 60
    ):
        return False
    # v3.5 shared one slot between 303/504/timeout/reset. Retain the original evidence.
    own = previous.get("reserved504") is True
    if own and (
        not history
        or not isinstance(history[0], dict)
        or history[0].get("stop") != previous.get("reason")
    ):
        return False
    if history and not previous:
        return False
    used = int(bool(previous) and not own)
    if reason in (previous.get("reason"), previous.get("stop")):
        return False
    for row in history:
        used += 1
        if (
            not isinstance(row, dict)
            or row.get("attempt") != used
            or not isinstance(row.get("stop"), str)
            or row["stop"] == reason
        ):
            return False
    if used >= len(GATEWAY_WAIT):
        return False
    until = max(until, max(failed, last) + GATEWAY_WAIT[used])
    event = dict(stop=reason, at=now(), attempt=used + 1, until=until, url_hash=url_hash)
    if not previous:
        st["recovery"] = dict(reason=reason, at=event["at"], url_hash=url_hash, reserved504=True)
    st["retry504"] = history + [event]
    st["cooldown_until"] = until
    del st["stop"]
    return True


class Paused(BaseException):
    """Do not let Collector turn an operator pause into a failed product."""


class CampaignNetwork(Network):
    def __init__(self, folder, person, policy):
        super().__init__(folder, person, {k: dict(v) for k, v in policy.items()})
        self.komachine = False
        self.stopping = lambda: False
        self.notice = print
        self.tick = lambda: None
        self.exclude = lambda seconds: None
        self.restart_required = set()

    def reserve_reset(self, host, job, exc):
        # A connection reset returned no HTTP response. Reserve the same
        # per-origin allowance used for timeouts, including for robots GET.
        # Network.send writes this reservation as it clears inflight.
        st = self.hosts[host]
        if (
            job["method"] != "GET"
            or st.get("recovery")
            or st.get("stop")
            or job.get("http") is not None
        ):
            return False
        st["recovery"] = dict(
            at=now(),
            reason=type(exc).__name__,
            kind=job["kind"],
            url_hash=digest(job["url"].encode()),
            explicit_restart=True,
        )
        st["cooldown_until"] = max(time.time(), st["last"]) + 601
        self.restart_required.add(host)
        return True

    def enable_komachine(self):
        if self.person != "B" or any(self.policy.get(h, {}).get("owner") != "B" for h in KOM_HOSTS):
            raise PermissionError("코머신은 B 전담입니다.")
        self.komachine = True

    def missing_resource(self, job):
        # A removed product is scoped to its URL. A page redirect, an HTTP
        # denial or unexpected robots status retains the origin-level hold.
        return job.get("method") == "GET" and (
            (job["kind"] in ("image", "file") and job.get("http") in (302, 404))
            or (job["kind"] == "page" and job.get("http") == 404)
        )

    def fetch(self, job, delay, review=False):
        h = urlsplit(job["url"]).hostname
        if h in KOM_HOSTS:
            if not self.komachine or self.person != "B":
                raise PermissionError("코머신은 B의 지정 목록에서만 실행")
            if not review and not job.get("root", "").startswith("https://www.komachine.com/"):
                raise PermissionError("코머신 원문 식별 필요")
        st = self.hosts.get(h, {})
        status = st.get("skip", {}).get(digest(job["url"].encode()))
        if status and job.get("method") == "GET":
            job["previous_http"] = status
            raise PermissionError(f"기존 HTTP {status} · 재요청 제외")
        return super().fetch(job, delay, review)

    def _cooldown(self, host, st):
        # No state transition here if another stop is present.
        until = st.get("cooldown_until", 0)
        while until > time.time():
            if self.stopping():
                raise Paused()
            left = until - time.time()
            self.notice(f"{host} 일시 장애 · 남은 대기 {int(left + 0.99)}초", left)
            for _ in range(15):
                if self.stopping():
                    raise Paused()
                if time.time() >= until:
                    break
                time.sleep(min(1, max(0, until - time.time())))
        if until:
            st.pop("cooldown_until", None)
            _disk(save, self.state, self.hosts)

    def send(self, host, job, delay):
        st = self.hosts.setdefault(host, {})
        if st.get("stop") or st.get("inflight"):
            raise OriginHold(host, st.get("stop") or "이전 요청 중단 확인 필요")
        if host in self.restart_required:
            raise LocalInterrupt(host + " · 연결 끊김 · 같은 담당으로 다시 실행")
        if host in KOM_HOSTS and (not self.komachine or self.person != "B"):
            raise PermissionError("코머신은 B의 지정 목록에서만 실행")
        public = job["kind"] != "robots" and job["method"] == "GET"
        key = digest(job["url"].encode())
        if public and key in st.get("skip", {}):
            raise PermissionError("건너뛴 주소 재요청 제외")
        dns_attempt = 0
        while True:
            start = time.monotonic()
            self._cooldown(host, st)
            self.exclude(time.monotonic() - start)
            self.tick()
            if self.stopping():
                raise Paused()
            if st.get("stop") or st.get("inflight"):
                raise OriginHold(host, st.get("stop") or "이전 요청 중단 확인 필요")
            try:
                return super().send(host, job, delay)
            except LocalInterrupt as error:
                # Only confirmed resolver failures. An OS error reading an existing
                # HTTP stream or touching local storage must never replay the request.
                cause = error.__cause__
                if (
                    self.person != "C"
                    or job.get("method") != "GET"
                    or job.get("http") is not None
                    or st.get("stop")
                    or st.get("inflight")
                    or job.get("blocked")
                    or not isinstance(cause, (socket.gaierror, socket.herror))
                    or not str(error).startswith("PC 네트워크 또는 DNS 연결 확인 · ")
                    or dns_attempt >= len(DNS_WAIT)
                ):
                    raise
                wait = DNS_WAIT[dns_attempt]
                dns_attempt += 1
                st["cooldown_until"] = max(time.time() + wait, st.get("cooldown_until", 0))
                st["last_dns_retry"] = dict(at=now(), attempt=dns_attempt, url_hash=key, wait=wait)
                _disk(save, self.state, self.hosts)
                continue
            except (PermissionError, TimeoutError) as error:
                code = job.get("http")
                if isinstance(error, PermissionError) and self.missing_resource(job):
                    st.setdefault("skip", {})[key] = code
                    _disk(save, self.state, self.hosts)
                    raise
                cause = "TimeoutError" if isinstance(error, TimeoutError) else str(error)
                if cause == "HTTP 504" and self.person == "C":
                    if (
                        not public
                        or code != 504
                        or job.get("blocked")
                        or not reserve_existing_504(st, url_hash=key)
                    ):
                        raise
                    _disk(save, self.state, self.hosts)
                    job["prior_timeout"] = True
                    job["previous_http"] = job.pop("http")
                    continue
                # Strictly limited to a public GET after an observed transport failure.
                # Never touch robots responses or a prior origin hold.
                if (
                    not public
                    or st.get("recovery")
                    or st.get("inflight")
                    or cause not in ("TimeoutError", "HTTP 504", "HTTP 303")
                    or not st.get("stop", "").startswith(cause + " ")
                ):
                    raise
                st["recovery"] = dict(at=now(), reason=st.pop("stop"), url_hash=key)
                st["cooldown_until"] = max(time.time(), st["last"]) + 601
                if code == 303:
                    # The original address is never repeated or followed.
                    st.setdefault("skip", {})[key] = 303
                    _disk(save, self.state, self.hosts)
                    raise
                _disk(save, self.state, self.hosts)
                job["prior_timeout"] = True
                if code:
                    job["previous_http"] = code
                job.pop("http", None)
                # The reservation is durable before any wait. A second failure
                # falls through to Network's persistent stop even after restart.
