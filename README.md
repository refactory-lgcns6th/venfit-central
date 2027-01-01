# venfit-central

벤핏(Ven:Fit) **중앙 서버 앱** 레포. 벤핏이 직접 운영하는 중앙 서버에서 도는 코드를 모은다.
중앙 서버는 공공 데이터와 업체 홈페이지에서 공급업체 정보를 모아 정리하고, 고객사(사내 설치형 벤핏)가 내려받을 수 있게 배포한다.

인프라(AWS 자원)는 이 레포가 아니라 [venfit-infra-central](https://github.com/refactory-lgcns6th/venfit-infra-central)에 있다.
이 레포는 그 위에서 도는 **내용물**(코드, 이미지, 테이블)을 맡는다.

> 상태: 레포 뼈대, 노트북 개발 환경, 공통 부품, 배포 API 코드, 배포 워크플로까지 있다(AWS에는 아직 올리지 않았다). `migrate`는 중앙 DB v6.0까지 적용하고, `bundle`은 배포 표 19개로 업체 정보 전체 묶음을 만든다. 배포 전에 고객사 수신기의 기존·신규 전체본 호환 검증을 마친다. `daily` 명령은 자리만 있고 실행하면 실패로 끝난다.
> 수집, 신호 판정, 품목 표현과 정의 임베딩은 데이터 파이프라인 규칙을 정한 뒤 만든다.

## 하는 일

| 일 | 내용 |
|---|---|
| 수집 | 공공 API·파일(공장등록, 근로복지공단, 국민연금, 국세청 상태조회 등)과 업체 홈페이지를 대상별 주기로 수집 |
| 정리 | 사업자번호·국세청 확인, 휴폐업 제외, 중복 정리, 규칙 기반 품목·규격 추출 |
| 품목 표현과 정의 임베딩 | 품목을 부르는 여러 표현을 모으고, 정의를 임베딩으로 만든다 |
| 배포 묶음 | 데이터셋(업체 정보, 그래프, 임베딩)마다 전체와 변경분 파일을 만들고, 목록 하나에 적어 서명 |
| 배포 API | 고객사 키를 확인하고 짧게 유효한 다운로드 주소(S3 서명 URL)를 준다. 고객사가 동의한 입고 신호와 동의·철회를 받는다 |
| 중앙 DB | 중앙 DB v6.0 스키마(마이그레이션). 원장 `venfit`, 배포 준비 표 `c02_stage`, 배포용 뷰 `c02_wire` |

## 업체 단독 발행 (추천 자료 도입 전)

추천 자료와 함께 공급할 때는 아래 단독 명령을 먼저 실행하지 않는다. 추천 자료가 등재되면 단독 발행을 차단한다.

업체 단독 최초 전체본은 `bundle`로 발행한다. 직전 배포 계약이 v6.0임을 확인한 뒤에만
`python -m common.cli bundle-delta --previous-contract v6.0`을 실행한다.
목록에는 계약 번호가 없어 실행자가 확인해야 한다. 기존 서명 키에 대한 `kms:Verify` 권한도 필요하다.
전체본부터 변경분을 순서대로 복원하므로 이력이 길수록 읽기와 임시 저장 비용이 커진다.
큰 파일은 분할 업로드하고 완료 시 같은 경로에 파일이 있으면 덮어쓰지 않는다.

통신 장애는 최대 세 번 더 시도한다. 목록이 없거나 파일이 손상돼도 전체본을 자동 발행하지 않는다.

변경분 저장 후 목록 갱신에 실패하면 마지막 정상 목록과 파일을 그대로 보존한다.

1. 다른 발행 작업을 멈추고 로그와 최신 `manifest.json`의 서명을 확인한다. 충돌 경로가 목록에 있거나 과거 발행 여부가 불명확하면 파일을 건드리지 않고 중단한다.
2. 발행 기록과 대조해 미발행이 확인되면 원인을 해결하고 같은 입력으로 `bundle-delta`를 다시 실행한다. SHA-256이 같으면 기존 파일을 재사용한다.
3. 입력이 바뀌어 같은 경로의 해시가 다르면 덮어쓰거나 반복 실행하지 않는다. 가능하면 원래 입력을 복구해 2번부터 다시 진행한다.
4. 원래 입력을 복구할 수 없다면 수동 복구를 중단하고 확인 담당자와 보존 위치, 삭제 승인 절차를 먼저 정한다. 현재 인프라 설정은 `bundle` 버킷의 버전 관리를 켜지 않으므로 삭제하거나 덮어쓴 파일을 이전 버전으로 되돌릴 수 없다.
5. 담당자가 미발행 여부를 다시 확인하고 지정한 위치에 파일을 복사한다. 원본과 복사본의 SHA-256이 일치하고 삭제 승인을 받은 경우에만 충돌 경로의 미발행 파일을 삭제한 뒤 `bundle-delta`를 다시 실행한다. 어느 조건이라도 확인할 수 없으면 원본을 그대로 두고 중단한다.

## 발행 전 업체 판본 확인

최초 공급은 `python -m common.cli bundle-preview --initial`로 확인한다.
기존 목록이 있으면 직전 계약을 확인하고 `python -m common.cli bundle-preview --previous-contract v6.0`을 실행한다.
최초 모드에서 목록이 있거나 갱신 모드에서 목록이 없으면 중단한다.

성공 로그의 `vendor_version`과 `vendor_sha256`은 검수 대상 판본과 현재 전체본 TAR의 SHA-256이다.
`status`는 최초(initial), 변경 없음(unchanged), 변경 있음(changed) 중 하나다.
직전 목록 서명 검증과 업체 파일 복원에는 읽기 권한과 KMS 검증 권한이 필요하다.
임시 파일은 종료 시 정리한다. 판본을 예약하지 않으므로 발행 시 두 값을 다시 대조한다.

## 추천 자료 검수 폴더 만들기

`bundle-preview` 한 번의 성공 로그 전체를 UTF-8 JSON Lines로 저장한다.
첫 공급 예시이며 기존 목록이 있으면 첫 명령의 `--initial`을 `--previous-contract v6.0`으로 바꾼다.

```sh
python -m common.cli bundle-preview --initial > preview.jsonl
python -m common.cli bundle-review --preview preview.jsonl --input-dir candidate --output-dir review-1
```

입력 폴더에 아래 세 파일을 준비한다. JSON과 JSON Lines는 UTF-8을 사용한다.

- `metadata.json`에 `graph`, `schemas`, `model_id`, `dimension`, `embedding_version`을 넣는다.
  `graph`에는 `version`, `delta`(불리언), `labels`와 `relationships`(이름 배열), 적용 후 `nodes`와 `edges`(건수)를 기록한다.
  `schemas`는 규격별로 `specType`, 공개된 `graphSchemaVersionId`, `nodes`, `relations`, `properties`, `units`를 담은 문서 배열이다.
- `delta`가 거짓이면 `graph.dump`, 참이면 `graph.cypher`를 제공한다. 최초 공급은 그래프 전체본과 임베딩 모두 1판부터 시작한다.
- `vectors.jsonl`은 공개 표현마다 한 행씩 `term_id`(소문자 UUID 오름차순), `definition`, `vector`(숫자 배열)를 담는다. 모델과 차원은 배치 설정과 일치해야 한다.

`bundle-review`는 AWS 호출 없이 읽기 전용 DB에서 업체 전체본을 다시 만들어 해시와 공개 표현·정의, 스키마 판본을 대조한다.
임시 전체본과 검수 자료를 저장할 수 있는 접근 제한된 상위 폴더에서 실행한다. 기존 출력 경로는 덮어쓰지 않는다.
성공하면 새 폴더 안에 그래프 파일, 정의 원문이 포함된 벡터 파일, 두 파일의 해시와 업체 판본·해시가 든 `review.json`이 생긴다.

로그의 `review_sha256`은 검수 후보 식별값이다. 검수자는 그래프 복원 결과와 자료를 확인하고 목록의 SHA-256을 별도로 계산해 대조한다.
생성만으로 승인·서명·발행되지 않는다. 직전 발행 이력과의 판본 연속성 및 실제 업체 판본은 발행 시 다시 확인한다.

### 배치 사이에 S3로 검수 자료 넘기기

작업마다 `RAW_BUCKET` 안에 새 상대 경로를 정한다. 버킷 이름과 `s3://`는 넣지 않는다.
기존 로컬 방식과 달리 두 배치가 같은 디스크를 쓸 필요가 없다.

```sh
# 최초 공급용 미리보기. 갱신은 --initial 대신 --previous-contract v6.0 사용
python -m common.cli bundle-preview --initial --s3-prefix "$JOB_PREFIX"
# 같은 작업의 입력을 모두 올린 뒤 별도 배치에서 실행
python -m common.cli bundle-review --s3-prefix "$JOB_PREFIX"
```

| 작업 경로 아래 | 용도 |
|---|---|
| `preview.json` | 미리보기 성공 시 업체 판본, 전체본 해시, 변경 상태만 저장 |
| `input/` | 위에서 설명한 입력 파일 세 개를 준비하고 실행 중 변경 금지 |
| `review/` | 그래프와 벡터 저장 후 마지막에 `review.json` 저장 |

검수 목록이 없으면 미완료 상태다. 실패 시 기존 파일을 지우지 않고 같은 입력으로 재시도한다.
같은 경로의 다른 내용은 덮어쓰지 않는다. 입력이나 판본이 달라지면 새 작업 경로를 사용한다.
검수자는 `review/`의 파일과 그래프 복원 결과를 확인하고 검수 목록의 SHA-256을 별도로 전달한다.
두 명령 모두 자동 승인이나 발행을 하지 않는다.

검수 자료에 정의 원문이 포함되므로 접근을 제한한다. 배치의 쓰기 가능한 임시 공간(컨테이너 기본 `/tmp`)에
입력과 결과 파일, 업체 전체본이 함께 들어갈 여유가 필요하다. 명령 종료 시 로컬 임시 파일은 정리한다.

## 폴더 구성

```
common/        공통 부품: 설정, DB·Neo4j·AWS 연결, 마이그레이션 실행, LLM 호출 틀, 로그, 재시도, 명령(cli)
ingest/        쇼핑몰 B 1구간 오프라인 인수와 L0 입력 생성 (로컬 전용, 실행 방법은 ingest/README.md)
collector/     수집 공통 부품(가져오기, 원문 저장, 사업자번호 확인). (예정) 출처별 수집, 국세청 확인, 규칙 추출
bundle/        업체 전체본·변경분 만들기 + 서명. 내보낼 표 19개는 tables.toml. 검수한 그래프·규격 스키마·정의 임베딩 발행
api/           배포 API (AWS Lambda). 명세는 contracts/distribution-api.md
migrations/    중앙 DB 테이블 SQL (V1__..., V2__...). V1은 LLM 호출 기록, V2는 중앙 DB v5.6, V3는 인덱스, V4는 중앙 DB v6.0
contracts/     고객사와 맞추는 약속: 미러 테이블 구조, 묶음 형식, 배포 API 명세 (버전 관리)
scripts/       노트북 개발 환경 준비
Dockerfile     수집 배치 이미지 (명령: daily, migrate, bundle, bundle-delta, bundle-preview, bundle-assets, check)
compose.yaml   노트북 개발 환경
```

### 업체와 추천 자료 함께 발행

배치 진입점은 `bundle.assets.publish_assets`다. 자동 실행에는 연결하지 않았다.

새 해시 경로로 발행할 때는 로컬 폴더와 S3 검수 패키지 모두 고객사 EKS에서 기존·신규 경로를 받는 수신기의 배포와 적용을 확인했다는 인프라 담당의 [#70](https://github.com/refactory-lgcns6th/venfit-central/issues/70) 기록을 확인한 뒤 `bundle-assets`를 실행한다.

1. 배포용 업체 전체본의 해시(`vendor_sha256`)와 목표 업체 판본(`vendor_version`)에 맞춰 그래프·규격 스키마·정의 벡터를 검수한다. 최초 공급은 빈 목록에 한해 `initial=True`와 업체 1판을 명시한다. 갱신 시 직전 계약(`previous_contract`)은 v6.0이어야 한다.
2. 발행기가 같은 잠금에서 업체 스냅샷을 다시 읽고 해시를 대조한다. 갱신은 직전 판본을 복원해 변경분만 만든다. `check_graph(파일, 그래프 목록, 업체 전체본 해시)`는 검수한 업체와 그래프의 일치 여부를 확인한다.
3. 대상 업체의 공개 스키마 판본과 표현 UUID 오름차순의 (UUID, 정의, 벡터)를 대조한다. 정의가 바뀌면 벡터가 같아도 다음 임베딩 전체본을 요구한다. 바뀐 규격은 내용 해시 경로에 저장하고 이전 파일은 보존한다.
4. 바뀐 파일만 조건부 저장하고 해시를 검증한 뒤 서명 목록을 한 번 교체한다. 실패 후 같은 입력으로 다시 실행하면 일치하는 파일을 재사용한다. 다른 내용이 같은 경로에 있으면 중단한다.

업체 스냅샷 재생성과 비교에는 임시 공간이 필요하다. 고객사 내부의 적용 순서는 별도다.

#### 검수 폴더로 실행하기

`bundle-assets`는 설정한 버킷에 파일과 서명 목록을 **실제로 발행**한다. 판본 확인만 필요하면 `bundle-preview`를 사용한다. 검수 자료는 저장소·이미지 밖의 읽기 전용 폴더에 둔다.

```bash
# 최초 공급
python -m common.cli bundle-assets --review-dir "$REVIEW_DIR" --review-sha256 "$REVIEW_SHA256" --initial
# 기존 목록 갱신
python -m common.cli bundle-assets --review-dir "$REVIEW_DIR" --review-sha256 "$REVIEW_SHA256" --previous-contract v6.0
```

두 명령 중 해당하는 하나만 실행한다. `REVIEW_SHA256`에는 검수자가 별도로 전달한 `review.json` 원본 바이트의 SHA-256(소문자 64자리)을 넣는다. 실행할 폴더에서 직접 계산한 값으로 검수 확인을 대신하지 않는다.

| 폴더 안 파일 | 입력 |
|---|---|
| `review.json` | UTF-8 객체. `bundle-preview`의 `vendor_version`·`vendor_sha256`, `graph`, 규격 문서 배열 `schemas`, `model_id`, `dimension`, `embedding_version`, `vectors_sha256` |
| `graph.dump` 또는 `graph.cypher` | `graph.delta`가 false이면 복원 검수한 덤프, true이면 적용 검수한 변경문 |
| `vectors.jsonl` | UTF-8 한 줄에 `term_id`, `definition`, `vector`를 가진 객체 하나. UUID 오름차순. 줄바꿈까지 포함한 파일 해시를 `vectors_sha256`에 기록 |

`graph`에는 파일의 `sha256`, `version`, `delta`, 이름 배열 `labels`·`relationships`, 적용 후 건수 `nodes`·`edges`를 넣는다. `schemas`에는 각 규격의 `specType`, `graphSchemaVersionId`, `nodes`, `relations`, `properties`, `units`를 넣는다. 모델과 차원은 실행 환경과 일치해야 한다.

명령은 검수 목록과 파일의 일치 여부를 확인한다. 그래프 복원과 변경문 안전성 검수는 목록 승인 전에 수행한다. 실행 중 미리보기와 발행은 같은 잠금을 쓴다. 실패하면 마지막 정상 목록을 확인하고 원인 해소 후 같은 입력으로 재시도한다. 충돌한 파일은 덮어쓰지 않는다.

#### S3 검수 폴더로 실행하기

배치에서 로컬 폴더 대신 `--review-s3-prefix`를 지정할 수 있다. 두 입력 방식 중 하나만 사용한다.
이 명령도 **실제로 발행**한다. 아래는 갱신 예시이며 최초 공급은 `--previous-contract v6.0` 대신 `--initial`을 쓴다.

```bash
REVIEW_PREFIX="${JOB_PREFIX%/}/review"
python -m common.cli bundle-assets --review-s3-prefix "$REVIEW_PREFIX" --review-sha256 "$REVIEW_SHA256" --previous-contract v6.0
```

`REVIEW_PREFIX`는 설정된 `RAW_BUCKET` 안의 상대 경로다. 버킷 이름과 `s3://`는 넣지 않는다.
검수자에게 별도로 받은 SHA-256으로 `review.json`을 먼저 확인한다.
이후 목록에서 지정한 종류의 그래프 한 개와 `vectors.jsonl`만 내려받아 해시를 검증한다.
정의 원문이 포함되므로 검수 폴더 접근을 제한하고, 배치에는 기존 발행용 임시 공간 외에 검수 파일 크기만큼 여유를 둔다.

수신이 실패하면 서명과 배포 저장 전에 중단한다. 성공과 실패 모두 종료 시 임시 폴더를 정리한다.
파일과 권한을 확인한 뒤 같은 경로와 검수 해시로 재시도한다. 자료가 바뀌면 새로 검수한다.

## 노트북에서 돌리기

[uv](https://docs.astral.sh/uv/)와 Docker가 필요하다. Python 3.12는 uv가 받는다.

```
uv sync
bash .agents/docs-sync.sh                                # 본 저장소 옆에 비공개 문서 받기
uv run python -m common.v4                                 # 비공개 문서에서 중앙 V4 설치 파일 준비
uv run python scripts/init_env.py                          # .env 만들기(비밀번호는 무작위). 처음 한 번
docker compose up -d --wait                                # PostgreSQL 16, Neo4j 5.26.35, AWS 대용 서버
uv run --env-file .env python scripts/local_aws.py         # 버킷과 서명 키. 대용 서버를 다시 켤 때마다
uv run --env-file .env python -m common.cli check          # 연결 확인
```

- 배치 이미지로 확인: `docker compose run --rm --build batch check`
- 검사: `uv run ruff check`, `uv run ruff format --check`, `uv run pytest`. PR에서도 같은 검사가 돈다.
- DB와 AWS 대용 서버를 쓰는 시험: `uv run --env-file .env pytest -m services`. 시험용 DB를 따로 만들고 지워 개발 데이터는 건드리지 않는다.
- AWS 대용 서버(moto)는 S3, KMS, Secrets Manager를 흉내 낸다. `.env`의 `AWS_ENDPOINT_URL` 때문에 진짜 AWS로 가지 않는다.
- `venfit-deploy`의 노트북용 Neo4j와 같은 포트(7474, 7687)를 쓴다. 둘 중 하나만 켠다.
- 비밀번호를 바꾸려면 `docker compose down -v`로 데이터까지 지우고 `.env`를 다시 만든다.
- 환경 변수 이름은 venfit-infra-central `batch.tf`와 같다. 한쪽을 바꾸면 `common/config.py`와 `.env.example`도 함께 바꾼다.

## 어떻게 돌아가나

```
EventBridge Scheduler (매일 03:00 KST)
  → ECS Fargate: collector → 품목 표현과 정의 임베딩 → bundle
      → 중앙 PostgreSQL (중앙 DB v6.0)
      → S3 raw (원문), S3 bundle (배포 묶음)

사내 벤핏 미러링 작업 → 배포 API (고객사 키) → S3 서명 URL → 묶음 다운로드 → 사내 DB에 반영
```

- 배치 이미지(ECR)와 배포 API 코드(Lambda)는 이 레포의 `deploy` 워크플로로 올린다. 아래 "AWS에 올리기".
- 자원(ECR, Fargate 작업 정의, Lambda 함수, 스케줄, RDS, S3)은 venfit-infra-central이 만든다.
- 테이블 변경은 같은 이미지의 `migrate` 명령을 Fargate 작업으로 한 번 실행해 적용한다.

## AWS에 올리기

병합만으로는 올라가지 않는다. Actions → **deploy** → **Run workflow**(`main`)에서 올릴 것을 고른다. PR과 같은 검사를 다시 통과해야 올라간다.

| 고르는 것 | 하는 일 |
|---|---|
| `api` | `api/handler.py`를 배포 API 함수에 올린다. 바로 적용된다 |
| `image` | 배치 이미지를 커밋 해시 태그로 ECR에 올린다. 배치에 쓰려면 venfit-infra-central에서 `collector_image_tag`를 그 태그로 바꾸는 PR을 올린다 |

처음 한 번 준비할 것
1. venfit-infra-central의 bootstrap과 본체를 적용한다(함수와 ECR 저장소가 있어야 한다).
2. 이 레포 Settings → Secrets and variables → Actions에서 **Secret** `AWS_DEPLOY_ROLE_ARN`에 bootstrap 출력값 `app_deploy_role_arn`을 넣는다. 비밀번호는 아니지만 계정 번호가 들어 있고 이 레포의 로그가 공개라 Variable로 두지 않는다.

되돌리기: 문제가 된 커밋을 되돌리는 PR을 `main`에 병합하고 다시 올린다.

## 데이터 원칙

- **중앙 LLM은 공개 부품 스펙에만 쓴다.** 스펙 분해, 스펙 종류별 스키마 생성에 Bedrock을 쓴다. 고객사 품목명은 Haiku와 대체 LLM에 보내지 않는다. 하루 호출 상한(`SPEC_LLM_DAILY_CALL_LIMIT`)은 앱이 지킨다.
- **임베딩(Titan, 서울 리전)에는 품목 정의와 고객사가 동의한 입고 품목명을 보낸다.** 같은 품목인지는 임베딩으로 찾은 후보를 규칙으로 검증해 중앙 배치가 판정한다. 견적과 협상은 고객사 안에서 한다.
- **고객사 정보는 중앙으로 오지 않는다.** 요청 문장, 견적, 단가, 거래 이력은 받지 않는다. 예외는 관리자가 동의한 입고 신호 다섯 필드(ERP 품목명 원문 포함)뿐이다. 원문은 배포하지 않는다.
- **개인정보를 배포하지 않는다.** 대표자 이름, 전화번호, 이메일은 묶음에 넣지 않는다.
- **재배포 조건을 지킨다.** 출처별 이용 조건상 재배포가 허용된 데이터만 묶음에 넣는다. 홈페이지 원문은 배포하지 않고 뽑은 사실과 출처 링크만 넣는다.
- 서비스 대상 업체는 사업자번호가 있고 국세청 상태조회로 확인된 업체만이다.

## 개발 규칙

org 공통 규칙을 따른다.

- 브랜치: `종류/이슈번호/내용` (예: `feat/21/collector-nts-status`)
- PR 제목: `종류 : [영역] 내용` (예: `feat : [collector] 국세청 상태조회 추가`)
- PR 본문은 org 템플릿 항목을 채우고 `Closes #이슈번호`를 적는다.
- 비밀 값(API 키, DB 비밀번호)은 코드에 넣지 않는다. 실행 시 AWS Secrets Manager에서 받는다.

## 관련 레포

| 레포 | 관계 |
|---|---|
| [venfit-infra-central](https://github.com/refactory-lgcns6th/venfit-infra-central) | 이 앱이 도는 중앙 AWS 자원 |
| [venfit-infra-customer](https://github.com/refactory-lgcns6th/venfit-infra-customer) | 묶음을 받아 쓰는 사내 설치형 인프라 |
| [venfit-backend](https://github.com/refactory-lgcns6th/venfit-backend) | 사내 벤핏 백엔드 (미러링 작업이 `contracts/`를 따름) |
