# 배포 묶음 목록(manifest) 형식 — 초안 v0

> 상태: **초안.** 데이터 담당과 확정하기 전이다. 확정하면 `v1`로 올리고, 그 뒤로는 고객사 동기화 작업이 깨지지 않게만 바꾼다.
> 바탕: venfit-infra-central README "manifest 형식"의 필드(`version`, `created_at`, `files`, `deleted_count`, `key_id`, `signature`). 이 문서는 그 필드를 그대로 두고, 서명 범위와 확인 순서를 정한다.

## 누가 쓰고 누가 읽나

| 쪽 | 하는 일 |
|---|---|
| 중앙 묶음 작업(`bundle/`, Fargate) | Parquet 파일을 S3 `bundle` 버킷에 올리고, `manifest.json`을 만들어 KMS로 서명해 마지막에 올린다 |
| 중앙 배포 API(`GET /manifest`) | 고객사 키를 확인하고 `manifest.json`의 5분짜리 서명 URL을 준다 |
| 사내 동기화 작업(BE `mirror`) | manifest를 받아 서명을 확인하고, 파일을 받아 해시를 확인한 뒤 사내 DB에 한 번에 반영한다 |

## 파일 모양

`manifest.json`은 **봉투(envelope)** 하나다. 서명한 바이트를 그대로 `payload`에 담아, 받는 쪽이 JSON을 다시 직렬화하지 않고 확인할 수 있게 한다.

```json
{
  "format": "venfit-bundle-manifest",
  "format_version": 0,
  "payload": "<base64: 아래 payload JSON의 UTF-8 바이트>",
  "key_id": "arn:aws:kms:ap-northeast-2:<계정>:key/<키 ID>",
  "signing_algorithm": "ECDSA_SHA_256",
  "signature": "<base64: payload 바이트의 SHA-256 다이제스트에 대한 KMS 서명(DER)>"
}
```

`payload`를 base64로 풀면 아래 JSON이 나온다.

```json
{
  "version": 123,
  "previous_version": 122,
  "type": "delta",
  "created_at": "2027-01-05T18:12:30Z",
  "mirror_schema": "v3",
  "files": [
    {
      "key": "deltas/000123/<테이블>.parquet",
      "table": "<테이블>",
      "kind": "upsert",
      "rows": 1520,
      "bytes": 482113,
      "sha256": "<파일 SHA-256, 소문자 16진수 64자>"
    },
    {
      "key": "deltas/000123/<테이블>.tombstone.parquet",
      "table": "<테이블>",
      "kind": "delete",
      "rows": 12,
      "bytes": 2048,
      "sha256": "<...>"
    }
  ],
  "deleted_count": 12
}
```

| 필드 | 뜻 | 비고 |
|---|---|---|
| `version` | 묶음 번호. 1부터 하나씩 늘어난다 | 기존 필드 |
| `previous_version` | 이 변경분이 이어 붙는 번호. 스냅샷이면 `null` | 새로 제안 |
| `type` | `snapshot`(전체) 또는 `delta`(변경분) | 새로 제안. CENTRAL README "스냅샷 + 변경분 + 폐기 통지" |
| `created_at` | 만든 시각, ISO 8601 UTC | 기존 필드 |
| `mirror_schema` | 사내 미러 테이블 구조 버전. 메타데이터 DB v3 기준이면 `v3` | 새로 제안 |
| `files[].key` | S3 `bundle` 버킷 안 키. 변경분은 `deltas/<번호>/`, 스냅샷은 `snapshots/<번호>/` | 기존 필드. `deltas/`만 90일 뒤 지워진다(venfit-infra-central `s3.tf`) |
| `files[].table` | 반영할 미러 테이블 이름 | 새로 제안. 이름은 메타데이터 DB v3에서 정한다 |
| `files[].kind` | `upsert`(넣거나 바꿈) 또는 `delete`(폐기 통지) | 새로 제안 |
| `files[].rows`, `bytes` | 행 수, 파일 크기 | 새로 제안. 받은 뒤 확인용 |
| `files[].sha256` | 파일 해시 | 기존 필드 |
| `deleted_count` | 이번 묶음에서 지운 건수 | 기존 필드 |
| `key_id`, `signature` | 서명 키와 서명. 봉투로 옮겼다 | 기존 필드 |

- payload JSON은 키를 정렬하고 공백 없이 직렬화한다(`sort_keys`, 구분자 `,` `:`). 받는 쪽은 다시 직렬화하지 않으므로 이 규칙은 만드는 쪽만 지키면 된다.
- 넣지 않는 것: 고객사 정보, 개인정보(대표자 이름·전화번호·이메일), 홈페이지 원문. 파일 내용에도 넣지 않는다(CENTRAL README "데이터 원칙").

## 서명

- 키: KMS 비대칭 키 `ECC_NIST_P256`, 알고리즘 `ECDSA_SHA_256`(venfit-infra-central `kms.tf`). 수집 배치 역할만 `kms:Sign`을 할 수 있다.
- 만드는 쪽: `digest = SHA-256(payload 바이트)` → KMS `Sign`(`MessageType = DIGEST`, `SigningAlgorithm = ECDSA_SHA_256`) → 돌려받은 DER 서명을 base64로 `signature`에 넣는다.
  - 다이제스트로 서명하는 이유: KMS `Sign`의 원문 메시지는 크기 제한이 있어, 파일 목록이 길어지면 넘을 수 있다.
- 공개 키: venfit-infra-central README "배포 묶음 서명"의 명령으로 받은 PEM을 사내 동기화 작업 설정에 넣는다. 키를 바꾸면 `key_id`로 어느 키인지 안다.

## 사내 동기화 작업이 확인하는 순서

1. `GET /manifest` → 서명 URL로 `manifest.json`을 받는다.
2. `format`이 `venfit-bundle-manifest`이고 `format_version`을 아는지 본다. 모르면 멈춘다.
3. `key_id`가 설정한 키인지 보고, `payload`를 base64로 풀어 공개 키로 서명을 확인한다. **틀리면 아무것도 반영하지 않는다.**
4. `version`이 마지막으로 반영한 번호보다 큰지 본다. 같거나 작으면 멈춘다(되감기 방지).
5. `type = delta`이면 `previous_version`이 마지막으로 반영한 번호와 같은지 본다. 다르면 스냅샷을 다시 받는다.
6. `files`를 모두 받아 `sha256`과 `bytes`를 확인한다. 하나라도 틀리면 멈춘다.
7. 한 트랜잭션으로 `upsert` → `delete` 순서로 반영하고, 반영한 `version`을 기록한다.

## 확인 필요

- **파일 받는 길:** 지금 배포 API는 `manifest.json` 하나만 서명 URL로 준다(venfit-infra-central `lambda/distribution_api/handler.py`). Parquet 파일의 서명 URL을 줄 방법이 필요하다. 안:
  - (가) `GET /manifest` 응답에 manifest의 `files[].key`마다 서명 URL을 함께 준다. API가 manifest를 읽어야 하므로 Lambda에 `bundle` 버킷 읽기가 필요하다.
  - (나) `GET /files?key=...`를 더하고, manifest에 있는 키만 허락한다.
- 미러 테이블 이름과 열(메타데이터 DB v3 중앙 14개 테이블 중 무엇을 배포하는지)
- 스냅샷을 얼마나 자주 만들지, 변경분을 몇 개까지 보관할지(`deltas/`는 90일 뒤 삭제, `snapshots/`는 삭제 규칙이 없어 정해야 한다)
- 용어집 버전을 manifest에 따로 적을지
- 그래프 파일(`graph/`, `schema/`)을 `files`에 어떻게 적을지(`table`, `kind`가 맞지 않는다)
