"""User-reviewed, historical HTTP 200 failure. No network exceptions for new responses."""

from hashlib import sha256

URL = "https://cdn.komachine.com/media/product-catalog/06a0b723-1822-4563-9c6b-4af6cd62e0d0"
ROOT = "https://www.komachine.com/ko/companies/cedrat-technologies/products/137925"
ERROR = "자료 차단 또는 형식 확인 필요 · ValueError"
STAMP = "2026-12-22T07:57:01.398135+00:00"
STOP = ERROR + " 2026-12-22T07:57:01.384612+00:00"
RECEIPT = "b5701a930a814b368f7982fc186dac4472b3eade0af06fd5ca35c82ea818a3af"
REPORT = "820f396939164c66cbd73bb28a7e4c5c90e52b59c191762c590dc8d6ff2c908b"
KEY = sha256(URL.encode()).hexdigest()
REVIEW = dict(
    url=URL,
    product="komachine:137925",
    ref_id=40673,
    stop=STOP,
    receipt=RECEIPT,
    report=REPORT,
    action="사용자 승인 · 기존 HTTP 200 형식 불명 자료 개별 보류 · 재요청 금지",
)


def held(r):
    return (
        r.get("attempted_for") == ROOT
        and r.get("recorded") == STAMP
        and r.get("reason") == ERROR
        and r.get("http") == 200
        and r.get("blocked") is True
        and r.get("status") == "보류"
        and not r.get("sha256")
    )


def historical(st, r):
    return (
        st.get("format_review391") == REVIEW
        and r.get("url") == URL
        and r.get("root") == ROOT
        and r.get("ref_id") == 40673
        and r.get("kind") == "file"
        and r.get("area") == "files/1"
        and held(r)
    )


def check_receipt(folder):
    f = folder / "file_cache39" / KEY[:2] / (KEY + ".json")
    if not f.is_file() or sha256(f.read_bytes()).hexdigest() != RECEIPT:
        raise ValueError("검토한 보류 자료 전송 기록 변경 · 재전송 제외")
