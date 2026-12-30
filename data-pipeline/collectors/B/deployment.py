"""Frozen store totals, one owner per store for the entire run."""

import csv
import hashlib
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from sites import identity

QUOTAS = {
    "buyKOREA": ("A", 350, 900),
    "tradeKorea": ("A", 150, 350),
    "komachine": ("B", 500, 1500),
    "Daedanhae": ("C", 400, 1000),
    "SsangyongTMS": ("C", 250, 500),
    "daara": ("D", 200, 500),
    "DeviceMart": ("D", 150, 250),
}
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
    if data.get("version") != "3.3" or data.get("turns") != TURNS or data.get("timeline") != []:
        raise ValueError("3.3 단독 담당 배포본 확인 필요")
    pilot = (folder / "pilot.json").read_bytes()
    if hashlib.sha256(pilot).hexdigest() != data["pilot_sha256"]:
        raise ValueError("실측 대장 변경")
    prior = json.loads(pilot)
    identity_data = [data["files"], data["pilot_sha256"], TURNS, data["version"]]
    if (
        hashlib.sha256(
            (json.dumps(identity_data, ensure_ascii=False, indent=2) + "\n").encode()
        ).hexdigest()
        != data["plan"]
    ):
        raise ValueError("실행 계획 변경")
    stages = Counter()
    rows = {}
    counts = Counter()
    keys = set()
    urls = set()
    for p in "ABCD":
        f = folder / (p + ".csv")
        if hashlib.sha256(f.read_bytes()).hexdigest() != data["files"][p]:
            raise ValueError(f"{p}.csv가 배포 목록과 다릅니다. 원본을 다시 확인하세요.")
        with f.open(encoding="utf-8-sig", newline="") as fp:
            rows[p] = list(csv.DictReader(fp))
        first, total = campaign_counts(p, data)
        if len(rows[p]) != total:
            raise ValueError(p + " 상품 수 확인")
        previous = 1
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
            if not (
                previous <= stage <= 4
                and (stage < 4) == (r["wave"] == "1")
                and (int(r["seconds"]) > 0) == active
            ):
                raise ValueError(key + " 구간 또는 실행 시간 확인")
            previous = stage
            stages[stage] += 1
            if r["sample"]:
                sampled.add(key)
            if turn or owner != p:
                raise ValueError(key + " 출처 담당 불일치")
            if not (
                s in QUOTAS
                and p == r["assignee"]
                and owner == QUOTAS[s][0] == rule.get("owner")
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
            counts[s, r["wave"]] += 1
        review = folder / ("review_" + p + ".csv")
        if hashlib.sha256(review.read_bytes()).hexdigest() != data["reviews"][p]:
            raise ValueError(p + " 검수 후보 목록 변경 · 원본에서 복원하세요")
        with review.open(encoding="utf-8-sig", newline="") as fp:
            if {x["상품 키"] for x in csv.DictReader(fp)} != sampled or len(sampled) != 20:
                raise ValueError(p + " 검수 후보 불일치")
        c = data["members"][p]
        remaining = remaining_counts(rows[p], prior["reports"], prior["stops"])
        active_rows = [v for v in rows[p] if int(v["seconds"]) > 0]
        urgent_rows = [v for v in active_rows if v["wave"] == "1"]
        if (
            Counter(v["item_key"].split(":")[0] for v in active_rows) != c["by_site"]
            or Counter(v["item_key"].split(":")[0] for v in urgent_rows) != c["urgent_sites"]
            or c["urgent_seconds"] != sum(int(v["seconds"]) for v in urgent_rows)
            or c["active"] != remaining["실행 대상"]
            or c["urgent"] != remaining["긴급 실행 대상"]
            or c["seconds"] != sum(int(v["seconds"]) for v in rows[p])
        ):
            raise ValueError(p + " 실행 수 또는 시간 불일치")
    for site, (_, urgent, total) in QUOTAS.items():
        if (counts[site, "1"], counts[site, "2"]) != (urgent, total - urgent):
            raise ValueError(site + " 차수별 배정 확인")
    if stages != {1: 400, 2: 600, 3: 1000, 4: 3000}:
        raise ValueError("구간별 수량 확인")
    return rows
