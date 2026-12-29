# 중앙 DB 테이블 SQL

`V1__<내용>.sql`, `V2__<내용>.sql` 순서로 둔다.
이미 적용한 파일은 고치지 않고 다음 번호로 새로 만든다. 고치면 `migrate`가 멈춘다.

V4는 비공개로 관리한다. 저장소 루트에서 `bash .agents/docs-sync.sh`로 본 저장소 옆에 문서를 받은 뒤 `uv run python -m common.v4`를 실행한다. 고정한 커밋의 파일만 가져오며 해시가 다르면 기존 파일을 덮어쓰지 않는다. CI와 배치 이미지 빌드에서는 같은 판본을 읽기 전용으로 가져온다.

| 파일 | 내용 |
|---|---|
| `V1__llm_calls.sql` | LLM 호출 수와 받은 결과(`public`) |
| `V2__central_schema_v5_6.sql` | 중앙 DB v5.6. 원장 `venfit`, 배포 준비 표 `c02_stage`, 배포용 뷰 `c02_wire`(18개) |
| `V3__stage_fk_indexes.sql` | 승인 목록 재반영 시 `c02_stage`의 외래 키 검사에 필요한 인덱스 추가. 기존 인덱스와 복합 인덱스의 선두 열 재사용 |
| `V4__central_schema_v6_0.sql` | 중앙 DB v6.0. 원장·준비 표의 신규 근거와 기간, 업체 추가 정보, 준비 표 참조 인덱스와 배포 뷰 갱신 |

`c02_wire`의 뷰를 바꾸면 [`bundle/tables.toml`](../bundle/tables.toml)과 [`contracts/bundle-manifest.md`](../contracts/bundle-manifest.md)도 함께 바꾼다. 다르면 시험이 실패한다.

- 이름의 `<내용>`은 영문 소문자, 숫자, `_`만 쓴다. 번호는 1부터 빠짐없이 하나씩 늘린다.
- 파일 하나를 트랜잭션 하나로 적용한다. 중간에 실패하면 그 파일은 하나도 남지 않는다. `BEGIN`, `COMMIT`, `CREATE INDEX CONCURRENTLY`는 쓸 수 없다.
- 적용 기록은 `public.schema_migrations` 테이블에 남는다.
- 노트북에서 적용: `uv run --env-file .env python -m common.cli migrate`
