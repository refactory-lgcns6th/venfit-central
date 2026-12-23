import re
from pathlib import Path

import pytest

from scripts.init_env import render
from scripts.local_aws import is_local

EXAMPLE = Path(__file__).resolve().parent.parent / ".env.example"


def test_env_uses_same_password_for_server_and_app():
    text = render(EXAMPLE.read_text(encoding="utf-8"))
    assert not re.search(r"__\w+__", text)
    password = re.search(r"^POSTGRES_PASSWORD=(\w+)$", text, re.M).group(1)
    assert f'"password":"{password}"' in text
    assert password not in re.search(r"^NEO4J_PASSWORD=.+$", text, re.M).group()


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("http://127.0.0.1:5000", True),
        ("http://localhost:5000", True),
        ("", False),
        ("https://s3.ap-northeast-2.amazonaws.com", False),
        ("http://localhost.example.com", False),
    ],
)
def test_local_aws_only_accepts_this_computer(endpoint, expected):
    assert is_local(endpoint) is expected
