"""Run one preassigned list, without requesting any URL at startup or on a dry run."""

import csv
import io
import json
import shutil
import signal
import sys
import zipfile
from collections import Counter
from itertools import groupby, islice
from pathlib import Path
from urllib.parse import urlsplit

import repair33
from check_scope import write_check
from deployment import BUY, BUY_303, CDN, CDN_504, LABELS, PILOT, remaining_stops, validate
from engine import Collector, LocalInterrupt, OriginHold, digest, load, now, save, write
from recovery import CampaignNetwork, Paused, reserve_existing_504, used_504
from resources32 import check_report, filehash, io_path, local_lock, view
from timeview import Tracker, duration

from collector import export


def stages(rows):
    if rows and "stage" in rows[0]:
        for n, group in groupby(rows, lambda row: int(row["stage"])):
            yield n, list(group)
        return
    first = sum(r["wave"] == "1" for r in rows)
    start = 0
    for idx, end in enumerate((first // 5, first // 2, first, len(rows)), 1):
        if start < end:
            yield idx, rows[start:end]
        start = end


def report_path(folder, key):
    site, pid = key.split(":")
    return folder / "reports" / site / (pid + ".json")


def locked(net, url):
    st = net.hosts.get(urlsplit(url).hostname, {})
    return st.get("stop") or ("이전 요청 중단 확인 필요" if st.get("inflight") else "")


def line(values):
    return [
        "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
        for v in values
    ]


def progress(path, entries, state, required=False):
    result = io.StringIO()
    tab = csv.writer(result)
    tab.writerow(
        [
            "담당",
            "순번",
            "차수",
            "상품",
            "품목군",
            "원문 수집",
            "원문 대조",
            "규격 추출",
            "사유",
            "검수 후보",
            "상품 URL",
        ]
    )
    for r in entries:
        status, verdict, reason = state.get(r["item_key"], ("대기", "대기", ""))
        tab.writerow(
            line(
                [
                    r["assignee"],
                    r["position"],
                    "긴급" if r["wave"] == "1" else "후속",
                    r["item_key"],
                    r["group"],
                    status,
                    verdict,
                    "미실시",
                    reason,
                    r["sample"],
                    r["source_url"],
                ]
            )
        )
    return (write if required else view)(path, result.getvalue().encode("utf-8-sig"))


def snapshot(folder, person, number, batch, state):
    keys = {r["item_key"] for r in batch}
    name = (
        f"A41_{person}_{number:02}_{int(batch[0]['position']):04}-{int(batch[-1]['position']):04}"
    )
    base = folder.parent.parent
    dest = base / "results_a41" / ("Venfit_" + name + ".zip")
    stats = folder / "stages_a41" / name
    done = stats / "done.json"
    previous = load(done, {})
    archives = [dest] + sorted((base / "results_a41").glob("Venfit_A41_" + person + "_*.zip"))
    archives = [p for p in archives if p.is_file()]
    checked = set()
    fingerprints = []
    damaged = set()
    for r in batch:
        key = r["item_key"]
        path = report_path(folder, key)
        if not path.exists():
            fingerprints.append((key, state[key]))
            continue
        content = path.read_bytes()
        fingerprints.append((key, digest(content)))
        try:
            report = json.loads(content)
            check_report(report, folder, checked, archives)
            repair33.validate(report, folder)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            state[key] = ["원문 검증 실패", "복구 필요", str(exc)]
            damaged.add(key)
    receipts = repair33.audit_bytes(folder, keys)
    fingerprints.append(("repairs.csv", digest(receipts)))
    fingerprint = digest(json.dumps(fingerprints, ensure_ascii=False).encode())
    if (
        not damaged
        and previous.get("source") == fingerprint
        and not previous.get("damaged")
        and set(previous.get("state", {})) == keys
        and dest.is_file()
        and previous.get("zip_hash") == filehash(dest)
    ):
        state.update(previous["state"])
        print("기존 구간 ZIP 검증 완료", dest.name)
        return
    print(f"{number}구간 원문 대조 중 · {len(keys)}건 배정")
    checks = write_check(folder, keys - damaged, stats)
    if {x["key"] for x in checks} != {k for k in keys - damaged if state[k][0] != "요청 보류"}:
        raise ValueError("대조 대상과 수집 대장이 다릅니다.")
    for item in checks:
        reasons = item["issues"] + item["errors"] + [str(v[5]) for v in item["evidence"]]
        state[item["key"]] = [
            item["status"],
            item["verdict"],
            " | ".join(dict.fromkeys(reasons))[:1400],
        ]
    progress(stats / "progress.csv", batch, state, required=True)
    write(stats / "repairs.csv", receipts)
    export(folder, dest, keys - damaged, stats, batch=batch, number=number, state=state)
    save(
        done,
        dict(
            source=fingerprint,
            zip_hash=filehash(dest),
            damaged=sorted(damaged),
            state={k: state[k] for k in sorted(keys)},
            written=now(),
        ),
    )
    print(
        "원문 자동 검사 이상 없음",
        sum(state[k][1] == "자동 검사 이상 없음" for k in keys),
        "/",
        len(keys),
    )
    if damaged:
        print("복구 필요 · 해당 상품의 자료는 ZIP에서 제외", sorted(damaged))


def recover_reports(folder, entries):
    # Prefer the newest receipt. Older releases only stored a digest of the
    # ordered report hashes and unattempted rows, not a digest of the ZIP.
    for stage, locations in (("stages_a41", ["results_a41"]),):
        for done in (folder / stage).glob("*/done.json"):
            mark = load(done)
            missing = [
                k
                for k, v in mark["state"].items()
                if k in entries
                and not v[0].startswith(("실측 보관", "요청 보류", "원문 검증 실패"))
                and not report_path(folder, k).exists()
            ]
            if not missing:
                continue
            for location in locations:
                archive = folder.parent.parent / location / ("Venfit_" + done.parent.name + ".zip")
                if not archive.is_file():
                    continue
                if stage != "stages" and filehash(archive) != mark.get("zip_hash"):
                    continue
                try:
                    with zipfile.ZipFile(archive) as z:
                        if len(z.NameToInfo) != len(z.namelist()):
                            continue
                        if stage == "stages":
                            product_order = [
                                r["상품"]
                                for r in csv.DictReader(
                                    io.StringIO(z.read("progress.csv").decode("utf-8-sig"))
                                )
                            ]
                            if len(product_order) != len(mark["state"]) or set(
                                product_order
                            ) != set(mark["state"]):
                                continue
                            proof = []
                            for k in product_order:
                                n = "reports/" + k.replace(":", "/") + ".json"
                                proof.append(
                                    (
                                        k,
                                        digest(z.read(n))
                                        if n in z.NameToInfo
                                        else mark["state"][k],
                                    )
                                )
                            if digest(json.dumps(proof, ensure_ascii=False).encode()) != mark.get(
                                "source"
                            ):
                                continue
                        records = {
                            k: z.read("reports/" + k.replace(":", "/") + ".json") for k in missing
                        }
                    if any(
                        json.loads(data).get("product") != k
                        or json.loads(data).get("owner") != folder.name
                        for k, data in records.items()
                    ):
                        continue
                except (KeyError, ValueError, zipfile.BadZipFile):
                    continue
                for k, data in records.items():
                    write(report_path(folder, k), data)
                break
            else:
                raise ValueError("기존 대장과 결과 ZIP 확인 필요 · " + missing[0])


def pilot_index(base, campaigns, policy):
    """The lead keeps the raw pilot archives. Never count unattempted items as collected."""
    folder = base / "input"
    expected = load(folder / "manifest.json").get("pilot_sha256")
    if expected != PILOT:
        raise ValueError("실측 대장 판본 오류")
    path = folder / "pilot.json"
    if not path.is_file() or digest(path.read_bytes()) != expected:
        raise ValueError("실측 대장 누락·변경 · 배포 ZIP 원본을 다시 확인하세요.")
    pilot = load(path)
    known = {r["item_key"] for rows in campaigns.values() for r in rows}
    if known.intersection(pilot["reports"]):
        raise ValueError("기존 실측 상품이 추가 배정에 포함됨")
    if any(host not in policy or not reason for host, reason in pilot["stops"].items()):
        raise ValueError("중단 출처 대조 필요")
    return {}, pilot["stops"]


def apply_pilot(base, net, stops):
    """Apply the same pilot holds to campaign and manual online operations."""
    if load(base / "input" / "manifest.json", {}).get("pilot_sha256"):
        net.prior_files = load(base / "input" / "pilot.json").get("unavailable_files", {})
        for host, entry in (
            load(base / "input" / "manifest.json").get("used_recoveries", {}).items()
        ):
            if net.policy[host]["owner"] == net.person:
                net.hosts.setdefault(host, {}).setdefault("recovery", entry)
    for host, reason in stops.items():
        if net.policy[host]["owner"] == net.person:
            st = net.hosts.setdefault(host, {})
            if not st.get("stop"):
                st["stop"] = "실측 중단 유지 · " + reason

    if net.person == "A" and digest((base / "input/pilot.json").read_bytes()) == PILOT:
        for host, reason in ((BUY, BUY_303), (CDN, CDN_504)):
            if stops.get(host) == reason:
                review_hold(host, net.hosts[host])
    save(net.state, net.hosts)


BUY_HASH = "90daa7df9513b5f045fd95a16691044d1b0aa501fd3c7b4c4cbfdcbf9ce9dab4"
BUY_SECOND = "9cb5a1fa755853bcbd6374cd61496ae515ec4e0f7fbe8b4fd1440af227350f52"
CDN_HASH = "8aea5b5ea323732f9b0ed603464bf024f2f8bf929d832365d619344de9f4365c"


def review_hold(host, st):
    """Only the two dated pilot events have an approved narrower scope."""
    if any(
        st.get(k) for k in ("inflight", "blocked", "denied", "type_stops", "observed_robots_sha256")
    ):
        return
    previous = st.get("recovery", {})
    if host == BUY:
        if (
            previous.get("stop") != "HTTP 303 2026-12-19T20:42:16.993417+00:00"
            or previous.get("url_hash") != BUY_HASH
            or st.get("stop") not in (BUY_303, "실측 중단 유지 · " + BUY_303)
        ):
            return
        st.setdefault(
            "file_hold41",
            dict(
                stop=BUY_303,
                path="/ec/prd/goodsFileDownload.do",
                hashes=[BUY_HASH, BUY_SECOND],
                at=now(),
            ),
        )
        for key in (BUY_HASH, BUY_SECOND):
            st.setdefault("skip", {}).setdefault(key, 303)
        del st["stop"]
    elif host == CDN:
        if "retry504_exhausted42" in st or used_504(st) is None:
            return
        if (
            previous.get("stop") != "HTTP 504 2026-12-19T20:28:43.878235+00:00"
            or previous.get("url_hash") != CDN_HASH
            or st.get("stop") not in (CDN_504, "실측 중단 유지 · " + CDN_504)
        ):
            return
        history = st.get("retry504", [])
        if history:
            if (
                history[0].get("stop") == CDN_504
                and history[0].get("attempt") == 2
                and history[0].get("url_hash") == CDN_HASH
            ):
                del st["stop"]
            return
        candidate = dict(st, stop=CDN_504)
        if reserve_existing_504(candidate, url_hash=CDN_HASH):
            st.update(candidate)
            del st["stop"]


def run_batches(
    folder, person, entries, worker, net, stopping, prior=None, *, schedule=None, limit=None
):
    state = {}
    first = sum(r["wave"] == "1" for r in entries)
    primary = schedule["members"][person]["primary"] if schedule else len(entries)
    total_stages = int(entries[-1].get("stage", 4)) if entries else 0
    manifest = folder / "progress.csv"
    holds = load(folder / "held.json", {})
    failures = []
    revisit = set()
    all_keys = {r["item_key"] for r in entries}
    recover_reports(folder, all_keys)
    if isinstance(net, CampaignNetwork):
        from migrate42 import migrate

        migrate(folder, net, entries)
    for r in entries:
        key = r["item_key"]
        f = report_path(folder, key)
        if f.exists():
            raw = f.read_bytes()
            old = json.loads(raw)
            if old["root"] != r["source_url"] or old["product"] != key or old["owner"] != person:
                raise ValueError(key + " 기존 대장과 배정 불일치")
            state[key] = [old["status"], "대조 대기", " | ".join(old["issues"])[:500]]
            if (
                isinstance(worker, Collector)
                and key not in (prior or {})
                and repair33.pending(folder, old, raw)
            ):
                revisit.add(key)
        elif prior and key in prior:
            item = prior[key]
            state[key] = [
                "실측 보관 · " + item["status"],
                item["verdict"],
                item["archive"] + "  " + item["reason"],
            ]
        elif key in holds:
            # A previously unattempted row can be queued only after an explicit host review.
            if locked(net, r["source_url"]):
                state[key] = ["요청 보류", "보류", holds[key]]
            elif (folder / "hosts.json").is_file():
                holds.pop(key)
            else:
                state[key] = ["요청 보류", "보류", holds[key]]

    def paused():
        return stopping() or (folder / "pause.txt").exists()

    tracker = None
    session_count = 0
    if schedule:
        tracker = Tracker(folder, person, entries, state, primary)
        net.stopping = paused
        net.notice = tracker.show
        net.tick = tracker.tick
        net.exclude = tracker.delay
        tracker.show("시작 준비")
    first_verified = False

    def inspect_first():
        nonlocal first_verified
        partial = folder / "first10"
        if first_verified or not schedule or len(state) < 10:
            return
        keys = list(
            islice(
                (
                    v["item_key"]
                    for v in entries
                    if v["item_key"] in state
                    and v["item_key"] not in (prior or {})
                    and v["item_key"] not in holds
                ),
                10,
            )
        )
        if len(keys) == 10:
            if any(k in revisit for k in keys):
                return
            signature = digest(b"".join(report_path(folder, k).read_bytes() for k in keys))
            if load(partial / "done33.json", {}).get("signature") == signature:
                first_verified = True
                return
            checked = write_check(folder, set(keys), partial)
            if len(checked) != 10:
                raise ValueError("첫 10건 대조 수 확인")
            passed = sum(a["verdict"] == "자동 검사 이상 없음" for a in checked)
            save(partial / "done33.json", dict(keys=keys, passed=passed, signature=signature))
            save(partial / "done.json", dict(keys=keys, passed=passed))
            for x in checked:
                state[x["key"]][1] = x["verdict"]
            first_verified = True
            print(
                f"첫 10건 중 자동 검사 통과 {passed}건 · 확인할 파일",
                partial / "scope.csv",
                flush=True,
            )

    def first_check():
        try:
            inspect_first()
        except Exception as exc:
            if "첫 10건 검사 보류" not in failures:
                failures.append("첫 10건 검사 보류")
            print("첫 10건 검사 보류", type(exc).__name__, exc, flush=True)

    def update_progress():
        if (
            not progress(manifest, entries, state)
            and "진행표 잠금 · 최신 파일 또는 대장 확인" not in failures
        ):
            failures.append("진행표 잠금 · 최신 파일 또는 대장 확인")

    if tracker:
        tracker.warnings = failures
    update_progress()
    first_check()
    try:
        for number, batch in stages(entries):
            title = (
                "긴급"
                if number < 4
                else "예비 자동 수집"
                if int(batch[0]["position"]) > primary
                else "후속 및 예비"
                if int(batch[-1]["position"]) > primary
                else "후속"
            )
            if paused():
                return False
            print(
                f"\n{number}/{total_stages} 구간 · {title} · {len(batch):,}건 · 전체 {len(entries):,}건 중 긴급 {first:,}건"
            )
            notified = set()
            for r in batch:
                if paused() or (limit and session_count >= limit):
                    return False
                key = r["item_key"]
                url = r["source_url"]
                if key in revisit:
                    path = report_path(folder, key)
                    raw = path.read_bytes()
                    old = json.loads(raw)
                    if old["product"] != key or old["owner"] != person or old["root"] != url:
                        raise ValueError("보완 대장 불일치 " + key)
                    if tracker:
                        tracker.show(
                            "기존 자료 누락 점검 · " + key + " · 남은 " + str(len(revisit)) + "건"
                        )
                    report = repair33.repair(folder, path, worker, net, old, raw)
                    revisit.discard(key)
                    state[key] = [report["status"], "대조 대기", " | ".join(report["issues"])[:500]]
                    first_check()
                    if not revisit or len(revisit) % 10 == 0:
                        update_progress()
                    continue
                if (
                    key in state
                    and key.startswith("buyKOREA:")
                    and key not in holds
                    and key not in (prior or {})
                ):
                    from backfill42 import backfill

                    repaired = backfill(folder, r, net, paused, worker)
                    if repaired:
                        state[key] = [
                            repaired["status"],
                            "대조 대기",
                            " | ".join(repaired["issues"])[:500],
                        ]
                if key not in state:
                    problem = locked(net, url)
                    if problem:
                        host = urlsplit(url).hostname
                        if host not in notified:
                            print("출처 잠금 유지 · 요청 생략", host, problem)
                        notified.add(host)
                        state[key] = ["요청 보류", "보류", problem]
                        holds[key] = problem
                    else:
                        if tracker:
                            tracker.start(r)
                        part = (
                            "예비 자동 수집"
                            if int(r["position"]) > primary
                            else "긴급"
                            if number < 4
                            else "후속"
                        )
                        print(
                            f"[{r['position']}/{len(entries)}] {part} · {key} · {r['group']}",
                            flush=True,
                        )
                        try:
                            report = worker.collect(url, stage=2)
                        except OriginHold as exc:
                            # A policy request is not a product attempt. Keep the
                            # entry available for a separately authorised review.
                            problem = locked(net, url) or str(exc)
                            holds[key] = problem
                            state[key] = ["요청 보류", "보류", problem]
                            if tracker:
                                tracker.active = tracker.begin = None
                                tracker.show("출처 검토 필요 · " + problem)
                            update_progress()
                            continue
                        state[key] = [
                            report["status"],
                            "대조 대기",
                            " | ".join(report["issues"])[:500],
                        ]
                        session_count += 1
                        if tracker:
                            tracker.finish()
                        print("  ", report["status"], report["issues"][:1], flush=True)
                        first_check()
                        # Product reports are durable at every item. Limit full-table
                        # rewrites on large lists while keeping status.json current.
                        if len(entries) < 500 or session_count <= 10 or session_count % 5 == 0:
                            update_progress()
            if tracker:
                tracker.show(f"{number}/{total_stages} 구간 원문 대조 및 압축")
            try:
                snapshot(folder, person, number, batch, state)
            except Exception as exc:
                reason = f"{number}구간 검사·압축 실패 · {type(exc).__name__} {exc}"
                failures.append(reason)
                print(reason, flush=True)
                raise LocalInterrupt(reason) from exc
            if any(state[x["item_key"]][1] == "복구 필요" for x in batch):
                reason = f"{number}구간 원문 복구 필요"
                failures.append(reason)
                raise LocalInterrupt(reason)
            if tracker:
                tracker.show(f"{number}/{total_stages} 구간 ZIP 확인 완료")
            update_progress()
        verdicts = Counter(v[1] for v in state.values())
        print("목록 처리 종료", dict(verdicts))
        print("보류와 미확보는 성공 건수에 포함되지 않습니다. 규격 추출은 별도 작업입니다.")
        print("전달할 추가 수집 구간별 ZIP 폴더", folder.parent.parent / "results_a41")
        final = "목록 처리 종료 · 대조 판정과 보류 사유는 progress.csv에서 확인"
        if failures:
            final = "목록 처리 종료 · 결과 점검 필요 · 해결 후 같은 담당으로 재실행"
        if tracker:
            tracker.show(final)
        return True
    except LocalInterrupt as exc:
        if tracker:
            tracker.checkpoint()
            tracker.show("로컬 장애로 일시 정지 · 복구 후 같은 담당으로 재개 · " + str(exc))
        print("로컬 장애로 일시 정지", exc, flush=True)
        return False
    except OSError as exc:
        if tracker:
            try:
                tracker.show("로컬 저장 장애 · 작업 폴더 확인 필요 · " + str(exc))
            except OSError:
                pass
        raise
    except Paused:
        return False
    finally:
        save(folder / "held.json", holds)
        if tracker and (paused() or limit and session_count >= limit):
            tracker.show("일시 정지 · 같은 담당으로 다시 실행")
        update_progress()
        save(folder / "export_issues.json", failures)
        repair33.audit_csv(folder, all_keys)
        print("진행 기록", manifest)


def runtime_check(base):
    """Exercise the actual interpreter, native libraries and local write path before any requests."""
    import platform
    import ssl
    import sys
    import tempfile

    import certifi
    import pypdfium2 as pdf
    from bs4 import BeautifulSoup
    from PIL import Image
    from protego import Protego

    ssl.create_default_context(cafile=certifi.where())
    if not Protego.parse("User-agent: *\nAllow: /\n").can_fetch(
        "https://example.org/sample", "VenfitEducation"
    ):
        raise RuntimeError("robots 검사 오류")
    if BeautifulSoup("<p>규격</p>", "html.parser").p.text != "규격":
        raise RuntimeError("HTML 검사 오류")
    with tempfile.TemporaryDirectory(dir=base, prefix="한글 점검 ") as tmp:
        f = Path(tmp) / "점검.png"
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), "#24a396").save(buf, format="PNG")
        write(f, buf.getvalue())
        with Image.open(f) as img:
            img.load()
        buf = io.BytesIO()
        Image.new("RGB", (32, 32)).save(buf, format="PDF")
        with pdf.PdfDocument(buf.getvalue()) as doc:
            if len(doc) != 1:
                raise RuntimeError("PDF 검사 오류")
    print(
        "실행 환경 확인",
        platform.system(),
        platform.machine(),
        sys.version.split()[0],
        "· 저장·TLS·HTML·이미지·PDF 정상",
    )


def check_local_owner(base, person):
    # An upgraded PC must keep using its original letter and local host ledger.
    previous = {
        p
        for p in "ABCD"
        if any(
            (base / "output" / p / x).exists()
            for x in ("hosts.json", "reports", "status.json", "running.lock", "progress.csv")
        )
    }
    if previous - {person}:
        raise ValueError(
            "이 PC의 작업 폴더 담당은 "
            + ", ".join(sorted(previous))
            + "입니다. 담당별 원래 폴더를 사용하세요."
        )
    if (base / "output" / person / "pause.txt").exists():
        raise ValueError("일시 정지 중 · 재개하려면 output/" + person + "/pause.txt를 치우세요.")


def launch(base, owner=None, dry_run=False, limit=None):
    if not dry_run and getattr(sys, "_a41_outer_locked", None) != str(base.resolve()):
        raise ValueError(
            "기존 작업 잠금 및 기록 확인이 필요합니다. 추가 수집 ZIP의 최상위 Start를 사용하세요."
        )
    base = io_path(base)
    seal = load(base / "release41.json")
    required = {"input/manifest.json", "input/pilot.json", "policy.json", "requirements.txt"}
    required.update(path.name for path in base.glob("*.py"))
    required.update(path.relative_to(base).as_posix() for path in (base / "input").glob("*.csv"))
    if not seal or not required.issubset(seal):
        raise ValueError("추가 배포본의 필수 파일 목록 확인 필요")
    for name, expected in seal.items():
        path = base / name
        if not path.resolve().is_relative_to(base.resolve()) or filehash(path) != expected:
            raise ValueError("추가 배포본의 파일 변경 · " + name)
    runtime_check(base)
    policy = load(base / "policy.json")
    campaigns = validate(base / "input", policy)
    prior, stops = pilot_index(base, campaigns, policy)
    schedule = load(base / "input" / "manifest.json")
    person = next(iter(campaigns))
    if owner and person != owner:
        raise ValueError("담당 문자와 추가 배정이 다릅니다.")
    counts = schedule["members"][person]
    stores = " + ".join(LABELS[s] for s in counts["by_site"])
    print(
        f"벤핏 4.2 추가 수집 · {person} 담당 · {stores} · {counts['total']:,}건 중 긴급 {counts['first']:,}건 · 약 {duration(counts['seconds'])}"
    )
    print(
        f"본배정 {counts['primary']:,}건 처리 후 예비 {counts['total'] - counts['primary']:,}건 자동 수집"
    )
    print(
        "buyKOREA 첨부 303은 해당 주소만 제외 · 이미지 CDN은 정상 이미지 수신 후 연속 504 횟수 초기화"
    )
    for host, reason in remaining_stops(stops).items():
        print("실측 중단 유지", host, reason)
    if dry_run:
        print("추가 배정, 순번, URL과 허용 경로 일치 · 쇼핑몰 요청 0건")
        return
    print("기존 원문은 읽기 전용입니다. Ctrl+C로 현재 상품 저장 후 정지합니다.")
    check_local_owner(base, person)
    folder = base / "output" / person
    if not load(folder / "hosts.json"):
        raise ValueError("기존 출처 이력이 이관되지 않았습니다.")
    with local_lock(folder):
        source = base / "input" / ("review_" + person + ".csv")
        if not (folder / "review.csv").exists():
            shutil.copy2(source, folder / "review.csv")
        return run_owner(base, folder, person, policy, stops, campaigns, prior, schedule, limit)


def run_owner(base, folder, person, policy, stops, campaigns, prior, schedule, limit):
    flag = []

    def pause_after_item(*_):
        flag.append(True)
        print("\n현재 상품이나 ZIP 저장을 마친 뒤 멈춥니다. 창을 닫지 마세요.", flush=True)

    previous = signal.signal(signal.SIGINT, pause_after_item)
    try:
        net = CampaignNetwork(folder, person, policy)
        apply_pilot(base, net, stops)
        worker = Collector(folder, person, net)
        worker.legacy = (
            base.parent / "Venfit_Extra40_A" / "output" / person,
            base.parent / "Venfit_Extra35_A" / "output" / person,
            base.parent / "output" / person,
        )
        if not run_batches(
            folder,
            person,
            campaigns[person],
            worker,
            net,
            lambda: bool(flag),
            prior=prior,
            schedule=schedule,
            limit=limit,
        ):
            if not flag and not limit and not (folder / "pause.txt").exists():
                raise RuntimeError(
                    "일시 정지 · 현황의 장애 원인을 해결한 후 같은 담당으로 다시 실행하세요."
                )
            print("일시 정지 · pause.txt가 있으면 치우고 같은 담당자로 다시 실행하세요.")
    finally:
        signal.signal(signal.SIGINT, previous)
