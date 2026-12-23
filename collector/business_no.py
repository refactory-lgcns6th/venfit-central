"""사업자번호 형식 확인. 실제로 영업하는 곳인지는 국세청 상태조회로 따로 본다."""

import re

_FORMAT = re.compile(r"[0-9]{3}-?[0-9]{2}-?[0-9]{5}")
_WEIGHTS = (1, 3, 7, 1, 3, 7, 1, 3, 5)


def normalize(value: str) -> str | None:
    """숫자 10자리로 돌려준다. 형식이나 검증 번호(마지막 자리)가 틀리면 None."""
    value = value.strip()
    if not _FORMAT.fullmatch(value):
        return None
    number = value.replace("-", "")
    digits = [int(c) for c in number]
    total = sum(d * w for d, w in zip(digits, _WEIGHTS, strict=False)) + digits[8] * 5 // 10
    if (10 - total % 10) % 10 != digits[9] or number == "0000000000":
        return None
    return number
