import pytest

from collector.business_no import normalize


# 공시에 나오는 삼성전자, 현대자동차 번호
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("124-81-00998", "1248100998"),
        (" 1248100998 ", "1248100998"),
        ("101-81-09147", "1018109147"),
    ],
)
def test_valid(value, expected):
    assert normalize(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "124-81-00999",
        "124810099",
        "12481009980",
        "1-248100998",
        "１２４８１００９９８",
        "",
        "0000000000",
    ],
)
def test_invalid(value):
    assert normalize(value) is None
