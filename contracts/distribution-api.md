# 배포 API 명세 — v1(작업 지시 v11)

> 바탕: 작업 지시 v11과 venfit-infra-central README "배포 API 경로". `POST /consent`는 본문 항목이 정해지지 않아 아직 없다(아래 "확인 필요").
> 코드: [`api/handler.py`](../api/handler.py). 부르는 쪽은 고객사 동기화 작업이다. 화면이 부르는 백엔드 API와는 다르다.

## 공통

- 주소는 Lambda 함수 URL이다(HTTPS). 고객사가 먼저 부르고, 중앙은 고객사를 부르지 않는다.
- 모든 요청에 헤더 두 개가 필요하다: `x-customer-id`, `x-customer-key`. 틀리거나 없으면 `401`.
- 응답은 JSON이고, 오류는 `{"error": "<종류>"}`다. `400 rejected`에만 `reason`(사람이 읽는 설명)이 더 있다.
- 고객사 키를 지우거나 바꾸면 길어도 5분 안에 적용된다.

| 코드 | `error` | 언제 | 다시 보내도 되나 |
|---|---|---|---|
| `400` | `invalid json` | 본문을 JSON으로 읽을 수 없다 | 아니요. 본문을 고친다 |
| `400` | `rejected` | 신호 검사에 걸렸다. **아무것도 저장하지 않았다** | 아니요. `reason`을 보고 고친다 |
| `401` | `unauthorized` | 고객사 ID나 키가 틀리다 | 아니요 |
| `403` | `forbidden` | `GET /files`의 `key`가 없거나 지금 목록에 없다 | 아니요. `GET /manifest`를 다시 받아 그 안의 `key`를 쓴다 |
| `404` | `no bundle` | `GET /manifest`: 아직 낸 묶음이 없다 | 다음 동기화 때 |
| `404` | `not found` | 없는 경로나 메서드 | 아니요 |
| `413` | `too large` | 본문이 256KB를 넘는다 | 나눠서 보낸다 |
| `5xx` | (형식 없음) | 서버 문제 | 예. 같은 신호가 두 번 저장돼도 중앙 배치가 셀 때 없앤다 |

## `GET /manifest`

최신 묶음 목록(`manifest.json`)을 그대로 준다. 형식과 확인 순서는 [bundle-manifest.md](bundle-manifest.md)에 있다.

```json
{"payload": "<base64>", "signature": {"alg": "ECDSA_SHA_256", "key_id": "<KMS 키 ARN>", "value": "<base64>"}}
```

- 고객사는 `payload`를 base64로 푼 바이트 그대로 서명을 확인한다.

## `GET /files?key=<키>`

목록에 적힌 파일 하나를 받을 S3 서명 URL을 준다. `key`는 URL 인코딩해서 보낸다.

```json
{"file_url": "https://<버킷>.s3.ap-northeast-2.amazonaws.com/vendor/full-v1.tar?...", "expires_in": 300}
```

- 받을 수 있는 `key`는 지금 목록의 `schemas[].key`, `datasets.*.full.key`, `datasets.*.deltas[].key`뿐이다. 나머지는 `403`이다.
- `expires_in`은 초다. 지나면 다시 부른다. 주소를 저장하거나 로그에 남기지 않는다.

## `POST /signals`

고객사 관리자가 승인한 신호를 올린다. 한 번에 1~500개, 본문 256KB까지다.

```json
{"signals": [{
  "business_no": "1234567890",
  "item_concept": "육각 볼트",
  "spec": [{"axis": "나사 지름", "value": "8", "unit": "mm"}, {"axis": "재질", "value": "SUS304"}],
  "evidence": "goods_received",
  "base_month": "2026-12"
}]}
```

| 필드 | 뜻 | 검사 |
|---|---|---|
| `business_no` | 공급사 사업자번호 | 숫자(0-9) 10자리. `-`는 지운다 |
| `item_concept` | 표준 품목 개념(용어집 기준) | 1~100자 |
| `spec` | 표준 규격 목록 | `[{axis, value, unit?}]`, 각 1~100자 문자열. `unit`을 안 보내면 `null`로 저장한다. 규격이 없으면 `[]` |
| `evidence` | 근거 유형 | `goods_received`(입고 완료)만 |
| `base_month` | 기준 월 | `YYYY-MM`, 한국 시각으로 이번 달까지 |

- **금지 필드가 하나라도 있으면 요청 전체를 거부한다**(중첩된 곳까지 본다): `customer_name`, `customer_id`, `internal_item_name`, `item_code`, `quantity`, `unit_price`, `due_date`, `transaction_date`, `po_number`. 표에 없는 다른 필드도 거부한다.
- 신호 하나가 틀려도 요청 전체를 거부한다. 빈 목록(`"signals": []`)도 거부한다.

성공은 `202`다. `received`는 이번 요청에서 받은 신호 수다.

```json
{"received": 1}
```

### 저장 위치 (중앙 수집 배치가 읽는다)

- 요청마다 `signals/<customer_ref>/<받은 날 yyyy-mm-dd, KST>/<요청 ID>.json` 하나. 내용은 `{"received_at": "<UTC>", "signals": [...]}`이다.
- 같은 신호가 다시 와도 새 파일로 남긴다. 중복은 배치가 셀 때 없앤다.
- `customer_ref`는 고객사 ID의 가명이다: `HMAC-SHA256(비밀 값 customer-ref-hmac, 고객사 ID)`의 소문자 16진수 64자. 고객사 ID는 S3 경로와 내용에 남기지 않는다. 키를 바꾸면 같은 고객사가 둘로 세어지므로 바꾸지 않는다.

## 확인 필요

- **`POST /consent`(동의·철회 기록):** 본문에 `request_id` 말고 어떤 항목을 넣을지 정해지지 않았다. 정해지면 v11대로 `consent/<request_id>.json`에 한 번만 저장하고, 같은 `request_id`에 내용이 다르면 `409`, 성공은 `202 {"status": "GRANTED"}` 또는 `{"status": "REVOKED"}`로 만든다. 그때까지 이 경로는 `404`다.
- `item_concept`과 `spec`을 용어집에 있는 값만 받을지
- 자모가 나뉜 한글(NFD)로 오면 눈으로는 같아도 다른 신호가 된다. 용어집 값을 그대로 쓰면 문제가 없다. 서버가 맞춰 줄지는 위 항목과 함께 정한다
