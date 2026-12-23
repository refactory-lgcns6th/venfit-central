# 중앙 DB 테이블 SQL

`V1__<내용>.sql`, `V2__<내용>.sql` 순서로 둔다. 메타데이터 명세가 확정되면 넣는다.
이미 적용한 파일은 고치지 않고 다음 번호로 새로 만든다. 고치면 `migrate`가 멈춘다.

- 이름의 `<내용>`은 영문 소문자, 숫자, `_`만 쓴다. 번호는 1부터 빠짐없이 하나씩 늘린다.
- 파일 하나를 트랜잭션 하나로 적용한다. 중간에 실패하면 그 파일은 하나도 남지 않는다. `BEGIN`, `COMMIT`, `CREATE INDEX CONCURRENTLY`는 쓸 수 없다.
- 적용 기록은 `public.schema_migrations` 테이블에 남는다.
- 노트북에서 적용: `uv run --env-file .env python -m common.cli migrate`
