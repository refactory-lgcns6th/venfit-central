"""Venfit team runner. All paths are relative to the unzipped distribution."""

import argparse
import base64
import csv
import io
import json
import re
import sys
import zipfile
from collections import Counter, defaultdict
from email.parser import BytesParser
from email.policy import default as mime_policy
from html import escape
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from engine import (
    MAX,
    digest,
    get,
    identity,
    load,
    save,
    store,
    write,
)
from engine import Collector as Collector
from engine import Network as Network
from engine import now as now
from engine import task as task
from sites import SITES as SITES
from sites import safe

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


def verify_zip(path, expected=None):
    """Reconcile every file, including unattempted rows and the report graph."""
    from seal41 import inspect_archive

    with ZipFile(path) as z:
        inspect_archive(z, expected)


def export(folder, dest, keys, output_dir, *, batch, number, state):
    from seal41 import supplement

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
            "integrity.json",
            json.dumps(
                {"version": "3.3", "files": files, "supplement": supplement(batch, number, state)},
                ensure_ascii=False,
            ),
        )
    verify_zip(tmp, {f.parent.name + ":" + f.stem for f in report_files(folder, keys)})
    if dest.is_file():
        # Do not silently replace a valid prior hand-off with a different set
        # of reports, even if the current export is internally consistent.
        try:
            with ZipFile(dest) as prior:
                seal = json.loads(prior.read("integrity.json"))
                old = {k: v for k, v in seal["files"].items() if k.startswith("reports/")}
        except (KeyError, TypeError, ValueError, zipfile.BadZipFile):
            old = {}
        if any(files.get(k) != h for k, h in old.items()):
            import shutil

            from repair33 import successful
            from resources32 import filehash

            verify_zip(dest)
            with ZipFile(dest) as prior, ZipFile(tmp) as updated:
                for name, h in old.items():
                    if files.get(name) == h:
                        continue
                    if name not in files:
                        raise ValueError("기존 ZIP의 원문 대장 누락")
                    before = json.loads(prior.read(name))
                    after = json.loads(updated.read(name))
                    history = (
                        folder
                        / "history"
                        / Path(name).parent.name
                        / Path(name).stem
                        / (h + ".json")
                    )
                    if (
                        not history.is_file()
                        or history.read_bytes() != prior.read(name)
                        or before["root"] != after["root"]
                        or not successful(before) <= successful(after)
                    ):
                        raise ValueError("기존 ZIP의 원문 변경 또는 누락 · 이전 ZIP 보존")
            backup = dest.parent.parent / "archive_history" / filehash(dest) / dest.name
            backup.parent.mkdir(parents=True, exist_ok=True)
            if not backup.exists():
                shutil.copy2(dest, backup)
            if filehash(backup) != backup.parent.name:
                raise ValueError("이전 ZIP 백업 불일치")
    tmp.replace(dest)
    print("내보내기", dest)


def merge(archives, dest, base=None):
    from combine32 import merge as combine

    return combine(archives, dest, base)


def execute(args):
    if args.merge:
        if args.mode or args.owner or args.first10:
            raise ValueError("병합과 실행은 분리하세요.")
        return merge([Path(x) for x in args.merge], Path(args.dest))
    from campaign import launch

    if not args.mode:
        raise ValueError("추가 수집 ZIP의 최상위 Start를 사용하세요.")
    return launch(HERE, args.owner, args.mode == "preflight", 10 if args.first10 else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", choices=["A"])
    parser.add_argument("--mode", choices=["campaign", "preflight"])
    parser.add_argument("--first10", action="store_true")
    parser.add_argument("--merge", nargs="+")
    parser.add_argument("--dest", default="merged")
    try:
        execute(parser.parse_args())
    except KeyboardInterrupt:
        sys.exit("중단했습니다. 최상위 Start로 이어받으세요.")
    except Exception as e:
        sys.exit(f"중지 · {type(e).__name__} {e}")
