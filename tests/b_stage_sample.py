"""실제 원문 없이 B 1구간과 같은 형식의 합성 ZIP 구성."""

import csv
import hashlib
import io
import json
import zipfile
from pathlib import Path


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def csv_data(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def sample_profile(folder):
    path = folder / "sample.private.json"
    path.write_bytes(
        encode(
            dict(
                source="shop_test",
                host="example.invalid",
                script_id="sample_data",
                id_path=["item", "id"],
                document_suffix="test-0",
            )
        )
    )
    return str(path)


def sample():
    assigned = [["상품 키", "몰", "품목군", "상품명", "원문 URL"]]
    progress = [
        [
            "담당",
            "순번",
            "차수",
            "상품",
            "품목군",
            "검수 후보",
            "상품 URL",
            "원문 수집",
            "원문 대조",
            "규격 추출",
            "사유",
        ]
    ]
    refs = [
        [
            "상품",
            "순번",
            "분류",
            "상태",
            "URL",
            "SHA256",
            "바이트",
            "저장경로",
            "상위순번",
            "상위 해시",
            "실제 형식",
            "HTTP",
            "관측 시각",
        ]
    ]
    scope = [["상품", "수집기 판정", "대조 판정", "URL", "최초 원문 해시"]]
    summary = [["담당", "상품", "상태", "참조포함", "문제수", "기록시점"]]
    files, state, roster = {}, {}, []
    stamp = "2026-01-01T00:00:00+09:00"
    for i in range(1, 101):
        key, url = f"shop_test:{i}", f"https://example.invalid/products/{i}"
        group = "시험, 제품"
        assigned.append([key, "shop_test", group, "가상", url])
        roster.append(["B", str(i), "후속", key, group, "", url])
        state[key] = ["부분 확보", "대조 필요", "이미지 보류"]
        progress.append(roster[-1] + ["부분 확보", "대조 필요", "미실시", "이미지 보류"])
        payload = encode({"item": {"id": i}})
        raw = b'<script id="sample_data">' + payload + b"</script>"
        h = sha(raw)
        path = f"objects/{h[:2]}/{h}"
        files[path] = raw
        page = {
            "seq": 1,
            "kind": "page",
            "status": "확보",
            "root": url,
            "url": url,
            "sha256": h,
            "bytes": len(raw),
            "recorded": stamp,
        }
        image = {
            "seq": 2,
            "kind": "image",
            "status": "보류",
            "root": url,
            "url": url + "/img",
            "sha256": None,
            "parent_seq": 1,
            "parent": h,
        }
        records = [page, image, dict(image, seq=3, status="중복 참조", same_as=2)]
        files[f"reports/shop_test/{i}.json"] = encode(
            {
                "product": key,
                "owner": "B",
                "root": url,
                "records": records,
                "issues": ["이미지 보류"],
                "status": "부분 확보",
                "public": False,
                "finished": stamp,
            }
        )
        scope.append([key, "부분 확보", "대조 필요", url, h])
        summary.append(["B", key, "부분 확보", 3, 1, stamp])
        refs.append([key, 1, "page", "확보", url, h, len(raw), path, "", "", "HTML", 200, stamp])
        for rec in records[1:]:
            refs.append(
                [key, rec["seq"], "image", rec["status"], rec["url"], "", "", "", 1, h, "", "", ""]
            )
    files.update(
        {
            "progress.csv": csv_data(progress),
            "references.csv": csv_data(refs),
            "scope.csv": csv_data(scope),
            "summary.csv": csv_data(summary),
            "gaps.csv": b"key\r\n",
            "repairs.csv": b"key\r\n",
        }
    )
    meta = {
        "owner": "B",
        "stage": 1,
        "held": [],
        "damaged": [],
        "keys": list(state),
        "roster_sha256": sha(encode(roster)),
    }
    return files, meta, state, csv_data(assigned)


def package(folder: Path, files, meta, state, assignment):
    archive = folder / "Venfit_AC35_B_01_0001-0100.zip"
    done = folder / "done.json"
    plan = folder / "assignment.csv"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.writestr(
            "integrity.json",
            encode(
                {
                    "version": "3.3",
                    "supplement": meta,
                    "files": {name: sha(data) for name, data in files.items()},
                }
            ),
        )
    done.write_bytes(encode({"zip_hash": sha(archive.read_bytes()), "damaged": [], "state": state}))
    plan.write_bytes(assignment)
    return archive, done, plan
