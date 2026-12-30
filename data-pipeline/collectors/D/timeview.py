"""Local-only estimates of active collection time, separate from downtime."""

import json
import time
from collections import Counter
from html import escape

from engine import load, now
from engine import save as save
from engine import write as write
from resources32 import view


def duration(seconds):
    m = max(0, round(seconds / 60))
    if not m:
        return "1분 미만" if seconds > 0 else "0분"
    return (f"{m // 60}시간 " if m >= 60 else "") + f"{m % 60}분"


class Tracker:
    def __init__(self, folder, person, rows, state, primary=None):
        self.folder = folder
        self.person = person
        self.rows = {r["item_key"]: r for r in rows if int(r.get("seconds", 0)) > 0}
        self.primary = len(self.rows) if primary is None else primary
        self.reserve_keys = {k for i, k in enumerate(self.rows, 1) if i > self.primary}
        self.stage_count = len({r.get("stage") for r in rows})
        self.timing = load(folder / "durations.json", {})
        self.state = state
        self.begin = None
        self.active = None
        self.screen = folder / "현황.html"
        self.last = 0
        self.excluded = 0
        self.cooling = False
        self.message = "시작 준비"
        self.work = load(folder / "elapsed32.json", {})
        self.warnings = []
        self.previous = 0
        print("진행 현황", self.screen)

    def start(self, row):
        self.active = row["item_key"]
        self.previous = self.work.get(self.active, 0)
        self.begin = time.monotonic()
        self.excluded = 0
        self.show(self.current())

    def current(self):
        return (
            "예비 자동 수집 중 · " if self.active in self.reserve_keys else "수집 중 · "
        ) + self.active

    def tick(self):
        if self.active and time.monotonic() - self.last >= 15:
            self.show(self.current())

    def delay(self, seconds):
        self.excluded += seconds

    def checkpoint(self):
        if self.begin is not None:
            self.work[self.active] = max(
                self.previous,
                round(self.previous + time.monotonic() - self.begin - self.excluded, 2),
            )
            view(self.folder / "elapsed32.json", json.dumps(self.work).encode())

    def finish(self):
        if self.begin is not None:
            self.checkpoint()
            self.timing[self.active] = self.work.pop(self.active)
            view(self.folder / "durations.json", json.dumps(self.timing).encode())
            view(self.folder / "elapsed32.json", json.dumps(self.work).encode())
        self.begin = self.active = None

    def estimate(self):
        pending = Counter()
        base = Counter()
        actual = Counter()
        held = 0
        for key, r in self.rows.items():
            store = key.split(":")[0]
            secs = int(r["seconds"])
            if key not in self.state:
                pending[store, r["wave"]] += secs
            elif self.state[key][0] == "요청 보류":
                held += 1
            elif key in self.timing:
                actual[store] += self.timing[key]
                base[store] += secs
        times = Counter()
        for (store, wave), value in pending.items():
            ratio = (actual[store] + 1200) / (base[store] + 1200)
            times[wave] += value * max(0.4, min(2.5, ratio))
        if self.active and self.active in self.rows and self.begin is not None:
            r = self.rows[self.active]
            elapsed = max(0, self.previous + time.monotonic() - self.begin - self.excluded)
            times[r["wave"]] = max(1, times[r["wave"]] - min(elapsed, int(r["seconds"])))
        return len(self.rows.keys() & self.state.keys()), held, times["1"], sum(times.values())

    def show(self, reason, wait=0, *, quiet=False):
        self.last = time.monotonic()
        self.message = reason
        n, held, urgent, total = self.estimate()
        size = len(self.rows)
        if self.active:
            self.checkpoint()
        stats = Counter()
        for k in self.rows.keys() & self.state.keys():
            raw, verdict, _ = self.state[k]
            if raw == "요청 보류":
                label = "held"
            elif verdict == "복구 필요":
                label = "damaged"
            elif verdict == "웹 상세 없음" or raw == "미확보":
                label = "missing"
            elif verdict == "자동 검사 이상 없음":
                label = "passed"
            elif verdict == "외부 대체본만 미확보":
                label = "alternative"
            elif verdict == "부분 확보":
                label = "partial"
            elif verdict == "대조 대기":
                label = "unchecked"
            else:
                label = "review"
            stats[label] += 1
        passed = stats["passed"]
        counts = {
            k: stats[k]
            for k in (
                "passed",
                "partial",
                "missing",
                "damaged",
                "review",
                "alternative",
                "unchecked",
            )
        }
        counts.update(pending=size - n, attempted=n - held)
        extra = len(self.reserve_keys & self.state.keys())
        counts.update(
            primary=self.primary,
            primary_processed=n - extra,
            reserve=len(self.reserve_keys),
            reserve_processed=extra,
            stage_count=self.stage_count,
        )
        summary = f"자동 통과 {passed:,}/{size:,} · 부분 확보 {stats['partial']} · 미확보 {stats['missing']} · 보류 {held} · 복구 필요 {stats['damaged']} · 대조 필요 {stats['review']} · 외부 대체본만 미확보 {stats['alternative']} · 검사 전 {stats['unchecked']}"
        if not quiet:
            print(reason, "|", summary, "| 미처리", size - n, flush=True)
        obj = dict(
            person=self.person,
            updated=now(),
            state=reason,
            processed=n,
            planned=size,
            held=held,
            seconds=round(total),
            urgent_seconds=round(urgent),
            cooldown=round(wait),
            warnings=self.warnings,
            **counts,
        )
        view(self.folder / "status.json", json.dumps(obj, ensure_ascii=False, indent=2).encode())
        color = (
            "#be5513"
            if self.warnings or "중단" in reason or held or stats["damaged"]
            else "#096d60"
        )
        page = f'''<!doctype html><html lang="ko"><meta charset="utf-8"><meta http-equiv="refresh" content="15">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>벤핏 {self.person} · 수집 현황</title>
<style>body{{margin:6vh auto;padding:0 18px;max-width:740px;background:#f0f5f6;font:16px/1.65 system-ui,sans-serif;color:#173648}}
main{{background:white;border-radius:20px;padding:28px}}h1{{font-size:26px}}progress{{width:100%;height:22px;accent-color:#00785f}}
strong{{font-size:1.4rem}}p{{overflow-wrap:anywhere}}small{{color:#48616e}}</style><main>
<small>VENFIT 3.8 추가 수집 &nbsp; · &nbsp; {self.person} 담당 &nbsp; · &nbsp; {time.strftime("%m/%d %H:%M:%S")}</small>
<h1>원문 자동 통과 {passed:,} / {size:,}건</h1><progress value="{passed}" max="{max(size, 1)}"></progress>
<p style="color:{color}"><b>{escape(reason)}</b></p>
<p>본배정 {n - extra:,} / {self.primary:,}건 처리 · 예비 {extra:,} / {len(self.reserve_keys):,}건 처리</p>
<small>본배정 뒤에 예비 수집이 자동으로 이어집니다. 각 구간을 대조하고 ZIP을 확인한 후 다음 구간으로 넘어갑니다.</small>
<p>{escape(summary)}</p><p>분류된 항목 {n:,}건 · 미처리 {size - n:,}건</p>
<p>{escape(" · ".join(self.warnings))}</p><strong>남은 수집 약 {duration(total)}</strong><p>그중 긴급분 약 {duration(urgent)} · 추가 요청 보류 {held:,}건</p>
<small>15초마다 이 화면을 갱신합니다. 장애 대기, 검사와 압축은 추정 시간에서 제외합니다.
자동 통과 건수는 구간 검사 후 갱신합니다. 수동 검수와 규격 추출은 별도입니다. 진행표는 최대 5건마다 갱신하며 상품별 대조 판정은 progress.csv에서 확인합니다.</small></main></html>'''
        view(self.screen, page.encode("utf8"))
