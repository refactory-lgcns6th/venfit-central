# 배포 묶음 목록(manifest) 형식 — v2

> 바탕: 작업 지시 v11과 venfit-infra-central README "manifest 형식 v2". 코드는 [`bundle/`](../bundle).
> 지금 코드는 `vendor` 전체본과 변경분을 만든다. 아래 "지금 만드는 것"을 본다.

## 누가 쓰고 누가 읽나

| 쪽 | 하는 일 |
|---|---|
| 중앙 묶음 작업(`bundle/`, Fargate) | 파일을 S3 `bundle` 버킷에 올리고, `manifest.json`을 KMS로 서명해 마지막에 올린다 |
| 중앙 배포 API | `GET /manifest`로 `manifest.json`의, `GET /files?key=`로 목록에 있는 파일의 5분짜리 서명 URL을 준다([distribution-api.md](distribution-api.md)) |
| 고객사 동기화 작업 | 서명을 확인하고, 새 버전의 파일만 받아 `sha256`을 확인한 뒤 반영한다 |

## 파일 모양

목록은 `manifest.json` 하나다.

```json
{
  "payload": "<base64: 서명한 바이트 그대로>",
  "signature": {"alg": "ECDSA_SHA_256", "key_id": "<KMS 키 ARN>", "value": "<base64: DER 서명>"}
}
```

`payload`를 base64로 풀면 아래 JSON이 나온다.

```json
{
  "bundle_version": 12,
  "created_at": "2027-01-11T18:00:00Z",
  "schemas": [{"spec_type": "bolt", "key": "schema/bolt.json", "sha256": "..."}],
  "datasets": {
    "vendor": {
      "full": {"version": 1, "key": "vendor/full-v1.tar", "sha256": "..."},
      "deltas": [{"version": 2, "key": "vendor/delta-v2.tar", "sha256": "..."}]
    },
    "graph": {
      "full": {"version": 1, "key": "graph/base-v1.dump", "sha256": "...",
               "labels": ["Part", "Spec"], "relationship_types": ["HAS_SPEC"],
               "node_count": 8, "relationship_count": 3},
      "deltas": [{"version": 2, "key": "graph/delta-v2.cypher", "sha256": "...",
                  "node_count": 9, "relationship_count": 4}]
    },
    "term_embedding": {
      "model_id": "amazon.titan-embed-text-v2:0", "dimension": 1024,
      "full": {"version": 1, "key": "term_embedding/full-v1.parquet", "sha256": "..."},
      "deltas": []
    }
  }
}
```

| 필드 | 뜻 |
|---|---|
| `bundle_version` | 묶음 번호(정수). 목록을 새로 낼 때마다 1씩 늘어난다 |
| `created_at` | 만든 시각, ISO 8601 UTC |
| `schemas[]` | 스펙별 스키마 파일. 없으면 빈 목록 |
| `datasets.<이름>.full` | 전체 파일의 `version`(정수), `key`, `sha256`(소문자 16진수 64자) |
| `datasets.<이름>.deltas[]` | 변경분. `full.version + 1`부터 빠짐없이 순서대로 |
| `graph.full.labels`, `relationship_types` | 그래프에 있는 라벨과 관계 종류 전부(변경분에서 새로 생긴 것도 더한다) |
| `graph.*.node_count`, `relationship_count` | 그 파일까지 적용한 뒤의 노드·관계 수 |
| `term_embedding.model_id`, `dimension` | 임베딩 모델과 차원. 고객사 설정과 다르면 고객사가 받지 않는다. 변경분 없이 `full`을 통째로 바꾼다. 정의, 모델, 차원 가운데 하나라도 바뀌면 `full`을 새로 낸다 |

- **데이터셋마다 버전이 따로 늘어난다.** 바뀌지 않은 데이터셋은 앞 목록의 값을 그대로 둔다.
- 아직 한 번도 만들지 않은 데이터셋은 `datasets`에 넣지 않는다.

| 파일 | 내용 |
|---|---|
| `vendor/full-vN.tar` | 업체 정보 전체. 압축하지 않은 tar 안에 표마다 `<표>.parquet`(모든 열) |
| `vendor/delta-vN.tar` | v(N-1) → vN 변경분. `<표>.upsert.parquet`(모든 열), `<표>.delete.parquet`(기본 키만) |
| `graph/base-vN.dump` | 기준 덤프(`neo4j-admin database dump neo4j`) |
| `graph/delta-vN.cypher` | v(N-1) → vN 변경분. 한 줄에 한 문장 |
| `term_embedding/full-vN.parquet` | 정의 임베딩 전체. 열은 `term_id`, `vector`(float32 목록) |
| `schema/<spec_type>/<sha256>.json` | 신규·변경 스펙 스키마. 키의 해시는 `schemas[].sha256`과 같아야 함 |
| `schema/<spec_type>.json` | 전환 전 스펙 스키마. 내용이 같으면 기존 키와 해시를 재사용함 |

규격 종류마다 활성 파일 하나만 `schemas[]`에 등재함. 고객사 수신기가 두 경로를 모두 지원하는 것을 확인한 뒤 중앙 발행을 전환함. 발행 시 기존 객체를 덮어쓰거나 삭제하지 않으며 규격 제거는 거부함. 이전 파일을 복구할 때는 현재 업체 판본과의 호환과 파일 해시를 확인한 뒤 더 높은 묶음 판본에 다시 등재함.

파일 조회는 현재 서명 목록을 기준으로 함. 목록 전환으로 이전 키의 서명 주소를 다시 받지 못하면 최신 서명 목록부터 검증함.

- 목록에 실어 낸 파일은 같은 이름으로 덮지 않는다. 파일을 모두 올린 뒤 `manifest.json`을 마지막에 바꾼다.
- 넣지 않는 것: 고객사 정보(고객사가 보낸 품목명 원문, 고객사 가명, 고객사 수, 기준 월 포함), 개인정보(대표자 이름·전화번호·이메일), 홈페이지 원문.

### 업체 파일의 표

중앙 DB v6.0 `c02_wire`의 19개 표, 121개 컬럼이다. 컬럼 이름과 형식은 [`tables.toml`](../bundle/tables.toml)이 기준이다. `jsonb`, `uuid`, `numeric` 열은 글자(string)로 나간다.

`source`, `listing`, `product`, `listing_item`, `evidence`, `graph_schema_version`, `product_spec`, `expression`, `vendor`, `business_registration`, `business_status`, `source_vendor`, `site`, `supply_relation`, `site_capability`, `certification`, `financial_record`, `metadata_fact`, `supply_summary`

전환 중 수신기는 기존 전체본(18표 98열)과 신규 전체본(19표 121열)을 각각 검증하고 혼합 형식을 거부한다. 두 형식의 검증을 마친 뒤 신규 전체본을 발행한다. 이전 형식의 변경분은 신규 전체본에 적용하지 않는다. 복구할 때는 철회 대상을 확인하고 더 높은 판본의 전체본을 발행한다.

`supply_summary`는 고객사 신호를 모은 결과다.

- 현재 동의한 서로 다른 고객사가 3곳 이상일 때만 넣는다. 사람의 공개 승인은 없다. 3곳 미만이 되면 다음 `full`에서 빠진다. 변경분을 만들게 되면 `supply_summary.delete.parquet`으로도 알린다.
- 품목명은 중앙이 정한 공개 품목명이다.

## 서명

- 키: KMS 비대칭 키 `ECC_NIST_P256`, 알고리즘 `ECDSA_SHA_256`(venfit-infra-central `kms.tf`). 수집 배치 역할만 `kms:Sign`을 할 수 있다.
- 만드는 쪽: `digest = SHA-256(payload 바이트)` → KMS `Sign`(`MessageType = DIGEST`) → 돌려받은 DER 서명을 base64로 `signature.value`에 넣는다. KMS는 원문을 4KB까지만 받아 다이제스트로 서명한다.
- payload JSON은 키를 정렬하고 공백 없이 적는다. 받는 쪽은 JSON을 다시 만들지 않으므로 이 규칙에 기대지 않는다.
- 공개 키: venfit-infra-central README "배포 묶음 서명"의 명령으로 받은 PEM을 고객사 설정에 넣는다.

## 고객사 동기화 작업이 확인하는 순서

1. `GET /manifest`가 준 `manifest_url`에서 `manifest.json`을 받아 `alg`와 `key_id`가 설정값과 같은지 본다.
2. `payload`를 base64로 푼 **바이트 그대로** 공개 키로 서명을 확인한다. 틀리면 아무것도 반영하지 않는다.
3. `bundle_version`이 마지막으로 반영한 번호보다 작으면 멈춘다(되감기 방지).
4. 데이터셋마다 저장해 둔 버전과 비교한다.
   - `full.version`보다 작거나 처음이면 `full`을 받고, 이어서 `deltas`를 순서대로 받는다.
   - 그렇지 않으면 저장해 둔 버전보다 큰 `deltas`만 순서대로 받는다.
   - 임베딩처럼 `deltas`가 비어 있어도 `full.version`이 더 높으면 받는다.
   - 그래프는 고객사 볼륨을 다시 채우는 순서가 따로 있다(venfit-deploy `apps/neo4j/README.md`).
5. 파일마다 `GET /files?key=`로 주소를 받아 바로 내려받고 `sha256`을 확인한다. 하나라도 틀리면 멈춘다.
6. 데이터셋 하나를 한 트랜잭션으로 반영하고 버전을 기록한다.
   - **`full`을 받으면 그 데이터셋을 파일 내용과 똑같이 맞춘다. 파일에 없는 행은 지운다.** 지우지 않으면 철회된 공급 집계(`supply_summary`)가 고객사에 남는다.

## 지금 만드는 것

- `bundle` 명령은 [`tables.toml`](../bundle/tables.toml)에 적은 표 19개를 중앙 DB의 `c02_wire` 뷰에서 읽어 `vendor/full-vN.tar`를 만든다. 뷰가 읽는 준비 표(`c02_stage`)를 채우는 배치와 신호를 판정하는 배치는 아직 없다. 19개 표가 모두 비어 있으면 실패로 끝난다.
- `bundle-delta`는 직전 전체본과 연속 변경분을 검증하고 복원한다. 내용이 같으면 발행하지 않고, 달라졌으면 변경분만 추가한다.
- 그래프, 임베딩, 스키마 파일을 만드는 코드는 아직 없다. 목록에 이미 있으면 그대로 둔다.

## 확인 필요

- 업체 정보 전체를 다시 낼 주기
- 옛 파일을 지우는 규칙. 지금은 어느 경로도 저절로 지워지지 않는다
