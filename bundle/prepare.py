"""공개 검토가 끝난 전체 목록을 준비 표에 반영한다. 파일을 발행하지 않는다."""

import json
import re

import psycopg
from psycopg.types.json import Jsonb

from bundle.tables import load_tables
from common.clients import advisory_lock


def _valid_key(name: str, key: int | str) -> bool:
    if name == "business_registration":
        return isinstance(key, str) and re.fullmatch(r"[0-9]{10}", key) is not None
    if name == "expression":
        return (
            isinstance(key, str)
            and re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", key
            )
            is not None
        )
    return type(key) is int and -(2**63) <= key < 2**63


def _check_fields(pairs):
    # 중첩 객체와 중복 키도 변환 전에 확인한다.
    if any(
        key.casefold() in {"facts", "review", "reviews", "role_review", "review_memo"}
        for key, _ in pairs
    ):
        raise ValueError("근거 위치에 내부 검토 항목이 있다")


def _check_locator(value: str) -> None:
    if not isinstance(value, str):
        raise ValueError("공개할 근거 위치는 문자열이어야 한다")
    stripped = value.lstrip().removeprefix("\ufeff").lstrip()
    if not stripped:
        raise ValueError("공개할 근거 위치가 비어 있다")
    # locator는 일반 문자열도 허용한다. 객체·배열처럼 시작한 값은 판독 실패 시 보류한다.
    if stripped.startswith(("{", "[")):
        try:
            json.loads(stripped, object_pairs_hook=_check_fields)
        except (json.JSONDecodeError, RecursionError):
            raise ValueError("근거 위치의 구조를 확인할 수 없다") from None


def prepare_approved(
    conn: psycopg.Connection,
    ids: dict[str, list[int | str]],
    *,
    approved_locators: dict[int, str],
) -> None:
    """호출자가 검토한 전체 PK와 근거별 공개 위치를 받는다. 누락 행은 철회된다."""
    if not conn.autocommit or conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise ValueError("독립된 autocommit 연결이 필요하다")
    names = {table.name for table in load_tables()} - {"supply_summary"}
    if not isinstance(ids, dict) or ids.keys() != names:
        raise ValueError("승인 표 목록이 계약과 다르다")
    # 잠금을 얻는 동안 호출자가 바꾼 목록이 검사를 건너뛰지 않게 한다.
    if not all(isinstance(keys, list) for keys in ids.values()):
        raise ValueError("PK 배열이 필요하다")
    ids = {name: keys.copy() for name, keys in ids.items()}
    if not any(ids.values()):
        raise ValueError("승인 목록 전체가 비어 있다")
    for name, keys in ids.items():
        if not all(_valid_key(name, key) for key in keys):
            raise ValueError(f"{name}: 잘못된 PK 목록")
        if len(set(keys)) != len(keys):
            raise ValueError(f"{name}: 중복 PK")
    if not isinstance(approved_locators, dict):
        raise ValueError("근거별 공개 위치가 필요하다")
    approved_locators = approved_locators.copy()
    if any(type(key) is not int for key in approved_locators) or approved_locators.keys() != set(
        ids["evidence"]
    ):
        raise ValueError("승인된 근거와 공개 위치 목록이 다르다")
    for value in approved_locators.values():
        _check_locator(value)

    with advisory_lock(conn, "bundle"), conn.transaction():
        conn.execute("set transaction isolation level repeatable read")
        conn.execute("select c02_stage.refresh_approved(%s)", (Jsonb(ids),))
        # 승인 후 근거 위치가 바뀌었으면 교체 전체를 되돌린다.
        for key, locator in conn.execute("select evidence_id, locator from c02_stage.evidence"):
            if approved_locators.get(key) != locator:
                raise ValueError("근거 위치가 승인한 내용과 다르다")
