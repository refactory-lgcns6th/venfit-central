# 배포 API 명세 — v2

> 코드: [`api/handler.py`](../api/handler.py). 부르는 쪽은 고객사 동기화 작업이다. 화면이 부르는 백엔드 API와는 다르다.

## 공통

- 주소는 Lambda 함수 URL이다(HTTPS). 고객사가 먼저 부르고, 중앙은 고객사를 부르지 않는다.
- 모든 요청에 헤더 두 개가 필요하다: `x-customer-id`, `x-customer-key`. 틀리거나 없으면 `401`.
- 응답은 JSON이고, 오류는 `{"error": "<종류>"}`다. `400 rejected`에만 `reason`(사람이 읽는 설명)이 더 있다.
- 고객사 키를 지우거나 바꾸면 길어도 5분 안에 적용된다.

| 코드 | `error` | 언제 | 다시 보내도 되나 |
|---|---|---|---|
| `400` | `invalid json` | 본문을 JSON으로 읽을 수 없다 | 아니요. 본문을 고친다 |
| `400` | `rejected` | 신호나 동의 검사에 걸렸다. **아무것도 저장하지 않았다** | 아니요. `reason`을 보고 고친다 |
| `401` | `unauthorized` | 고객사 ID나 키가 틀리다 | 아니요 |
| `403` | `forbidden` | `GET /files`의 `key`가 없거나 지금 목록에 없다 | 아니요. `GET /manifest`를 다시 불러 새 목록의 `key`를 쓴다 |
| `404` | `no bundle` | `GET /manifest`: 아직 낸 묶음이 없다 | 다음 동기화 때 |
| `404` | `not found` | 없는 경로나 메서드 | 아니요 |
| `409` | `conflict` | `POST /signals/consent`: 같은 `request_id`로 다른 내용이 이미 있다 | 아니요. 새 `request_id`를 쓴다 |
| `413` | `too large` | 본문이 256KB를 넘는다 | 나눠서 보낸다 |
| `5xx` | (형식 없음) | 서버 문제 | 예. 신호는 두 번 저장돼도 중앙 배치가 집계할 때 없애고, 동의는 같은 `request_id`와 본문으로 보내면 한 번만 저장된다 |

## `GET /manifest`

최신 묶음 목록(`manifest.json`)을 받을 S3 서명 URL을 준다. 팀 API 명세의 C-01이다.

```json
{"manifest_url": "https://<버킷>.s3.ap-northeast-2.amazonaws.com/manifest.json?...", "expires_in": 300}
```

- `manifest_url`에서 받은 파일의 형식과 확인 순서는 [bundle-manifest.md](bundle-manifest.md)에 있다. S3에 요청할 때 `x-customer-*` 헤더는 보내지 않는다.
- `expires_in`은 초다. 지나면 다시 부른다. 주소를 저장하거나 로그에 남기지 않는다.

## `GET /files?key=<키>`

목록에 적힌 파일 하나를 받을 S3 서명 URL을 준다. `key`는 URL 인코딩해서 보낸다.

```json
{"file_url": "https://<버킷>.s3.ap-northeast-2.amazonaws.com/vendor/full-v1.tar?...", "expires_in": 300}
```

- 받을 수 있는 `key`는 지금 목록의 `schemas[].key`, `datasets.*.full.key`, `datasets.*.deltas[].key`뿐이다. 나머지는 `403`이다.
- `expires_in`은 초다. 지나면 다시 부른다. 주소를 저장하거나 로그에 남기지 않는다.

## `POST /signals`

고객사 관리자가 동의한 입고 신호를 올린다. 한 번에 1~500개, 본문 256KB까지다.

```json
{"signals": [{
  "business_no": "1234567890",
  "item_name": "SUS 볼트 M8",
  "spec": [{"axis": "나사 지름", "value": 8, "unit": "mm"}, {"axis": "재질", "value": "SUS304"}],
  "evidence": "goods_received",
  "base_month": "2026-12"
}]}
```

| 필드 | 뜻 | 검사 |
|---|---|---|
| `business_no` | 공급사 사업자번호 | 숫자(0-9) 10자리. `-`는 지운다 |
| `item_name` | ERP 입고 품목명 원문 | 비어 있지 않은 문자열. 공백뿐이면 `400`. **받은 그대로 저장한다**(앞뒤 공백, 자모가 나뉜 한글도 바꾸지 않는다) |
| `spec` | 규격 목록 | `[{axis, value, unit?}]`, 10개까지. 규격이 없으면 `[]` |
| `spec[].axis` | 축 이름 | 비어 있지 않은 문자열. 앞뒤 공백을 지워 저장한다. 지운 뒤 겹치는 축이 있으면 `400` |
| `spec[].value` | 값 | 비어 있지 않은 문자열, 숫자, 불리언. 형을 그대로 저장한다(`8`과 `"8"`은 다르다). 문자열은 앞뒤 공백을 지운다. `null`, 객체, 배열, `NaN`, 무한대는 `400` |
| `spec[].unit` | 단위 | 비어 있지 않은 문자열이나 `null`. 앞뒤 공백을 지운다. 안 보내면 `null`로 저장한다 |
| `evidence` | 근거 유형 | `goods_received`(입고 완료)만 |
| `base_month` | 기준 월 | `YYYY-MM`, 한국 시각으로 이번 달까지. 연도 `0000`은 `400` |

- **금지 필드가 하나라도 있으면 요청 전체를 거부한다**(중첩된 곳까지 본다): `customer_name`, `customer_id`, `internal_item_name`, `item_code`, `quantity`, `unit_price`, `due_date`, `transaction_date`, `po_number`. 표에 없는 다른 필드도 거부한다.
- 신호 하나가 틀려도 요청 전체를 거부한다. 빈 목록(`"signals": []`)도 거부한다.
- 글자 수 제한은 따로 없다. 본문 크기로만 막는다.
- `item_name`과 `spec`의 `axis`, 문자열 `value`, `unit`에 NUL 문자(`\u0000`)가 있으면 `400`이다. NUL과 연도 `0000`은 새로 둔 제한이 아니다. 중앙 DB(PostgreSQL)가 저장할 수 없는 값이라 미리 거부한다. NUL을 지워서 받지 않는다.

성공은 `202`다. `received`는 이번 요청에서 받은 신호 수다.

```json
{"received": 1}
```

### 저장 위치 (중앙 수집 배치가 읽는다)

- 요청마다 `signals/<customer_ref>/<받은 날 yyyy-mm-dd, KST>/<요청 ID>.json` 하나. 내용은 `{"received_at": "<UTC>", "signals": [...]}`이다.
- 같은 신호가 다시 와도 새 파일로 남긴다. 중복은 배치가 집계할 때 없앤다.
- 품목명이 같은지 비교하는 일(자모가 나뉜 한글 포함)은 배치가 한다.
- `customer_ref`는 고객사 ID의 가명이다: `HMAC-SHA256(비밀 값 customer-ref-hmac, 고객사 ID)`의 소문자 16진수 64자. 고객사 ID는 S3 경로와 내용에 남기지 않는다. 키를 바꾸면 같은 고객사가 둘로 세어지므로 바꾸지 않는다.

## `POST /signals/consent`

고객사 관리자의 신호 제공 동의나 철회를 알린다. 본문 256KB까지다.

```json
{"request_id": "6f1c1e0a-3c55-4b0e-9d3e-0c8b1b1f2a10", "action": "GRANT", "requested_at": "2026-12-24T06:00:00Z"}
```

| 필드 | 뜻 | 검사 |
|---|---|---|
| `request_id` | 고객사가 만든 요청 ID | UUID(`-`가 있는 표준 모양). 대문자는 소문자로 맞춘다 |
| `action` | 동의 또는 철회 | `GRANT` 또는 `REVOKE` |
| `requested_at` | 관리자가 요청한 시각 | 시간대가 있는 ISO 8601 시각(`Z` 또는 `+09:00`). UTC로 맞춰 저장한다. 1마이크로초보다 작은 자리는 버린다 |

- 세 필드가 모두 있어야 하고, 다른 필드가 있으면 `400`이다.

성공은 `202`다. `GRANT`는 `GRANTED`, `REVOKE`는 `REVOKED`를 준다.

```json
{"status": "GRANTED"}
```

- `request_id`마다 처음 한 번만 저장한다. 같은 내용이 다시 오면 처음 결과를 그대로 준다. 표기만 다른 같은 값(대소문자, 시간대)은 같은 내용이다.
- `action`이나 `requested_at`이 다르거나 다른 고객사가 이미 쓴 `request_id`면 `409`다. 저장된 내용은 알려 주지 않는다.
- `5xx`이거나 응답을 받지 못했으면 같은 `request_id`와 본문으로 다시 보낸다. `400`과 `409`는 그대로 다시 보내도 풀리지 않는다.

### 저장 위치와 현재 상태 (중앙 수집 배치가 읽는다)

- `consent/<request_id>.json` 하나. 내용은 `request_id`, `action`, `requested_at`(UTC), `customer_ref`, `received_at`(서버가 받은 시각, UTC)이다. 고객사 ID는 남기지 않는다.
- 현재 상태는 배치가 정한다. 고객사마다 `received_at`이 가장 늦은 기록을 쓰고, 같으면 철회가 우선이다.

## 신호를 쓰는 곳

- 고객사가 동의하면 신호는 1곳만 있어도 중앙에 올라온다. 3곳 기준은 배포할 때 쓴다.
- 현재 동의한 서로 다른 고객사가 3곳 이상이면 사람의 공개 승인 없이 `supply_summary`로 배포한다. 3곳 미만이 되면 다음 변경분에서 지운다([bundle-manifest.md](bundle-manifest.md)).
