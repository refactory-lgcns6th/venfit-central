"""Venfit team runner. All paths are relative to the unzipped distribution."""

import argparse
import base64
import csv
import io
import json
import re
import sys
import time
from collections import Counter, defaultdict
from email.parser import BytesParser
from email.policy import default as mime_policy
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from engine import (
    MAX,
    Collector,
    digest,
    get,
    identity,
    load,
    save,
    store,
    task,
    write,
)
from engine import Network as Network
from engine import now as now
from sites import SITES, safe

HERE = Path(__file__).resolve().parent


def rows(path):
    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp949")
    return csv.DictReader(
        io.StringIO(text), delimiter="\t" if path.suffix.lower() == ".tsv" else ","
    )


def prepare(path, person, wave=None):
    todo = {}
    errors = []
    skipped = 0
    table = rows(path)
    for i, row in enumerate(table, 2):
        try:
            row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            if wave and row.get("wave") != wave:
                skipped += 1
                continue
            who = row.get("assignee") or row.get("담당") or row.get("owner")
            if who and who.upper() not in "A B C D".split():
                raise ValueError("담당 A~D 확인")
            if who and who.upper() != person:
                skipped += 1
                continue
            url = next(
                (row[x] for x in ("source_url", "product_url", "url", "상품url") if row.get(x)),
                None,
            )
            if not url:
                raise ValueError("url 또는 source_url 또는 product_url 열 필요")
            if url.startswith("https://buykorea.org/ec/prd/selectSvcDetail.do?"):
                print(f"{i}행 서비스 상세 제외 · 상품 상세 전용")
                skipped += 1
                continue
            site, pid, owner, _ = identity(url)
            if owner and owner != person:
                if who:
                    raise ValueError("몰별 담당 불일치")
                skipped += 1
                continue
            if not owner and not who and person != "A":
                raise ValueError("GobizKOREA는 담당 열 지정 필요 (기본 A)")
            product = site + ":" + pid
            if row.get("item_key") and row["item_key"].lower() != product.lower():
                raise ValueError("상품 키 불일치")
            if row.get("product_id") and row["product_id"] != pid:
                raise ValueError("상품 ID 불일치")
            if product in todo:
                if todo[product] != url:
                    raise ValueError("한 상품에 서로 다른 URL")
                skipped += 1
            todo[product] = url
        except ValueError as e:
            errors.append(f"{i}행 {e}")
    if errors:
        raise ValueError(f"입력 오류 {len(errors)}건\n" + "\n".join(errors[:12]))
    if not todo:
        raise ValueError("담당 상품 없음. 파일 헤더와 담당자를 확인하세요.")
    print(
        "대상",
        len(todo),
        "중복·다른 담당 제외",
        skipped,
        dict(Counter(k.split(":")[0] for k in todo)),
    )
    return todo


def public_index(folder, target, keys):
    found = defaultdict(list)
    if not any(k.startswith("GobizKOREA:") for k in keys):
        return found
    manifest = []
    for name, col in [
        ("15108091", "상품고유번호"),
        ("15132499", "상품번호"),
        ("15132513", "상품번호"),
        ("15132523", "카탈로그아이디"),
        ("gobiz_product_urls", "product_url"),
    ]:
        path = folder / (name + ".csv")
        if not path.exists():
            continue
        data = path.read_bytes()
        h = store(target, data)
        table = rows(path)
        if col not in table.fieldnames:
            raise ValueError(name + " 열 확인")
        i = 0
        for i, row in enumerate(table, 1):
            v = row[col]
            if col == "product_url":
                v = v.rsplit("/GDS_", 1)[-1]
            key = "GobizKOREA:" + v
            if key in keys:
                found[key].append(dict(file=path.name, row=i, sha256=h, values=row))
        manifest.append(dict(file=path.name, sha256=h, rows=i, bytes=len(data), column=col))
    save(target / "public_sources.json", manifest)
    return found


def objects_for(r):
    return r["records"] + r["public"] + r.get("public_sources", [])


def imported(folder, product, url):
    stem = product.replace(":", "_")
    page = folder / (stem + ".html")
    local = {}
    # Optional original files delivered separately by the supplier. Never
    # derive a network address from a relative key, or read outside this folder.
    mapping = folder / (stem + ".files.csv")
    if mapping.exists():
        sub = folder / stem
        if sub.resolve().parent != folder.resolve():
            raise ValueError("제공본 폴더 확인")
        for row in rows(mapping):
            if not row.get("filename"):
                continue
            name = row["filename"]
            if (
                not re.fullmatch(r"[\w .()-]+", name)
                or name.startswith(".")
                or name.endswith((".", " "))
                or (sub / name).resolve().parent != sub.resolve()
            ):
                raise ValueError("제공본은 상품 폴더 안의 단일 파일명만 허용")
            file = sub / name
            if file.stat().st_size > MAX:
                raise ValueError("제공본 24 MiB 초과")
            data = file.read_bytes()
            if digest(data) != row["sha256"].lower():
                raise ValueError(stem + " 제공본 해시 불일치")
            key = ("ASSET", row["reference"], "")
            if key in local and local[key][0] != data:
                raise ValueError("제공본 판본 충돌")
            local[key] = (data, "application/octet-stream")
    archive = folder / (stem + ".mhtml")
    if archive.exists():
        msg = BytesParser(policy=mime_policy).parsebytes(archive.read_bytes())
        if (msg.get("Snapshot-Content-Location") or url).split("#")[0] != url:
            raise ValueError(stem + " 저장 페이지 주소 불일치")
        for part in msg.walk():
            loc = (part.get("Content-Location") or "").split("#")[0]
            if not loc:
                continue
            try:
                safe(loc)
            except ValueError:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            if part.get_content_type() == "text/html" and loc == url:
                payload = payload.decode(part.get_content_charset() or "utf8").encode()
            local["GET", loc, ""] = (payload, part.get_content_type())
        if ("GET", url, "") not in local:
            raise ValueError(stem + " MHTML 상위 문서 없음")
    if archive.exists() and page.exists():
        raise ValueError(stem + " HTML과 MHTML을 판본별로 분리하세요")
    if page.exists():
        local[("GET", url, "")] = (page.read_bytes(), "text/html")
    har = folder / (stem + ".har")
    if not har.exists():
        return local
    entries = load(har)["log"]["entries"]
    roots = set()
    for entry in entries:
        u = entry["request"]["url"]
        try:
            site, pid, *_ = identity(u)
        except ValueError:
            continue
        roots.add(site + ":" + pid)
    if roots != {product}:
        raise ValueError(stem + " HAR에 상품 하나만 포함하세요")
    for entry in entries:
        req, res = entry["request"], entry["response"]
        if res["status"] != 200 or req["method"] not in ("GET", "POST"):
            continue
        u = req["url"]
        try:
            safe(u)
        except ValueError:
            continue
        content = res["content"]
        if not content.get("text"):
            continue
        key = (req["method"], u, req.get("postData", {}).get("text", ""))
        payload = content["text"]
        data = (
            base64.b64decode(payload) if content.get("encoding") == "base64" else payload.encode()
        )
        if key in local and local[key][0] != data:
            if (
                key == ("GET", url, "")
                and product.startswith("GobizKOREA:")
                and product.split(":")[1].encode() not in data
            ):
                continue
            raise ValueError(stem + " 중복 응답 판본을 분리하세요")
        local[key] = (data, content.get("mimeType", ""))
    return local


def report_row(report):
    records = report["records"]
    return [
        report["owner"],
        report["product"],
        report["status"],
        len(records),
        len({x["sha256"] for x in records if x["status"] == "확보"}),
        len(report["issues"]),
        " / ".join(report["issues"][:3]),
        report["finished"],
    ]


def diagram_sheet(folder, reports):
    """A self-contained comparison. The archived HTML and image bytes stay unchanged."""
    groups = {}
    for r in reports:
        by_id = {v["seq"]: v for v in r["records"]}
        for x in r["records"]:
            if not (x.get("primary") and x.get("descriptor")):
                continue
            base = next(
                (
                    v
                    for v in r["records"]
                    if v.get("parent_seq") == x.get("parent_seq")
                    and v["area"] == x["area"][:-3]
                    and v.get("source_path", "").replace("\\", "/") == x["primary"]
                ),
                {},
            )
            d = x.get("display", {})
            row = by_id.get(d.get("seq"), {})
            if (
                not d.get("sha256")
                or row.get("sha256") != d.get("sha256")
                or row.get("status") != "확보"
            ):
                row = {}
            key = (x.get("parent"), x["area"], x["primary"], base.get("sha256"))
            positions = groups.setdefault(key, {})
            choice = (x["descriptor"], x["status"], d.get("role", "미확보"), row.get("sha256"))
            positions.setdefault(choice, (base, row, []))[2].append(r["product"])
    if not groups:
        return None

    def panel(title, source, label):
        fmt = source.get("format", "")
        body = "파일 미확보"
        if fmt in ("PNG", "WEBP", "JPEG") and source.get("sha256"):
            h = source["sha256"]
            data = get(folder, h)
            if len(data) <= 2 * 1024 * 1024:
                body = (
                    f'<img alt="{escape(title)}" src="data:image/{fmt.lower()};base64,'
                    + base64.b64encode(data).decode()
                    + '">'
                    + "<code>"
                    + escape(" × ".join(map(str, source.get("size", ()))))
                    + " · "
                    + fmt
                    + " · "
                    + h[:12]
                    + "</code>"
                )
        return (
            "<figure><b>"
            + escape(title)
            + "</b><span>"
            + escape(label)
            + "</span><div>"
            + body
            + "</div></figure>"
        )

    out = [
        """<!doctype html><html lang="ko"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
    <title>벤핏 · WIKI 도면 대조</title><style>
    body{background:#f1f5f7;color:#122d3c;max-width:1240px;margin:35px auto;padding:0 4%;font:16px/1.65 system-ui,sans-serif;word-break:keep-all}
    h1,h2{letter-spacing:-.04em;margin-bottom:6px}section{padding-top:12px}p{margin:0 0 18px}
    article{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,295px),1fr));gap:12px}
    figure{margin:0;background:white;border:1px solid #cfdae0;padding:16px;border-radius:12px}
    img{width:100%;height:204px;object-fit:contain}span,code{display:block;font-size:13px;color:#476179;overflow-wrap:anywhere}
    b{color:#006a65}figure div{margin-top:12px}code{text-align:center}
    </style><h1>디바이스마트 WIKI 도면 대조</h1>
    <p>왼쪽부터 기본 그림과 배율별로 열 수 있는 파일입니다. 표준 폭은 같은 그림의 다른 크기입니다.
    원래 주소의 확보 여부, 표시용 파일의 크기와 SHA-256 앞 12자리를 함께 표시합니다. 그림의 판본과 여백이 다를 수 있습니다.</p>"""
    ]
    for (_, area, path, _), choices in groups.items():
        ids = sorted(set(v for _, _, items in choices.values() for v in items))
        out.append(
            "<section><h2>"
            + escape(area.split("/srcset")[0] + " · " + path.split("/")[-1])
            + "</h2><p>"
            + escape(" · ".join(ids))
            + "</p><article>"
        )
        base = next(iter(choices.values()))[0]
        out.append(panel("1x · 기본 그림", base, base.get("status", "미확보")))
        for (scale, status, role, _), (_, row, _) in choices.items():
            out.append(panel(scale + " · " + role, row, "원래 주소 " + status))
        out.append("</article></section>")
    return ("".join(out) + "</html>").encode("utf8")


def report_files(folder, keys=None):
    return [
        f
        for f in sorted((folder / "reports").glob("*/*.json"))
        if keys is None or f.parent.name + ":" + f.stem in keys
    ]


def summarize(folder, keys=None, output_dir=None):
    output_dir = output_dir or folder
    data = io.StringIO()
    w = csv.writer(data)
    refs = io.StringIO()
    links = csv.writer(refs)
    links.writerow(
        [
            "상품",
            "순번",
            "분류",
            "상태",
            "사유",
            "상위순번",
            "영역",
            "메서드",
            "URL",
            "HTTP",
            "SHA256",
            "저장경로",
            "robots HTTP",
            "접근 근거",
            "원래 경로",
            "첨부·이미지 ID",
            "표시 언어",
            "제목",
            "실제 형식",
            "바이트",
            "PDF 쪽수",
            "관측 시각",
            "자료 출처",
            "상위 해시",
            "본문 MathML 대체 텍스트",
            "기본 이미지 경로",
            "JSON 위치",
            "같은 URL 별도 실측 HTTP",
            "별도 실측 시각",
            "브라우저 관측 주소",
            "배율",
            "표시 방식",
            "표시 파일 순번",
            "표시 파일 SHA256",
            "표시 파일 경로",
            "표준 폭 근거 주소",
            "대체 텍스트",
            "오류 시 숨김",
        ]
    )
    w.writerow(["담당", "상품", "상태", "참조포함", "고유확보", "문제수", "사유예시", "기록시점"])
    files = report_files(folder, keys)
    counts = Counter()
    diagrams = []
    for f in files:
        r = load(f)
        if any(x.get("descriptor") and x.get("primary") for x in r["records"]):
            diagrams.append(r)
        counts[r["status"]] += 1
        w.writerow(report_row(r))
        for item in r["records"]:
            h = item.get("sha256")
            values = [r["product"]] + [
                item.get(k, "")
                for k in (
                    "seq",
                    "kind",
                    "status",
                    "reason",
                    "parent_seq",
                    "area",
                    "method",
                    "url",
                    "http",
                    "sha256",
                )
            ]
            values.append("objects/" + h[:2] + "/" + h if h else "")
            values.extend(item.get(k, "") for k in ("robots_http", "access_basis", "original_path"))
            values.extend([item.get("ref_id", ""), ",".join(item.get("languages") or [])])
            values.extend(
                item.get(k, "") for k in ("title", "format", "bytes", "pages", "recorded")
            )
            values.extend(
                item.get(k, "") for k in ("origin", "parent", "formula", "primary", "json_path")
            )
            values.extend(item.get("observed_failure", {}).get(k, "") for k in ("http", "recorded"))
            values.append(item.get("browser_url", ""))
            d = item.get("display", {})
            shown = d.get("sha256")
            values.extend(
                [
                    item.get("descriptor", ""),
                    d.get("role", ""),
                    d.get("seq", ""),
                    shown or "",
                    "objects/" + shown[:2] + "/" + shown if shown else "",
                    " | ".join(item.get("standard_for", [])),
                    item.get("alt", ""),
                    item.get("hide_on_error", ""),
                ]
            )
            links.writerow(
                [
                    "'" + v
                    if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                    else v
                    for v in values
                ]
            )
    write(output_dir / "summary.csv", data.getvalue().encode("utf-8-sig"))
    write(output_dir / "references.csv", refs.getvalue().encode("utf-8-sig"))
    preview = diagram_sheet(folder, diagrams)
    if preview:
        write(output_dir / "wiki_images.html", preview)
    print("집계", dict(counts), output_dir / "summary.csv")
    return bool(preview)


def export(folder, dest, keys=None, output_dir=None):
    output_dir = output_dir or folder
    preview = summarize(folder, keys, output_dir)
    files = report_files(folder, keys)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with ZipFile(tmp, "w", compression=ZIP_DEFLATED, allowZip64=True) as z:
        z.write(output_dir / "summary.csv", "summary.csv")
        z.write(output_dir / "references.csv", "references.csv")
        if preview:
            z.write(output_dir / "wiki_images.html", "wiki_images.html")
        newest = max((f.stat().st_mtime_ns for f in files), default=0)
        for n in ("scope.csv", "gaps.csv", "progress.csv", "repairs.csv"):
            f = output_dir / n
            if f.is_file() and (keys is not None or f.stat().st_mtime_ns >= newest):
                z.write(f, n)
        done = set()
        for f in files:
            r = load(f)
            z.write(f, f.relative_to(folder).as_posix())
            for rec in objects_for(r):
                h = rec.get("sha256")
                if h and h not in done:
                    z.writestr("objects/" + h[:2] + "/" + h, get(folder, h))
                    done.add(h)
    with ZipFile(tmp, "a", compression=ZIP_DEFLATED) as z:
        files = {
            name: (name.rsplit("/", 1)[-1] if name.startswith("objects/") else digest(z.read(name)))
            for name in z.namelist()
        }
        z.writestr(
            "integrity.json", json.dumps({"version": "3.3", "files": files}, ensure_ascii=False)
        )
    tmp.replace(dest)
    print("내보내기", dest)


def merge(archives, dest, base=None):
    from combine32 import merge as combine

    return combine(archives, dest, base)


def configure(network):
    """Only operator-reviewed hosts. Never silently clear a stop or approve new paths."""
    available = [h for h, r in network.policy.items() if r["owner"] == network.person]
    for i, h in enumerate(available, 1):
        r = network.policy[h]
        print(i, h, "등록" if r["enabled"] else "보류", r["paths"])
    n = int(input("검토할 출처 번호 (0 취소) > "))
    if n <= 0 or n > len(available):
        return
    host = available[n - 1]
    rule = network.policy[host]
    state = network.hosts.get(host, {})
    if state.get("stop") or state.get("inflight"):
        print("실행 중단 잠금 유지", state.get("stop", "요청 중 비정상 종료"))
        return
    print("운영자 중단 해제 및 출처·경로 사용 근거가 확인된 경우에만 진행하세요.")
    print("디바이스마트는 서면 승낙이 필요합니다. 접근 근거는 로컬에만 남깁니다.")
    review = input("근거와 확인일 (빈칸 취소) > ").strip()
    if not review:
        return
    print("기존 경로 후보", rule["paths"])
    paths = input("검토한 경로만 공백으로 구분 (하위 경로 포함 시 /로 끝냄) > ").split()
    if not paths or any(not p.startswith("/") or p == "/" or ".." in p or "?" in p for p in paths):
        raise ValueError("세부 경로를 입력하세요")
    if input("담당자 단독 사용과 기존 중단 해제 확인 후 robots.txt 조회 (YES) > ") != "YES":
        return
    rule.update(review=review, paths=paths, enabled=True)
    h = network.fetch(
        task("robots", "https://" + host + "/robots.txt", "정책"), rule["delay"], True
    )
    print("파일", network.base / "robots" / (host + ".txt"), "SHA-256", h)
    print("파일의 공통·전용 규칙, 요청 간격과 별도 안내를 검토하세요.")
    if input("검토한 경로 적용 (YES) > ") == "YES":
        rule["sha256"] = h
        save(HERE / "policy.json", network.policy)
        print("등록 완료", host)


def execute(args):
    if (
        args.mode not in ("campaign", "preflight")
        or args.owner != "B"
        or args.merge
        or args.merge_folder
    ):
        raise ValueError("B 전용 복구 ZIP의 최상위 Start를 사용하세요.")
    if getattr(args, "merge_folder", None):
        if args.merge:
            raise ValueError("병합할 폴더와 파일 목록 중 하나를 지정하세요.")
        folder = Path(args.merge_folder)
        archives = sorted(folder.glob("*.zip"))
        if not archives:
            raise ValueError("병합할 ZIP을 찾지 못했습니다.")
        merge(archives, Path(args.dest), HERE)
        return
    if args.merge:
        merge([Path(x) for x in args.merge], Path(args.dest))
        return
    if args.mode in ("campaign", "preflight"):
        from campaign import launch

        if args.csv or args.wave or args.stage != 2 or args.host:
            raise ValueError("배포 실행은 고정 목록과 모든 원문·파일을 사용합니다.")
        return launch(
            HERE,
            args.owner,
            args.mode == "preflight",
            10 if getattr(args, "first10", False) else None,
        )
    person = (args.owner or input("담당자 A / B / C / D > ")).strip().upper()
    if person not in list("ABCD"):
        raise ValueError("담당자 확인")
    out = HERE / "output" / person
    out.mkdir(parents=True, exist_ok=True)
    lock = out / "running.lock"
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise ValueError("이미 실행 중입니다. 비정상 종료 시 사용법을 확인하세요.") from None
    try:
        mode = args.mode or {
            "1": "offline",
            "2": "online",
            "3": "export",
            "4": "review",
            "5": "check",
            "6": "setup",
            "7": "audit",
        }.get(
            input(
                "1 저장본 분석  2 온라인 수집  3 결과 ZIP  4 robots 갱신  5 목록 점검  6 출처 검토  7 명세 대조 > "
            ).strip()
        )
        if mode == "audit":
            from check_scope import write_check

            print("검사 상품", len(write_check(out)), out / "scope.csv", out / "gaps.csv")
            return
        if mode == "export":
            export(out, HERE / f"Venfit_{person}_{time.time_ns()}.zip")
            return
        policy = load(HERE / "policy.json", {})
        from recovery import CampaignNetwork

        network = CampaignNetwork(out, person, policy)
        prior = {}
        if mode in ("online", "setup", "review") and load(HERE / "input" / "manifest.json", {}).get(
            "pilot_sha256"
        ):
            from campaign import apply_pilot, pilot_index
            from deployment import validate

            prior, stops = pilot_index(HERE, validate(HERE / "input", policy), policy)
            apply_pilot(HERE, network, stops)
        if mode == "setup":
            configure(network)
            return
        if mode == "review":
            from deployment import KOM_HOSTS

            checked = 0
            for host, rule in policy.items():
                if rule.get("enabled") and rule.get("owner") == person:
                    if args.host and host != args.host:
                        continue
                    if host in KOM_HOSTS:
                        print(host, "코머신은 B의 Start 실행 중에만 갱신 가능")
                        continue
                    if network.hosts.get(host, {}).get("stop"):
                        print(host, "출처 잠금 유지 · robots 갱신 생략")
                        continue
                    h = network.fetch(
                        task("robots", "https://" + host + "/robots.txt", "정책"),
                        SITES.get(host, (None, None, 20))[2],
                        True,
                    )
                    checked += 1
                    print(
                        host,
                        h,
                        "변경 · 재검토 필요" if h != rule.get("sha256") else "동일",
                        out / "robots" / (host + ".txt"),
                    )
            if not checked:
                print("등록한 출처가 없습니다. 6번에서 먼저 검토하세요.")
            return
        if mode not in ("offline", "online", "check"):
            raise ValueError("메뉴 선택 확인")
        path = Path(args.csv) if args.csv else HERE / "input" / (person + ".csv")
        todo = prepare(path, person, args.wave)
        if mode == "check":
            return
        if mode == "online":
            if any(key.startswith("komachine:") for key in todo):
                raise ValueError("코머신은 B 전담입니다. B의 Start로 실행하세요.")
            active = {h for h, r in policy.items() if r["owner"] == person and r.get("enabled")}
            if not active:
                print(
                    "등록된 출처 없음 · 신규 요청 0건. 6번에서 접근 근거를 검토하세요. 저장본은 1번입니다."
                )
                return
            print("등록된 출처", sorted(active))
        runner = Collector(out, person, network if mode == "online" else None)
        idx = public_index(HERE / "public", out, todo)
        try:
            for i, (key, url) in enumerate(todo.items(), 1):
                if (out / "pause.txt").exists():
                    print("pause.txt 감지")
                    break
                if mode == "online" and key in prior:
                    print(key, "실측 보관 · 추가 요청 생략")
                    continue
                if mode == "online" and network.hosts.get(urlsplit(url).hostname, {}).get("stop"):
                    print(key, "상품 호스트 잠금 · 기존 자료 유지, 추가 요청 생략")
                    continue
                report_path = out / "reports" / key.split(":")[0] / (key.split(":")[1] + ".json")
                previous = load(report_path)
                if previous and previous["root"] != url:
                    raise ValueError(key + " 기존 URL 충돌")
                local = imported(HERE / "saved", key, url)
                if not local and previous and previous["status"] == "발견 자료 확보·대조 전":
                    try:
                        for rec in objects_for(previous):
                            if rec.get("sha256"):
                                get(out, rec["sha256"])
                        print(f"[{i}/{len(todo)}] {key} 기존 판본 유지")
                        continue
                    except (OSError, ValueError):
                        pass
                r = runner.collect(url, local, idx.get(key), args.stage)
                print(f"[{i}/{len(todo)}] {key}", r["status"], r["issues"][:1], flush=True)
        finally:
            summarize(out)
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", choices=list("ABCD"))
    parser.add_argument(
        "--mode",
        choices=[
            "check",
            "offline",
            "online",
            "review",
            "export",
            "setup",
            "audit",
            "campaign",
            "preflight",
        ],
    )
    parser.add_argument("--wave", choices=["1", "2"])
    parser.add_argument("--csv")
    parser.add_argument("--host")
    parser.add_argument("--stage", type=int, choices=[1, 2], default=2)
    parser.add_argument("--first10", action="store_true")
    parser.add_argument("--merge", nargs="+")
    parser.add_argument("--merge-folder")
    parser.add_argument("--dest", default="merged")
    try:
        execute(parser.parse_args())
    except KeyboardInterrupt:
        print("중단했습니다. 같은 목록으로 이어받으세요.")
    except Exception as e:
        sys.exit(f"중지 · {type(e).__name__} {e}")
