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
    def __init__(self, folder, person, rows, state):
        self.folder = folder
        self.person = person
        self.rows = {r["item_key"]: r for r in rows if int(r.get("seconds", 0)) > 0}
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
        self.show("수집 중 · " + self.active)

    def tick(self):
        if self.active and time.monotonic() - self.last >= 15:
            self.show("수집 중 · " + self.active)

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
            elif raw == "미확보":
                label = "missing"
            elif verdict == "자동 검사 이상 없음":
                label = "passed"
            elif verdict == "대조 대기":
                label = "unchecked"
            elif verdict == "부분 확보":
                label = "partial"
            else:
                label = "review"
            stats[label] += 1
        passed = stats["passed"]
        counts = {
            k: stats[k] for k in ("passed", "partial", "missing", "damaged", "review", "unchecked")
        }
        counts.update(pending=size - n, attempted=n - held)
        summary = f"자동 통과 {passed:,}/{size:,} · 부분 {stats['partial']} · 미확보 {stats['missing']} · 보류 {held} · 복구 필요 {stats['damaged']} · 검토 {stats['review']} · 검사 전 {stats['unchecked']}"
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
        cdn = getattr(self, "cdn", {})
        count = cdn.get("photo_requests37", 0)
        saved = cdn.get("photos_saved37", 0)
        files = cdn.get("file_requests39", 0)
        docs = cdn.get("files_saved39", 0)
        stop = cdn.get("stop") or ""
        reasons = cdn.get("type_stops", {})
        parts = []
        if stop:
            parts.append("자료 서버 전체 중단 · " + stop)
        for k, label in [("file", "첨부"), ("image", "사진")]:
            if reasons.get(k):
                parts.append(label + "만 중단 · " + reasons[k])
        denied = sum(v == 403 for v in cdn.get("skip", {}).values())
        notice = " / ".join(parts)
        photo = (
            f"기존 사진 9장 · 별도 실측 4장 · 사진 요청 {count:,}회 / 신규 저장 {saved:,}장"
            f" · 첨부 요청 {files:,}회 / 신규 저장 {docs:,}개 · 재요청 제외 403 주소 {denied:,}개"
        )
        obj.update(
            photo_requests=count,
            photos_saved=saved,
            photo_stop=stop or reasons.get("image", ""),
            file_requests=files,
            files_saved=docs,
            file_stop=stop or reasons.get("file", ""),
            cdn_stop=stop,
            skipped_403=denied,
            version="3.9.2",
            last_file_http=cdn.get("last_file_http39"),
            last_file_product=cdn.get("last_file_product39"),
            last_photo_http=cdn.get("last_http37"),
            last_photo_product=cdn.get("last_product37"),
        )
        view(self.folder / "status.json", json.dumps(obj, ensure_ascii=False, indent=2).encode())
        color = (
            "#be5513"
            if notice or self.warnings or "중단" in reason or held or stats["damaged"]
            else "#096d60"
        )
        page = f'''<!doctype html><html lang="ko"><meta charset="utf-8"><meta http-equiv="refresh" content="15">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>벤핏 {self.person} · 수집 현황</title>
<style>body{{margin:6vh auto;padding:0 18px;max-width:740px;background:#f0f5f6;font:16px/1.65 system-ui,sans-serif;color:#173648}}
main{{background:white;border-radius:20px;padding:28px}}h1{{font-size:26px}}progress{{width:100%;height:22px;accent-color:#00785f}}
strong{{font-size:1.4rem}}p{{overflow-wrap:anywhere}}small{{color:#48616e}}</style><main>
<small>VENFIT B 3.9.2 · 상품 상세·사진·첨부 &nbsp; · &nbsp; {self.person} 담당 &nbsp; · &nbsp; {time.strftime("%m/%d %H:%M:%S")}</small>
<h1>원문 자동 통과 {passed:,} / {size:,}건</h1><progress value="{passed}" max="{max(size, 1)}"></progress>
<p style="color:{color}"><b>{escape(reason)}</b></p>
<p>{escape(photo)}</p><p style="color:#a23d19">{escape(notice)}</p><p>{escape(summary)}</p><p>분류된 항목 {n:,}건 · 미처리 {size - n:,}건</p>
<p>{escape(" · ".join(self.warnings))}</p><strong>남은 상세 페이지 약 {duration(total)}</strong><p>그중 긴급분 약 {duration(urgent)} · 추가 요청 보류 {held:,}건</p>
<small>15초마다 이 화면을 갱신합니다. 사진·첨부 수집, 장애 대기, 검사와 압축은 추정 시간에서 제외합니다.
사진과 첨부는 따로 집계하며 유형별 최근 10개 상품 중 2개에서 파일 403이 발생하면 해당 유형을 중단합니다. 자동 통과 건수는 구간 검사 후 갱신합니다. 수동 검수와 규격 추출은 별도입니다. 상품별 대조 판정은 progress.csv를 확인하세요.</small></main></html>'''
        view(self.screen, page.encode("utf8"))
