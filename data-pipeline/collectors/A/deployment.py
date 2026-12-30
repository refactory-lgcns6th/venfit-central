"""Validate one immutable supplementary assignment against the v3.3 policy."""

import csv
import hashlib
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from sites import identity

OWNERS = {"tradeKorea": "A", "buyKOREA": "A"}
BUY = "buykorea.org"
BUY_303 = "HTTP 303 2026-12-19T21:18:40.925487+00:00"
CDN = "focdn.gcdn.samsungsdscloud.com"
CDN_504 = "HTTP 504 2026-12-19T20:39:00.342579+00:00"


def remaining_stops(stops):
    return {h: r for h, r in stops.items() if (h, r) not in ((BUY, BUY_303), (CDN, CDN_504))}


PILOT = "102d4c49becc211856e6798e58612dc2f7b7da56a164e8b85d5f65503e81bf87"
POLICY = "c2fa3bdd0aebe0b8edc4decb884f24d6b067325d9eab6809ba29ac9c25b361c4"
LABELS = {
    "buyKOREA": "buyKOREA",
    "tradeKorea": "tradeKorea",
    "komachine": "코머신",
    "Daedanhae": "대단해",
    "SsangyongTMS": "쌍용TMS",
    "daara": "다아라",
    "DeviceMart": "디바이스마트",
}
TURNS = ""
KOM_HOSTS = ("www.komachine.com", "cdn.komachine.com")


def campaign_counts(person, manifest=None):
    if manifest is None:
        manifest = json.loads((Path(__file__).parent / "input/manifest.json").read_bytes())
    c = manifest["members"][person]
    return c["first"], c["total"]


def remaining_counts(rows, prior, stops):
    """Show the fresh installation's assignments separately from current work."""
    counts = Counter(
        {"배정": len(rows), "실측 보관": 0, "출처 잠금": 0, "긴급 실행 대상": 0, "실행 대상": 0}
    )
    for r in rows:
        if r["item_key"] in prior:
            counts["실측 보관"] += 1
        elif urlsplit(r["source_url"]).hostname in stops:
            counts["출처 잠금"] += 1
        else:
            counts["실행 대상"] += 1
            if r["wave"] == "1":
                counts["긴급 실행 대상"] += 1
    return counts


def validate(folder, policy):
    folder = Path(folder)
    data = json.loads((folder / "manifest.json").read_text(encoding="utf8"))
    members = data["members"]
    if (
        data.get("version") != "4.1"
        or set(members) != {"A"}
        or data.get("turns")
        or data.get("timeline")
        or set(data["files"]) != set(members)
        or set(data["reviews"]) != set(members)
    ):
        raise ValueError("4.1 추가 수집 단독 담당 배포본 확인 필요")
    if hashlib.sha256((folder.parent / "policy.json").read_bytes()).hexdigest() != POLICY:
        raise ValueError("기존 출처 정책 판본 불일치")
    pilot = (folder / "pilot.json").read_bytes()
    if hashlib.sha256(pilot).hexdigest() != PILOT or data["pilot_sha256"] != PILOT:
        raise ValueError("실측 대장 변경")
    prior = json.loads(pilot)
    prior["stops"] = remaining_stops(prior["stops"])
    rows = {}
    keys = set()
    urls = set()
    for p in members:
        f = folder / (p + ".csv")
        if hashlib.sha256(f.read_bytes()).hexdigest() != data["files"][p]:
            raise ValueError(f"{p}.csv가 배포 목록과 다릅니다. 원본을 다시 확인하세요.")
        with f.open(encoding="utf-8-sig", newline="") as fp:
            rows[p] = list(csv.DictReader(fp))
        first, total = campaign_counts(p, data)
        if not rows[p] or len(rows[p]) != total:
            raise ValueError(p + " 상품 수 확인")
        primary = members[p]["primary"]
        if type(primary) is not int or not 0 < first <= primary <= total:
            raise ValueError(p + " 긴급·본배정·예비 수량 확인")
        previous = 0
        sizes = Counter()
        started_buy = False
        sampled = set()
        for idx, r in enumerate(rows[p], 1):
            url = r["source_url"]
            key = r["item_key"]
            host = urlsplit(url)
            s, n, owner, _ = identity(url)
            rule = policy.get(host.hostname, {})
            paths = rule.get("paths", [])
            turn = r["turn"]
            active = key not in prior["reports"] and host.hostname not in prior["stops"]
            stage = int(r["stage"])
            sizes[stage] += 1
            if sizes[stage] > 80 or (started_buy and s == "tradeKorea"):
                raise ValueError(key + " 구간 크기 또는 쇼핑몰 순서 확인")
            started_buy |= s == "buyKOREA"
            if not (
                1 <= stage <= 99
                and stage in (previous, previous + 1)
                and (stage < 4) == (r["wave"] == "1")
                and active
                and int(r["seconds"]) > 0
            ):
                raise ValueError(key + " 구간 또는 실행 시간 확인")
            previous = stage
            if r["sample"]:
                sampled.add(key)
            if turn or owner != p:
                raise ValueError(key + " 출처 담당 불일치")
            if not (
                s in OWNERS
                and p == r["assignee"]
                and owner == OWNERS[s] == rule.get("owner")
                and rule.get("enabled")
                and rule.get("auto_check")
                and rule.get("sha256")
                and rule.get("review")
                and any(
                    (host.path.startswith(a) if a.endswith("/") else a == host.path) for a in paths
                )
                and "/p717482/" not in url.lower()
                and key == s + ":" + n
                and r["position"] == str(idx)
                and r["wave"] == ("1" if idx <= first else "2")
                and key not in keys
                and url not in urls
            ):
                raise ValueError(f"{p}.csv {idx}번 · 담당·순번·중복·경로·정책 확인")
            keys.add(key)
            urls.add(url)
        if previous != members[p].get("stages") or int(rows[p][first - 1]["stage"]) != 3:
            raise ValueError("긴급 또는 전체 구간 수 확인 필요")
        review = folder / ("review_" + p + ".csv")
        if hashlib.sha256(review.read_bytes()).hexdigest() != data["reviews"][p]:
            raise ValueError(p + " 검수 후보 목록 변경 · 원본에서 복원하세요")
        with review.open(encoding="utf-8-sig", newline="") as fp:
            reviewed = [x["상품 키"] for x in csv.DictReader(fp)]
            if set(reviewed) != sampled or len(sampled) != len(reviewed):
                raise ValueError(p + " 검수 후보 불일치")
        c = data["members"][p]
        remaining = remaining_counts(rows[p], prior["reports"], prior["stops"])
        active_rows = [v for v in rows[p] if int(v["seconds"]) > 0]
        urgent_rows = [v for v in active_rows if v["wave"] == "1"]
        if (
            Counter(v["item_key"].split(":")[0] for v in active_rows) != c["by_site"]
            or Counter(v["item_key"].split(":")[0] for v in urgent_rows) != c["urgent_sites"]
            or c["urgent_seconds"] != sum(int(v["seconds"]) for v in urgent_rows)
            or first != remaining["긴급 실행 대상"]
            or total != remaining["실행 대상"]
            or c.get("active", total) != total
            or c.get("urgent", first) != first
            or c["seconds"] != sum(int(v["seconds"]) for v in rows[p])
        ):
            raise ValueError(p + " 실행 수 또는 시간 불일치")
    return rows
