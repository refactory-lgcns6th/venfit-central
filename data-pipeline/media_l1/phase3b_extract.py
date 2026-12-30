"""Phase 3-B. Run from project root with python -B -m media_l1.phase3b_extract."""

import base64
import csv
import gzip
import hashlib
import io
import json
import logging
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from importlib.metadata import version

import pdfplumber
import pypdfium2 as pdf
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .import_existing import CLASSIFICATION, L0, PHASE1, PROJECT, SCHEMA, encode, require, store_row

DB = PROJECT / "outputs/phase3b/phase3b_media.sqlite"
RESULT = PROJECT / "validation/phase3b/phase3b_results.json"
REPORT = PROJECT / "docs/phase3b/phase3b_report.md"
# In-memory Gray8 frames over stdin. Windows PowerShell projects WinRT without bindings.
WIN = r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null=[Windows.Globalization.Language,Windows.Foundation,ContentType=WindowsRuntime]
$null=[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Foundation,ContentType=WindowsRuntime]
$null=[Windows.Storage.Streams.DataWriter,Windows.Foundation,ContentType=WindowsRuntime]
$engine=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('ko-KR'))
if (!$engine) {throw 'ko-KR unavailable'}
$task=([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
 $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
 $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
})[0].MakeGenericMethod([Windows.Media.Ocr.OcrResult])
[Console]::WriteLine([Windows.Media.Ocr.OcrEngine]::MaxImageDimension)
while ($s=[Console]::ReadLine()) {
 $w,$h,$b=$s.Split(' ')
 $d=[System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeBufferExtensions]::AsBuffer([Convert]::FromBase64String($b))
 $bmp=[Windows.Graphics.Imaging.SoftwareBitmap]::new([Windows.Graphics.Imaging.BitmapPixelFormat]::Gray8,[int]$w,[int]$h)
 $bmp.CopyFromBuffer($d)
 $result=$task.Invoke($null,@($engine.RecognizeAsync($bmp))).GetAwaiter().GetResult()
 $bmp.Dispose()
 $out=[Text.StringBuilder]::new()
 foreach($line in $result.Lines){
  foreach($word in $line.Words){
   $p=$word.BoundingRect
   $null=$out.AppendLine("$($p.X) $($p.Y) $($p.Width) $($p.Height) $($word.Text)")
  }
  $null=$out.AppendLine('-')
 }
 [Console]::WriteLine($out.ToString())
}
"""


class WindowsOCR:
    def __init__(self):
        cmd = base64.b64encode(WIN.encode("utf-16le")).decode()
        self.proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", cmd],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.limit = int(self.proc.stdout.readline())

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()
        self.proc.stdout.close()

    def read(self, gray):
        w, h = gray.size
        require(max(w, h) <= self.limit and gray.mode == "L", gray.size)
        self.proc.stdin.write(f"{w} {h} ".encode() + base64.b64encode(gray.tobytes()) + b"\n")
        self.proc.stdin.flush()
        lines, words = [], []
        while True:
            data = self.proc.stdout.readline()
            if not data:
                raise RuntimeError("Windows OCR stopped")
            line = data.decode().strip()
            if not line:
                return lines
            if line == "-":
                if words:
                    lines.append(words)
                words = []
            else:
                x, y, dx, dy, text = line.split(" ", 4)
                a, b, c, d = map(float, (x, y, dx, dy))
                words.append([text, [a, b, a + c, b + d]])

    def probe(self):
        sample = Image.new("L", (650, 100), "white")
        font = ImageFont.truetype("C:/Windows/Fonts/malgun.ttf", 48)
        ImageDraw.Draw(sample).text((15, 8), "제품 규격 ABC 12345", font=font, fill=0)
        text = " ".join(w[0] for line in self.read(sample) for w in line)
        require("규격" in text.replace(" ", "") and "12345" in text.replace(" ", ""), text)
        return text


VERSIONS = {p: version(p) for p in ("pdfplumber", "pypdfium2", "Pillow")}
VERSION = "phase3b-v1:" + encode(dict(VERSIONS, windows=sys.getwindowsversion().build, ocr="ko-KR"))
logging.getLogger("pdfminer").setLevel(logging.ERROR)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def inventory():
    units, refs = defaultdict(dict), {}
    with gzip.open(CLASSIFICATION) as stream:
        for r in map(json.loads, stream):
            if r.get("survey") == "미조사":
                h = r["sha256"]
                require(h == r["actual_sha256"] and r["page"] not in units[h], h)
                units[h][r["page"]] = r
            elif r["kind"] == "reference" and not r["ref"] and r["classification"] == "재분석 필요":
                require(r["record"] not in refs, r["record"])
                refs[r["record"]] = r
    require(
        len(units) == 5332
        and len(refs) == 24556
        and {r["sha256"] for r in refs.values()} == units.keys(),
        "분모",
    )
    with (L0 / "objects.csv").open(encoding="utf-8-sig", newline="") as stream:
        paths = {r["SHA256"]: r["경로"] for r in csv.DictReader(stream) if r["SHA256"] in units}
    require(paths.keys() == units.keys(), "매체 경로")
    return units, refs, paths


def raster(ocr, gray, size):
    # Tile long product sheets with overlap. Keep each word by its centre.
    w, h = gray.size
    sx, sy = size[0] / w, size[1] / h
    lines = []
    for y in range(0, h, 2200):
        for x in range(0, w, 2200):
            left, top = max(0, x - 90), max(0, y - 90)
            tile = gray.crop((left, top, min(x + 2290, w), min(y + 2290, h)))
            if min(tile.size) < 40:
                tile = ImageOps.expand(tile, 40, 255)
                left -= 40
                top -= 40
            for line in ocr.read(tile):
                words = []
                for text, (a, b, c, d) in line:
                    if x <= left + (a + c) / 2 < x + 2200 and y <= top + (b + d) / 2 < y + 2200:
                        words.append(
                            [
                                text,
                                [
                                    round((left + a) * sx, 2),
                                    round((top + b) * sy, 2),
                                    round((left + c) * sx, 2),
                                    round((top + d) * sy, 2),
                                ],
                            ]
                        )
                if words:
                    lines.append(words)
    return lines


def native(page):
    x, y, right, bottom = page.cropbox
    if page.cropbox != page.bbox:
        page = page.crop(page.cropbox, strict=False)

    def box(b):
        return [round(t - o, 3) for t, o in zip(b, (x, y, x, y), strict=False)]

    words = [
        [w["text"], box((w["x0"], w["top"], w["x1"], w["bottom"]))] for w in page.extract_words()
    ]
    result = dict(size=[right - x, bottom - y], offset=[x, y], words=words, tables=[])
    try:
        for t in page.find_tables():
            if len(t.rows) < 2 or len(t.columns) < 2:
                continue
            cells = [
                [i, j, text, box(b)]
                for i, (row, values) in enumerate(zip(t.rows, t.extract(), strict=False))
                for j, (b, text) in enumerate(zip(row.cells, values, strict=False))
                if b
            ]
            result["tables"].append(dict(box=box(t.bbox), cells=cells))
    except Exception as e:
        result["table_error"] = str(e)
    return result


def pdf_units(data, expected, ocr, done):
    with pdf.PdfDocument(data) as doc:
        count = len(doc)
        require(
            count > 0 and (set(expected) == {None} or set(expected) == set(range(1, count + 1))),
            "PDF 쪽수",
        )
        try:
            source = pdfplumber.open(io.BytesIO(data))
            pages = source.pages
            failure = "pdfplumber returned no pages"
        except Exception as e:
            pages, failure = [], str(e)
        try:
            for n in range(1, count + 1):
                if n in done:
                    continue
                result = dict(total=count, tables=[], words=[])
                if n <= len(pages):
                    try:
                        result.update(native(pages[n - 1]))
                    except Exception as e:
                        result["native_error"] = str(e)
                    finally:
                        pages[n - 1].close()
                else:
                    result["native_error"] = failure if not pages else "missing page"
                text = "".join(w[0] for w in result["words"])
                bad = "(cid:" in text or "\ufffd" in text or sum(t.isalnum() for t in text) < 36
                if bad:
                    try:
                        with closing(doc[n - 1]) as page:
                            size = page.get_size()
                            result["render_pt"] = size
                            with closing(
                                page.render(scale=min(2.4, 2600 / max(size)), grayscale=True)
                            ) as bitmap:
                                result["ocr"] = raster(ocr, bitmap.to_pil(), size)
                    except (RuntimeError, BrokenPipeError):
                        raise
                    except Exception as e:
                        result["render_error"] = str(e)
                state = "native"
                if bad:
                    state = "pdf_ocr" if result.get("ocr") else "pdf_hold"
                if any(k.endswith("_error") for k in result) or "(cid:" in text or "\ufffd" in text:
                    result["review"] = True
                yield n, state, result
        finally:
            if "source" in locals():
                source.close()


def resume(stream, stamp):
    seen = defaultdict(set)
    stream.seek(0)
    for line in iter(stream.readline, b""):
        if not line.endswith(b"\n"):
            stream.seek(-len(line), 1)
            stream.truncate()
            break
        item = json.loads(line)
        if not seen and "checkpoint" in item:
            require(item["checkpoint"] == stamp, "체크포인트 입력 변경")
        else:
            require("sha" in item, "완료 파일")
            seen[item["sha"]].add(item["page"])
    if not stream.tell():
        stream.write((encode(dict(checkpoint=stamp)) + "\n").encode())
    return seen


def collect(stream, units, paths, ocr, stamp):
    seen = resume(stream, stamp)
    count = 0
    for h, path in paths.items():
        if not path.endswith(".pdf") or set(units[h]) == seen[h]:
            continue
        for page, state, result in pdf_units(original(h, path), units[h], ocr, seen[h]):
            row = dict(sha=h, page=page, state=state, result=result)
            stream.write((encode(row) + "\n").encode())
            stream.flush()
            count += 1
            if count % 50 == 0:
                print("PDF", count, flush=True)


def fingerprint():
    return dict(
        version=VERSION,
        classification=digest(CLASSIFICATION),
        objects=digest(L0 / "objects.csv"),
        snapshot=digest(L0 / "references.csv"),
        phase1=digest(PHASE1),
    )


def stage():
    RESULT.parent.mkdir(parents=True, exist_ok=True)
    stamp = fingerprint()
    units, _, paths = inventory()
    with closing(WindowsOCR()) as ocr, RESULT.open("a+b") as stream:
        print(ocr.probe(), flush=True)
        collect(stream, units, paths, ocr, stamp)


def screen(gray, shared):
    from PIL import ImageChops

    w, h = gray.size
    scale = min(1, 520 / w, 1800 / h)
    small = gray.resize((max(1, round(w * scale)), max(1, round(h * scale))))
    a, b = small.size
    # Character strokes tend to cluster in rows, with space between lines.
    delta = ImageChops.difference(small, ImageChops.offset(small, 2, 0))
    mask = delta.point(lambda p: 255 if p >= 52 else 0)
    density = mask.resize((1, b), Image.Resampling.BOX).tobytes()
    bands = re.findall("1{2,32}", "".join("1" if d >= 22 else "0" for d in density))
    high = sum(d >= 40 for d in density)
    stats = dict(bands=len(bands), peaks=high, shared=shared)
    if min(w, h) < 36 or w * h < 9500 or max(density) < 9:
        return "tiny_or_blank", stats
    if shared and (h < 110 or w / h > 6) and len(bands) < 4:
        return "banner", stats
    if h > 1.4 * w and w >= 270 or len(bands) >= 4 and high >= 4 or high >= 16:
        return "detail", stats
    if len(bands) >= 2 and (max(density) >= 38 or w * h >= 250000):
        return "detail", stats
    return "low_signal", stats


def sparse(frame):
    return frame["filter"] == "low_signal" and (
        frame["stats"]["bands"] or max(frame["size"]) >= 1000
    )


def image_unit(data, grade, ocr, second=False):
    if grade["format"] == "svg":
        return "image_hold", dict(reason="SVG", review=True)
    result = dict(frames=[])
    try:
        with Image.open(io.BytesIO(data)) as im:
            result["frame_count"] = getattr(im, "n_frames", 1)
            for i in range(result["frame_count"]):
                im.seek(i)
                gray = im.convert("L")
                if "A" in im.getbands() or "transparency" in im.info:
                    alpha = im.convert("RGBA").getchannel("A")
                    gray = Image.composite(gray, Image.new("L", im.size, 255), alpha)
                mode, stats = screen(gray, grade["product_count"] > 1)
                f = dict(frame=i + 1, size=im.size, filter=mode, stats=stats)
                result["frames"].append(f)
                if mode == "detail" or second and sparse(f):
                    if second:
                        gray.thumbnail((1400, 1800))
                    elif gray.width < 750 and gray.height < 1600:
                        gray = gray.resize((gray.width * 2, gray.height * 2))
                    f["ocr"] = raster(ocr, gray, im.size)
                    text = "".join(w[0] for line in f["ocr"] for w in line)
                    f["characters"] = sum(t.isalnum() for t in text)
                    f["table_candidate"] = (
                        sum(
                            len(line) >= 3 and any(re.search(r"\d", w[0]) for w in line)
                            for line in f["ocr"]
                        )
                        >= 3
                    )
                    if f["characters"] < 10 or f["table_candidate"]:
                        result["review"] = True
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        if isinstance(e, BrokenPipeError):
            raise
        result.update(review=True, reason=str(e))
        return "image_hold", result
    attempted = [f for f in result["frames"] if "ocr" in f]
    if not attempted:
        return "filtered", result
    return ("image_ocr" if any(f["characters"] >= 10 for f in attempted) else "image_hold"), result


def connect():
    DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA journal_mode=MEMORY")
    db.executescript(SCHEMA)
    return db


def observe(db, h, path, page, grade, state, result):
    frames = "[]" if page else "unknown"
    if result.get("frame_count"):
        frames = encode(list(range(1, result["frame_count"] + 1)))
    analysis = VERSION + ("+sparse" if result.get("second_pass") else "")
    key = dict(
        sha256=h, kind="PDF" if page else "IMG", page=page, frames=frames, analysis_version=analysis
    )
    values = dict(
        uid=f"3B-{h}-{page}",
        path=path,
        state=state,
        coordinate="pt" if page else "px",
        observation=encode(result),
        classification=encode(grade),
    )
    return store_row(db, "media_observations", key, values)


def original(h, path):
    require(re.fullmatch(r"objects/[0-9a-f]{2}/" + h + r"\.[a-z0-9]+", path), path)
    data = (L0 / path).read_bytes()
    require(hashlib.sha256(data).hexdigest() == h, h)
    return data


def images_stage(second=False):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from queue import SimpleQueue
    from threading import local

    units, _, paths = inventory()
    start = time.monotonic()
    with closing(connect()) as db, ExitStack() as stack:
        seen = dict(
            db.execute(
                "SELECT sha256,classification FROM media_observations WHERE kind='IMG' AND analysis_version IN (?,?)",
                (VERSION, VERSION + "+sparse"),
            )
        )
        for h, grade in seen.items():
            require(grade == encode(units[h][None]), h)
        if second:
            todo = [
                h
                for h, raw in db.execute(
                    "SELECT sha256,observation FROM media_observations WHERE state='filtered' AND analysis_version=? ORDER BY id",
                    (VERSION,),
                )
                if any(sparse(f) for f in json.loads(raw)["frames"])
            ]
        else:
            todo = [h for h, path in paths.items() if not path.endswith(".pdf") and h not in seen]
        if not todo:
            return
        engines = SimpleQueue()
        worker = local()
        for _ in range(3):
            ocr = stack.enter_context(closing(WindowsOCR()))
            print(ocr.probe(), flush=True)
            engines.put(ocr)

        def analyze(h):
            if not hasattr(worker, "ocr"):
                worker.ocr = engines.get()
            return image_unit(original(h, paths[h]), units[h][None], worker.ocr, second)

        with ThreadPoolExecutor(max_workers=3) as pool:
            for i, (h, (state, result)) in enumerate(
                zip(todo, pool.map(analyze, todo), strict=False), 1
            ):
                if second:
                    result["second_pass"] = True
                    # Promote only an unlinked filter checkpoint, never overwrite a reading.
                    changed = db.execute(
                        """UPDATE media_observations SET state=?, observation=?,analysis_version=?
                        WHERE sha256=? AND state='filtered' AND analysis_version=?
                        AND NOT EXISTS(SELECT 1 FROM media_reference_units WHERE observation_id=media_observations.id)""",
                        (state, encode(result), VERSION + "+sparse", h, VERSION),
                    ).rowcount
                    require(changed == 1, h)
                else:
                    observe(db, h, paths[h], 0, units[h][None], state, result)
                if i % 20 == 0:
                    db.commit()
                if i % 200 == 0:
                    print("IMG", i, round(time.monotonic() - start, 1), flush=True)
            db.commit()
        print("IMG complete", len(todo), round(time.monotonic() - start, 1), flush=True)


def reference_rows(refs):
    fields = ["상품", "출처", "분류", "순번", "상위순번", "영역", "URL", "SHA256", "상위 해시"]
    keys = [
        "product",
        "source",
        "category",
        "seq",
        "parent_seq",
        "area",
        "url",
        "sha256",
        "parent_sha256",
    ]
    csv.field_size_limit(50000000)
    with (L0 / "references.csv").open(encoding="utf-8-sig", newline="") as stream:
        for n, raw in enumerate(csv.DictReader(stream), 1):
            if n in refs:
                r = refs[n]
                require(
                    all((raw[a] or "") == (r[b] or "") for a, b in zip(fields, keys, strict=False)),
                    n,
                )
                yield n, raw, r


def link(db, refs, ids, snapshot):
    count = edges = 0
    with closing(sqlite3.connect(PHASE1.as_uri() + "?mode=ro&immutable=1", uri=True)) as versions:
        versions.row_factory = sqlite3.Row
        for n, raw, r in reference_rows(refs):
            h, product, parent = r["sha256"], r["product"], r["parent_sha256"]
            require(not parent or r["parent_verified"], n)
            matches = [
                dict(row)
                for row in versions.execute(
                    """
                SELECT listing,sha256,url,path,revision AS document_revision,
                       json_extract(l2,'$.input_ref.revision') AS input_revision
                FROM versions WHERE listing=? AND sha256=? ORDER BY url""",
                    (product, parent),
                )
            ]
            state = (
                "상위 미기록"
                if not parent
                else "판본 없음"
                if not matches
                else "단일 후보"
                if len(matches) == 1
                else "복수 후보"
            )
            key = dict(snapshot=snapshot, ref=f"L0-{n}")
            values = dict(
                listing=product,
                media_sha256=h,
                parent_sha256=parent,
                link_state=state,
                candidates=encode(matches),
                original=encode(dict(raw=raw, product=product, ref=key["ref"])),
                supplement=encode(dict(record=n, scope="파일 참조, 모델·쪽 적용 미확정")),
                classification=encode(r),
            )
            rid = store_row(db, "media_references", key, values)
            db.executemany(
                "INSERT INTO media_reference_units VALUES (?,?) ON CONFLICT DO NOTHING",
                ((rid, oid) for oid in ids[h]),
            )
            count += 1
            edges += len(ids[h])
    require(count == len(refs), "참조 누락")
    return edges


def separate_hidden(data):
    if "size" not in data:
        return
    width, height = data["size"]

    def visible(box):
        left, top, right, bottom = box
        return right > 0 and bottom > 0 and left < width and top < height

    def partition(items, key):
        hidden = [item for item in items if not visible(item[-1])]
        if hidden:
            data.setdefault("outside", {})[key] = hidden
            items[:] = [item for item in items if visible(item[-1])]

    partition(data["words"], "words")
    for i, table in enumerate(data["tables"]):
        partition(table["cells"], f"cells_{i}")
    if "outside" in data:
        data["review"] = True
        data["tables"] = [t for t in data["tables"] if t["cells"]]


def cell_candidates(data):
    if not data.get("ocr") or not data.get("tables"):
        return
    if max(abs(a - b) for a, b in zip(data["size"], data["render_pt"], strict=False)) > 0.5:
        data["review"] = True
        return
    for table in data["tables"]:
        matches = defaultdict(list)
        for line in data["ocr"]:
            for word, (left, top, right, bottom) in line:
                x, y = (left + right) / 2, (top + bottom) / 2
                hits = [
                    (row, column)
                    for row, column, _, (a, b, c, d) in table["cells"]
                    if a <= x < c and b <= y < d
                ]
                if len(hits) == 1:
                    matches[hits[0]].append(word)
        if matches:
            table["ocr_cells"] = [
                [i, j, " ".join(words)] for (i, j), words in sorted(matches.items())
            ]


def supplement_pdf(stamp):
    # Second pass for sparse native text, including duplicate title glyphs.
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack

    pending = defaultdict(list)
    completed = set()
    with RESULT.open("rb") as stream:
        require(json.loads(stream.readline())["checkpoint"] == stamp, "입력 변경")
        for r in map(json.loads, stream):
            if "extra" in r:
                completed.add((r["sha"], r["page"]))
            elif r["state"] == "native":
                data = r["result"]
                separate_hidden(data)
                empty = any(not any(c[2] for c in t["cells"]) for t in data["tables"])
                if len(data["words"]) < 36 or (empty and len(data["words"]) < 100):
                    pending[r["sha"]].append(r["page"])
    if sum(map(len, pending.values())) == len(completed):
        return
    with (
        ExitStack() as stack,
        RESULT.open("ab") as stream,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        engines = [stack.enter_context(closing(WindowsOCR())) for _ in range(3)]
        for ocr in engines:
            print(ocr.probe(), flush=True)
        for h, pages in pending.items():
            path = f"objects/{h[:2]}/{h}.pdf"
            todo = [p for p in pages if (h, p) not in completed]
            if not todo:
                continue
            with pdf.PdfDocument(original(h, path)) as doc:
                for i in range(0, len(todo), 3):
                    jobs = []
                    for ocr, n in zip(engines, todo[i : i + 3], strict=False):
                        with closing(doc[n - 1]) as page:
                            size = page.get_size()
                            with closing(
                                page.render(scale=min(2.4, 2600 / max(size)), grayscale=True)
                            ) as bm:
                                jobs.append(
                                    (n, size, pool.submit(raster, ocr, bm.to_pil().copy(), size))
                                )
                    for n, size, job in jobs:
                        row = dict(
                            sha=h,
                            page=n,
                            extra=dict(render_pt=size, ocr=job.result(), sparse_native=True),
                        )
                        stream.write((encode(row) + "\n").encode())
                        stream.flush()
            print("PDF sparse", len(todo), flush=True)


def checkpoint_rows(stamp):
    with RESULT.open("rb") as stream:
        require(json.loads(stream.readline())["checkpoint"] == stamp, "원본 변경")
        rows = list(map(json.loads, stream))
        extra = {(r["sha"], r["page"]): r["extra"] for r in rows if "extra" in r}
        for r in rows:
            if "extra" in r:
                continue
            separate_hidden(r["result"])
            more = extra.pop((r["sha"], r["page"]), None)
            if more:
                r["result"].update(more)
                r["state"] = "pdf_ocr" if more["ocr"] else "pdf_hold"
            cell_candidates(r["result"])
            yield r["sha"], r["page"], r["state"], r["result"]


def cached(db, kind):
    for h, page, state, data in db.execute(
        "SELECT sha256,page,state,observation FROM media_observations WHERE kind=? ORDER BY id",
        (kind,),
    ):
        yield h, page, state, json.loads(data)


def load(db, stamp, units, refs, paths, from_checkpoint):
    from itertools import chain

    before = db.total_changes
    ids, pages = defaultdict(list), defaultdict(set)
    pdfs = checkpoint_rows(stamp) if from_checkpoint else cached(db, "PDF")
    with db:
        for h, page, state, data in chain(pdfs, cached(db, "IMG")):
            grade = units[h][page if page in units[h] else None]
            require(page not in pages[h] and (page > 0) == (grade["format"] == "pdf"), h)
            pages[h].add(page)
            ids[h].append(observe(db, h, paths[h], page, grade, state, data))
        require(ids.keys() == units.keys() and sum(map(len, ids.values())) == 6174, "매체 수")
        for h, expected in units.items():
            require(None in expected or pages[h] == expected.keys(), h)
        edges = link(db, refs, ids, stamp["snapshot"])
        require(
            db.execute("SELECT count(*) FROM media_reference_units").fetchone()[0] == edges,
            "중복 연결",
        )
    return db.total_changes - before


def hashes(db):
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "무결성")
    require(not db.execute("PRAGMA foreign_key_check").fetchall(), "외래 키")
    for table, col in [
        ("media_observations", "observation_id"),
        ("media_references", "reference_id"),
    ]:
        require(
            not db.execute(
                f"SELECT id FROM {table} EXCEPT SELECT {col} FROM media_reference_units LIMIT 1"
            ).fetchone(),
            table,
        )
    require(
        not db.execute("""SELECT 1 FROM media_reference_units u
            JOIN media_observations o ON u.observation_id=o.id JOIN media_references r ON u.reference_id=r.id
            WHERE o.sha256<>r.media_sha256 LIMIT 1""").fetchone(),
        "다른 파일 연결",
    )
    output = {}
    for table in ("media_observations", "media_references", "media_reference_units"):
        sha, count = hashlib.sha256(), 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY 1,2"):
            sha.update((encode(row) + "\n").encode())
            count += 1
        output[table] = dict(rows=count, sha256=sha.hexdigest())
    return output


def validate_sources(units, paths, db):
    actual = dict(
        db.execute(
            "SELECT sha256,count(*) FROM media_observations WHERE kind='PDF' GROUP BY sha256"
        )
    )
    for h, path in paths.items():
        data = original(h, path)
        if path.endswith(".pdf"):
            with pdf.PdfDocument(data) as doc:
                require(actual[h] == len(doc), h)
    require(len(actual) == 69 and sum(actual.values()) == 911, "PDF 실측")
    require(len(units) == len(paths) == 5332, "전체 해시")
    require(db.execute("SELECT count(*) FROM media_references").fetchone()[0] == 24556, "참조 수")
    require(db.execute("SELECT count(*) FROM media_observations").fetchone()[0] == 6174, "단위 수")
    require(
        not db.execute("""SELECT sha256 FROM media_observations WHERE kind='PDF'
        GROUP BY sha256 HAVING min(page) <> 1 OR max(page) <> count(*)""").fetchone(),
        "쪽 번호",
    )


def summary(db, units, refs):
    shops, products, usage = defaultdict(set), defaultdict(set), Counter()
    for r in refs.values():
        h = r["sha256"]
        shops[r["product"].split(":")[0]].add(h)
        products[h].add(r["product"])
        usage[h] += 1
    pdfs = {h for h, v in units.items() if next(iter(v.values()))["format"] == "pdf"}
    states, totals, filters, candidates = Counter(), Counter(), Counter(), []
    for kind in ("PDF", "IMG"):
        for h, page, state, data in cached(db, kind):
            states[state] += 1
            reasons = []
            if page:
                totals["tables"] += len(data["tables"])
                totals["ocr_cells"] += sum(len(t.get("ocr_cells", [])) for t in data["tables"])
                totals["tables_with_text"] += sum(
                    bool(t.get("ocr_cells")) or any((v[2] or "").strip() for v in t["cells"])
                    for t in data["tables"]
                )
                if any(t.get("ocr_cells") for t in data["tables"]):
                    reasons.append("OCR 셀 연결 점검")
                totals["cells_with_text"] += sum(
                    bool((cell[2] or "").strip()) for t in data["tables"] for cell in t["cells"]
                )
                totals["native_words"] += len(data["words"])
                totals["outside_pages"] += "outside" in data
                totals["outside_words"] += len(data.get("outside", {}).get("words", []))
                totals["native_errors"] += "native_error" in data
                totals["table_errors"] += "table_error" in data
                totals["render_errors"] += "render_error" in data
                totals["pdf_ocr_attempts"] += "ocr" in data or "render_error" in data
                totals["sparse_native"] += bool(data.get("sparse_native"))
                totals["pdf_ocr_lines"] += len(data.get("ocr", []))
                totals["pending_pages"] += None in units[h]
                if state == "pdf_hold":
                    reasons.append("보완 OCR 문자 미검출")
                if data.get("review"):
                    reasons.append(
                        "표시 영역 외 원문"
                        if "outside" in data
                        else "내장 문자·표 또는 렌더링 점검"
                    )
            else:
                frames = data.get("frames", [])
                filters.update(f["filter"] for f in frames)
                texts = [f for f in frames if "ocr" in f]
                totals["images_attempted"] += bool(texts)
                totals["frames"] += len(frames)
                totals["image_ocr_lines"] += sum(len(f["ocr"]) for f in texts)
                if data.get("second_pass"):
                    totals["second_attempts"] += 1
                    totals["second_read"] += state == "image_ocr"
                if data.get("reason"):
                    totals["svg" if data["reason"] == "SVG" else "image_errors"] += 1
                    reasons.append(data["reason"])
                if any(f["table_candidate"] for f in texts):
                    reasons.append("숫자 행 반복, 표 구조 확인")
                    totals["table_images"] += 1
                if any(f["characters"] < 10 for f in texts):
                    reasons.append("문자 부족")
                if texts and not any(f["characters"] for f in texts):
                    totals["no_characters"] += 1
            lines = data.get("ocr", []) if page else [line for f in texts for line in f["ocr"]]
            s = "".join(w[0] for line in lines for w in line)
            if s and (len(s) < 20 or len(re.findall("[A-Za-z0-9가-힣]", s)) < 0.6 * len(s)):
                reasons.append("짧은 판독 또는 기호·기타 문자 비율 높음")
            if reasons:
                candidates.append(dict(sha256=h, page=page, reasons=reasons))
    return dict(
        states=states,
        totals=totals,
        filters_by_frame=filters,
        malls={
            m: dict(
                pdf=len(hs & pdfs),
                image=len(hs - pdfs),
                shared=sum(len(products[h]) > 1 for h in hs),
            )
            for m, hs in sorted(shops.items())
        },
        multi_product=sum(len(v) > 1 for v in products.values()),
        repeated=sum(v > 1 for v in usage.values()),
        links=dict(db.execute("SELECT link_state,count(*) FROM media_references GROUP BY 1")),
        vision_candidates=candidates,
    )


def report(result):
    s, t = result["states"], result["totals"]
    holds = result["vision_candidates"]
    pdf_review = sum(bool(row["page"]) for row in holds)
    lines = [
        "# Phase 3-B · 미조사 매체 로컬 추출",
        "",
        "Phase 1-B의 미조사 5,332개 해시와 L0 참조 24,556건을 대조했다. 기존 판독 실패 U12013과 해시 없는 이력은 제외했다. "
        "동일 해시를 한 번으로 줄이면 참조 19,224건(78.3%)이 반복분이다. "
        f"두 번 이상 참조된 파일은 {result['repeated']:,}개, 여러 상품이 공유하는 파일은 {result['multi_product']:,}개다.",
        "",
        "| 몰 | PDF | 이미지 | 여러 상품 공유 |",
        "|---|---:|---:|---:|",
        *[
            f"| {m} | {v['pdf']} | {v['image']} | {v['shared']} |"
            for m, v in result["malls"].items()
        ],
        "",
        "## 판독 범위",
        "",
        f"- PDF 69개를 PDFium으로 실측해 911쪽을 처리했다. 기존 쪽수 미확인 2개는 합계 {t['pending_pages']}쪽이다. "
        f"내장 문자만 사용한 쪽은 {s.get('native', 0)}쪽이다. 문자 부족·손상 의심 등 {t['pdf_ocr_attempts']}쪽에 OCR을 시도해 "
        f"{s.get('pdf_ocr', 0)}쪽에서 문자를 얻었다. 보완 판독 보류는 {s.get('pdf_hold', 0)}쪽이다. "
        f"OCR 시도에는 내장 단어 36개 미만 또는 빈 표가 있고 단어가 100개 미만인 추가 점검 {t['sparse_native']}쪽이 포함된다.",
        f"- pdfplumber의 2행 2열 이상 표 후보는 {t['tables']:,}개이며 문자 근거가 있는 표는 {t['tables_with_text']:,}개다. "
        f"내장 문자 셀 {t['cells_with_text']:,}개와 OCR 셀 후보 {t['ocr_cells']:,}개는 겹칠 수 있다. "
        "ocr_cells는 표시 크기 차이가 0.5pt 이내이고 단어 중심이 표 안 한 셀에만 들어갈 때 연결했다. "
        "words와 cells는 표시 영역 기준 pt, 셀은 0부터 센 행·열, 내용, 좌표 순이다. OCR은 줄별 단어와 좌상단 기준 사각형을 보존한다.",
        f"- PDF {t['outside_pages']}쪽에서 표시 영역과 겹치지 않는 단어 {t['outside_words']:,}개와 영역 밖 셀은 outside에 분리했다. "
        f"내장 판독 예외 {t['native_errors']}쪽, 표 분석 예외 {t['table_errors']}쪽, 렌더링 예외 {t['render_errors']}쪽을 기록했다.",
        f"- 이미지 5,263개 중 {s.get('filtered', 0):,}개는 작은 크기·반복 배너·낮은 문자 신호로 제외했다. "
        f"{t['images_attempted']:,}개에 Windows OCR을 적용해 {s.get('image_ocr', 0):,}개에서 한 프레임 이상 영숫자·한글 등 문자 10자 이상을 검출했다. "
        f"보류 {s.get('image_hold', 0):,}개에는 SVG {t['svg']}개와 두 번째 프레임 디코딩 예외 {t['image_errors']}개가 포함된다. "
        "이 중 첫 프레임에서 OCR을 적용한 1개는 OCR 시도와 보류 양쪽에 포함된다. 이미지 좌표는 원본 프레임 px다.",
        f"- 1차 제외 표본 5개 몰 각 10개 중 5개에서 10자 이상이 검출되어, 문자 신호가 약해도 획이 모인 구간이 있거나 긴 변이 1,000px 이상인 "
        f"{t['second_attempts']:,}개를 추가 선별했다. 이 중 {t['second_read']:,}개가 10자 기준을 충족했다. 위 OCR 집계에 포함했다.",
        f"- 이미지 중 숫자가 있는 다단어 행이 3개 이상인 표 후보는 {t['table_images']:,}개다. "
        f"PDF {pdf_review}쪽과 이미지 {len(holds) - pdf_review:,}개는 결과 JSON의 vision_candidates에 사유와 함께 남겼다. 판독 건수와 겹친다.",
        "- 로컬 Windows OCR(ko-KR)만 사용했다. 외부 API 호출 0회, 비용 $0. 문자 정확도, 표 구조, 판매 모델 적용은 미확정이다. "
        "특히 작은 글씨·저대비 이미지가 필터에서 누락되거나 외관 사진 무늬가 문자로 오인될 수 있다.",
        "",
        "## 저장과 검증",
        "",
        "기존 매체 스키마를 사용했다. 참조는 L0 CSV 해시와 1부터 센 행 번호로 구분한다. "
        "연결은 파일 포함 관계만 뜻하며 특정 쪽의 규격을 상품에 귀속하지 않는다. 상위 해시가 없으면 추정하지 않는다.",
        "",
        "| 테이블 | 행 | 재실행 전후 동일 SHA256 |",
        "|---|---:|---|",
        *[f"| {k} | {v['rows']:,} | `{v['sha256']}` |" for k, v in result["after"].items()],
        "",
        "원본 5,332개 SHA256과 PDF 쪽 수, 참조 9항목을 검증했다. 같은 입력으로 체크포인트를 재사용해 적재를 반복했다. "
        "추가·변경 0행, 외래 키 위반·고아·다른 해시 연결 0건이다. OCR 자체의 반복 판독 정확도는 검증하지 않았다.",
        "프로젝트 루트에서 `.venv/Scripts/python.exe -B -X utf8 -m media_l1.phase3b_extract`"
        "로 재개한다. 처리 중에는 검증 JSON에 PDF 쪽별 JSONL을, DB에 이미지 20개 단위로 저장한다. 완료 후 검증 JSON은 최종 집계로 교체한다.",
    ]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def finish(stamp, from_checkpoint):
    units, refs, paths = inventory()
    with closing(connect()) as db:
        if from_checkpoint:
            print("load", load(db, stamp, units, refs, paths, True), flush=True)
        before = hashes(db)
        validate_sources(units, paths, db)
        print("verified originals", flush=True)
        added = load(db, stamp, units, refs, paths, from_checkpoint)
        after = hashes(db)
        require(added == 0 and before == after and fingerprint() == stamp, "재실행 변경")
        result = dict(
            inputs=stamp,
            before=before,
            after=after,
            replay_changes=added,
            api_calls=0,
            cost_usd=0,
            integrity="ok",
            foreign_key_errors=0,
            orphans=0,
            mismatch=0,
            **summary(db, units, refs),
        )
    report(result)
    RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        encode(
            {k: v for k, v in result.items() if k not in ("inputs", "before", "vision_candidates")}
        )
    )


def main():
    stamp = fingerprint()
    if RESULT.exists():
        with RESULT.open("rb") as f:
            if f.readline().strip() == b"{":
                f.seek(0)
                done = json.load(f)
                require(done["inputs"] == stamp, "입력 변경")
                with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
                    require(hashes(db) == done["after"], "완료 DB 변경")
                finish(stamp, False)
                return
    stage()
    supplement_pdf(stamp)
    images_stage()
    images_stage(second=True)
    finish(stamp, True)


if __name__ == "__main__":
    main()
