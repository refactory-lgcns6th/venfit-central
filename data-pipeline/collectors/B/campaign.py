"""Run one preassigned list, without requesting any URL at startup or on a dry run."""

import csv
import io
import json
import shutil
import signal
import sys
import zipfile
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import image37
import photo_pass
import repair33
from check_scope import write_check
from deployment import LABELS as LABELS
from deployment import QUOTAS as QUOTAS
from deployment import campaign_counts as campaign_counts
from deployment import remaining_counts as remaining_counts
from deployment import validate
from engine import Collector, LocalInterrupt, OriginHold, digest, load, now, save, write
from product_cdn import KOM
from product_cdn import reviewed_image as reviewed_image
from recovery import CampaignNetwork, Paused
from resources32 import check_report, filehash, local_lock, view
from timeview import Tracker
from timeview import duration as duration

from collector import export


def stages(rows):
    if rows and "stage" in rows[0]:
        for n in (1, 2, 3, 4):
            batch = [r for r in rows if int(r["stage"]) == n]
            if batch:
                yield n, batch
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
    name = f"{person}_{number:02}_{int(batch[0]['position']):04}-{int(batch[-1]['position']):04}"
    base = folder.parent.parent
    dest = base / "results_v33" / ("Venfit_" + name + ".zip")
    stats = folder / "stages33" / name
    done = stats / "done.json"
    previous = load(done, {})
    archives = (
        [dest]
        + sorted((base / "results_v33").glob("Venfit_" + person + "_*.zip"))
        + sorted((base / "results_v32").glob("Venfit_" + person + "_*.zip"))
        + sorted((base / "results_v31").glob("Venfit_" + person + "_*.zip"))
        + sorted((base / "results").glob("Venfit_" + person + "_*.zip"))
    )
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
            if (folder / repair33.index(key)).is_file():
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
        and dest.is_file()
        and previous.get("zip_hash") == filehash(dest)
    ):
        state.update(previous["state"])
        print("기존 구간 ZIP 검증 완료", dest.name)
        return
    print(f"{number}/4 구간 원문 대조 중 · {len(keys)}건 배정")
    checks = write_check(folder, keys - damaged, stats)
    for item in checks:
        reasons = item["issues"] + item["errors"] + [str(v[5]) for v in item["evidence"]]
        state[item["key"]] = [
            item["status"],
            item["verdict"],
            " | ".join(dict.fromkeys(reasons))[:1400],
        ]
    progress(stats / "progress.csv", batch, state, required=True)
    write(stats / "repairs.csv", receipts)
    export(folder, dest, keys - damaged, stats)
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
    for stage, locations in (
        ("stages33", ["results_v33"]),
        ("stages32", ["results_v32"]),
        ("stages", ["results_v31", "results"]),
    ):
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
    if not expected:
        return {}, {}
    path = folder / "pilot.json"
    if not path.is_file() or digest(path.read_bytes()) != expected:
        raise ValueError("실측 대장 누락·변경 · 배포 ZIP 원본을 다시 확인하세요.")
    pilot = load(path)
    known = {r["item_key"]: r for rows in campaigns.values() for r in rows if r["wave"] == "1"}
    entries = pilot["reports"]
    for key, q in entries.items():
        r = known.get(key)
        if (
            not r
            or q["url"] != r["source_url"]
            or q["owner"] != r["assignee"]
            or not q["verdict"]
            or q["archive"] not in pilot["archives"]
            or len(q["report_sha256"]) != 64
        ):
            raise ValueError("배정과 실측 기록 불일치 " + key)
    if any(host not in policy or not reason for host, reason in pilot["stops"].items()):
        raise ValueError("중단 출처 대조 필요")
    return entries, pilot["stops"]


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


def run_batches(
    folder, person, entries, worker, net, stopping, prior=None, *, schedule=None, limit=None
):
    state = {}
    first = sum(r["wave"] == "1" for r in entries)
    manifest = folder / "progress.csv"
    holds = load(folder / "held.json", {})
    failures = []
    revisit = set()
    all_keys = {r["item_key"] for r in entries}
    recover_reports(folder, all_keys)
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
        tracker = Tracker(
            folder,
            person,
            [dict(r, seconds="22") if int(r["seconds"]) else r for r in entries],
            state,
        )
        tracker.cdn = getattr(net, "hosts", {}).get(KOM, {})
        net.stopping = paused
        net.notice = tracker.show
        net.tick = tracker.tick
        net.exclude = tracker.delay
        tracker.show("시작 준비")

    def inspect_first():
        partial = folder / "first10"
        if not schedule:
            return
        keys = [
            v["item_key"]
            for v in entries
            if int(v["position"]) > 371
            and v["item_key"] in state
            and v["item_key"] not in (prior or {})
            and v["item_key"] not in holds
        ][:10]
        if len(keys) == 10:
            if any(k in revisit for k in keys):
                return
            signature = digest(b"".join(report_path(folder, k).read_bytes() for k in keys))
            if load(partial / "done33.json", {}).get("signature") == signature:
                return
            checked = write_check(folder, set(keys), partial)
            if len(checked) != 10:
                raise ValueError("첫 10건 대조 수 확인")
            passed = sum(a["verdict"] == "자동 검사 이상 없음" for a in checked)
            save(partial / "done33.json", dict(keys=keys, passed=passed, signature=signature))
            save(partial / "done.json", dict(keys=keys, passed=passed))
            for x in checked:
                state[x["key"]][1] = x["verdict"]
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
            title = "긴급" if number < 4 else "후속"
            if paused():
                return False
            print(
                f"\n{number}/4 구간 · {title} · {len(batch):,}건 · 전체 {len(entries):,}건 중 긴급 {first:,}건"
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
                    if tracker and (
                        len(revisit) % 10 == 0 or not tracker.last or len(revisit) == 271
                    ):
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
                        print(
                            f"[{r['position']}/{len(entries)}] {title} · {key} · {r['group']}",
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
                        save(
                            folder / "receipts37" / (key.split(":")[1] + ".json"),
                            dict(item=key, url=url, hash=filehash(report_path(folder, key))),
                        )
                        session_count += 1
                        if tracker:
                            tracker.finish()
                        print("  ", report["status"], report["issues"][:1], flush=True)
                        first_check()
                        update_progress()
            if tracker:
                tracker.show(f"{number}/4 구간 원문 대조 및 압축")
            try:
                snapshot(folder, person, number, batch, state)
            except Exception as exc:
                reason = f"{number}구간 검사·압축 실패 · {type(exc).__name__} {exc}"
                failures.append(reason)
                print(reason, flush=True)
            if any(state[x["item_key"]][1] == "복구 필요" for x in batch):
                failures.append(f"{number}구간 원문 복구 필요")
            update_progress()
            # Always secure the urgent pages before starting the earlier photo backlog.
            if isinstance(net, RecoveryB) and number in (3, 4):
                for j, group in stages(entries):
                    if (number == 3 and j == 4) or (number == 4 and j != 4):
                        continue
                    if paused():
                        return False
                    changed = photo_pass.batch(folder, group, state, net, paused, tracker)
                    if changed:
                        if tracker:
                            tracker.show(f"{j}/4 사진·첨부 반영 및 압축")
                        snapshot(folder, person, j, group, state)
                        update_progress()
                first_check()
        verdicts = Counter(v[1] for v in state.values())
        print("목록 처리 종료", dict(verdicts))
        print("보류와 미확보는 성공 건수에 포함되지 않습니다. 규격 추출은 별도 작업입니다.")
        print("전달할 구간별 ZIP 폴더", folder.parent.parent / "results_v33")
        final = "목록 처리 종료 · 대조 판정과 보류 사유는 progress.csv에서 확인"
        if failures:
            final = "목록 처리 종료 · 결과 점검 필요 · 해결 후 같은 담당으로 재실행"
        if isinstance(net, RecoveryB) and net.hosts[KOM].get("stop"):
            final += " · 자료 서버 전체 중단 유지"
            print(
                "상품 사진 요청",
                net.hosts[KOM].get("photo_requests37", 0),
                "회 · 중단",
                net.hosts[KOM]["stop"],
                flush=True,
            )
        if isinstance(net, RecoveryB):
            for kind, why in net.hosts[KOM].get("type_stops", {}).items():
                final += " · " + ("사진" if kind == "image" else "첨부") + " 유형 중단"
                print(kind, why)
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


class RecoveryB(CampaignNetwork):
    """Only the unattempted pages, bound product photos, files and policy URLs are eligible."""

    def __init__(self, folder, policy, rows):
        import origin39

        super().__init__(folder, "B", policy)
        self.origin = origin39
        self.origin.validate(self.hosts[KOM])
        self.photo_root = None
        self.photo_products = {r["source_url"] for r in rows if int(r["seconds"])}
        self.allowed = {r["source_url"] for r in rows[371:]}
        if len(self.allowed) != 1129:
            raise ValueError("복구 대상 또는 CDN 중단 확인 필요")
        self.allowed.difference_update(
            r["source_url"] for r in rows[371:] if report_path(folder, r["item_key"]).exists()
        )

    def fetch(self, job, delay, review=False):
        if urlsplit(job["url"]).hostname == KOM and job.get("kind") in self.origin.KINDS:
            if (
                review
                or not self.photo_root
                or self.photo_root != job.get("root")
                or self.photo_root not in self.photo_products
            ):
                raise PermissionError("승인된 상품 자료 연결 확인 필요")
            with self.origin.transfer(self.base, self.hosts[KOM], job):
                return super().fetch(job, max(20, delay), review)
        return super().fetch(job, delay, review)

    def send(self, host, job, delay):
        if (
            host == KOM
            and self.photo_root
            and self.photo_root in self.photo_products
            and job["method"] == "GET"
            and not job.get("body")
        ):
            self.origin.validate(self.hosts[KOM])
            if (job["kind"] == "robots" and job["url"] == "https://" + KOM + "/robots.txt") or (
                self.origin.authorized(job)
                and job.get("root") == self.photo_root
                and urlsplit(job["url"]).hostname == KOM
            ):
                return super().send(host, job, max(20, delay))
        valid = (
            host == "www.komachine.com"
            and job["method"] == "GET"
            and not job.get("body")
            and (
                (
                    job["kind"] == "page"
                    and job["url"] == job.get("root")
                    and job["url"] in self.allowed
                )
                or (
                    job["kind"] == "robots" and job["url"] == "https://www.komachine.com/robots.txt"
                )
            )
        )
        if not valid:
            raise OriginHold(host, "검토된 B 배정과 상품 사진·첨부 외 요청 중단")
        reply = super().send(host, job, max(20, delay))
        if job["kind"] == "page":
            self.allowed.remove(job["url"])
        return reply


def confirm_reports(folder, rows):
    # Recover from sealed local ZIPs before inspecting any missing result.
    active = {r["item_key"] for r in rows if int(r["seconds"]) > 0}
    recover_reports(folder, active)
    allocated = {report_path(folder, key) for key in active}
    for path in (folder / "reports").rglob("*.json"):
        if path.is_symlink() or path not in allocated:
            raise ValueError("실측 또는 배정 외 대장 · 자동 병합 제외 " + path.name)
    expected = {r["item_key"]: r["source_url"] for r in rows[371:]}
    for marker in (folder / "receipts37").glob("*.json"):
        row = load(marker)
        key = row["item"]
        if key not in expected or row["url"] != expected[key] or marker.stem != key.split(":")[1]:
            raise ValueError("복구본 처리 이력 불일치")
        file = report_path(folder, key)
        if not file.is_file():
            raise ValueError(key + " · 추가 수집 대장 누락 · 자동 재요청 제외")
        photo_pass.check_saved(folder, file, row["hash"])
    archives = repair33.archives(folder)
    verified = set()
    for r in rows:
        file = report_path(folder, r["item_key"])
        if file.exists():
            report = load(file)
            if (
                report["root"] != r["source_url"]
                or report["product"] != r["item_key"]
                or report["owner"] != "B"
            ):
                raise ValueError("사진 확인 전 배정 대조 실패")
            if int(r["position"]) < 372:
                receipt = photo_pass.first_receipt(folder, file.name)
                if receipt:
                    photo_pass.check_saved(folder, file, load(receipt)["before"])
            elif not (folder / "receipts37" / file.name).exists():
                if photo_pass.first_receipt(folder, file.name):
                    raise ValueError("사진 보완 전 상세 수집 증빙 누락")
                save(
                    folder / "receipts37" / file.name,
                    dict(item=r["item_key"], url=r["source_url"], hash=filehash(file)),
                )
            check_report(report, folder, verified, archives)
            repair33.validate(report, folder)
            image37.seed(folder, report)


def launch(base, owner=None, dry_run=False, limit=None):
    if owner != "B" or getattr(sys, "_b39_outer_locked", None) != str(base.resolve()):
        raise ValueError("B 전용 복구 ZIP 최상위 Start를 사용하세요.")
    runtime_check(base)
    policy = load(base / "policy.json")
    campaigns = validate(base / "input", policy)
    prior, stops = pilot_index(base, campaigns, policy)
    schedule = load(base / "input" / "manifest.json")
    print("벤핏 B 3.9.2 | 기존 실측 100건 별도 · 상세·사진·첨부 이어받기 · 기존 거부 URL 보존")
    if dry_run:
        return
    person = "B"
    check_local_owner(base, person)
    folder = base / "output" / person
    with local_lock(folder):
        print("B 원문 로컬 검사 시작 · 원본과 보완 자료 대조", flush=True)
        confirm_reports(folder, campaigns[person])
        source = base / "input" / "review_B.csv"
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
        net = RecoveryB(folder, policy, campaigns[person])
        apply_pilot(base, net, stops)
        if person == "B":
            net.enable_komachine()
        worker = Collector(folder, person, net)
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
