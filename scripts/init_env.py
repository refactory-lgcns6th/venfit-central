"""노트북용 .env를 만든다. 비밀번호는 무작위로 채운다. 이미 있으면 건드리지 않는다."""

import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def render(example: str) -> str:
    """같은 이름의 자리(__이름__)에는 같은 비밀번호를 넣는다."""
    passwords: dict[str, str] = {}
    return re.sub(
        r"__[A-Z0-9_]+?_PASSWORD__",
        lambda m: passwords.setdefault(m.group(), secrets.token_hex(16)),
        example,
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        with (ROOT / ".env").open("x", encoding="utf-8", newline="\n") as file:
            file.write(render((ROOT / ".env.example").read_text(encoding="utf-8")))
    except FileExistsError:
        print(".env가 이미 있어 그대로 둔다")
        return 0
    print(".env를 만들었다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
