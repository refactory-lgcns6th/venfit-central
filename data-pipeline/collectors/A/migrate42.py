"""One-time review of the historical 4.1 buyKOREA CDN budget, offline only."""

import json
import time
from datetime import datetime
from urllib.parse import urlsplit

from backfill42 import _evidence
from deployment import CDN, CDN_504
from engine import digest, get, inspect, now, save
from recovery import reserve_existing_504


def authentic(folder, doc, row):
    records = doc["records"]
    seq = row["seq"]
    parent = row["parent_seq"]
    if not (
        type(seq) is int
        and type(parent) is int
        and 1 <= parent < seq <= len(records)
        and records[seq - 1] is row
        and records[parent - 1]["seq"] == parent
        and records[parent - 1]["sha256"] == row["parent"]
        and records[0]["kind"] == "page"
        and records[0]["http"] == 200
        and records[0]["status"] == "확보"
        and records[parent - 1]["root"] == doc["root"]
    ):
        return False
    get(folder, records[0]["sha256"])
    return bool(list(_evidence(folder, doc, [row])))


def stamp(s):
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing offset")
    return dt.timestamp()


def eligible(x, root, paths):
    u = urlsplit(x["url"])
    return (
        x.get("kind") == "image"
        and x.get("method") == "GET"
        and x.get("body") == ""
        and not x.get("blocked")
        and x.get("root") == root
        and u.scheme == "https"
        and u.netloc == CDN
        and u.path.startswith(tuple(paths))
        and ".." not in u.path
        and "%" not in u.path.replace("%20", "")
        and not u.fragment
    )


def legacy(folder, rows, st, paths):
    history = st.get("retry504", [])
    if not history or len(history) > 3 or history[0]["stop"] != CDN_504:
        return
    if st.get("recovery", {}).get("stop") != "HTTP 504 2026-12-19T20:28:43.878235+00:00":
        return
    times = []
    for n, event in enumerate(history, 2):
        if event["attempt"] != n or not event["stop"].startswith("HTTP 504 "):
            return
        t = stamp(event["stop"][9:])
        if t > time.time() + 60 or (times and t <= times[-1]):
            return
        times.append(t)
    stop = st.get("stop", "")
    failed = stamp(stop[9:]) if stop else None
    if stop and (failed <= times[-1] or abs(failed - st["last"]) > 60 or failed > time.time() + 60):
        return
    successes = []
    problems = []
    for item in rows:
        key = item["item_key"]
        if not key.startswith("buyKOREA:"):
            continue
        p = folder / "reports" / "buyKOREA" / (key.split(":")[1] + ".json")
        if not p.is_file() or p.resolve() != p:
            continue
        report = json.loads(p.read_bytes())
        root = item["source_url"]
        if (
            report["product"] != key
            or report["root"] != root
            or report["owner"] != "A"
            or report["records"][0]["url"] != root
        ):
            continue
        start, end = stamp(report["started"]), stamp(report["finished"])
        for x in report["records"]:
            if x.get("http") not in (200, 504) or not eligible(x, root, paths):
                continue
            if (
                x.get("status") == "확보"
                and x["http"] == 200
                and x.get("origin") == "신규"
                and not x.get("replayed")
                and x.get("sha256")
            ):
                when = stamp(x["recorded"])
                if start <= when <= end and times[0] < when < (failed or time.time() + 1):
                    successes.append((when, x, report))
            if (
                failed
                and start <= failed <= end
                and x["http"] == 504
                and x.get("reason") == "HTTP 504"
                and not x.get("sha256")
                and not x.get("replayed")
                and x.get("status") == "보류"
            ):
                problems.append((x, report))
    if not successes or (failed and len(problems) != 1):
        return
    when, x, report = max(successes, key=lambda v: v[0])
    if not authentic(folder, report, x):
        return
    raw = get(folder, x["sha256"])
    if not inspect("image", raw, x["mime"], x["url"]).get("size"):
        return
    through = sum(t < when for t in times)
    if not through:
        return
    candidate = dict(st)
    candidate["retry504_reset42"] = dict(
        through=through, at=x["recorded"], url_hash=digest(x["url"].encode()), reason="migration"
    )
    if failed:
        bad, doc = problems[0]
        if not authentic(folder, doc, bad):
            return
        h = digest(bad["url"].encode())
        if h in st.get("skip", {}) or not reserve_existing_504(candidate, url_hash=h):
            return
        candidate["migration42"]["resume_hash"] = h
    return candidate


def migrate(folder, net, rows):
    if net.person != "A":
        return
    st = net.hosts.get(CDN)
    if not st or "migration42" in st:
        return
    state = dict(st, migration42={"at": now(), "prior_stop": st.get("stop", "")})
    if not any(
        st.get(k)
        for k in (
            "inflight",
            "blocked",
            "denied",
            "type_stops",
            "observed_robots_sha256",
            "retry504_exhausted42",
            "retry504_reset42",
        )
    ) and (not st.get("stop") or st["stop"].startswith("HTTP 504 ")):
        try:
            candidate = legacy(folder, rows, state, net.policy[CDN]["paths"])
        except (
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            ValueError,
            OSError,
            OverflowError,
            PermissionError,
        ):
            candidate = None
        if candidate:
            state = candidate
            print("기존 실수신 이미지 검증 · 504 연속 실패 횟수 재계산", flush=True)
    if state.get("stop"):
        print("이미지 서버 기존 중단 유지", state["stop"], flush=True)
    net.hosts[CDN] = state
    save(net.state, net.hosts)
