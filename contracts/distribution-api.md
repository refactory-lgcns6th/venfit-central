# 배포 API 명세 — 초안 v0

> 상태: **초안.** 지금 정해진 동작(venfit-infra-central README "배포 API 경로")을 그대로 적었다. 데이터 담당·백엔드와 확정하면 `v1`로 올린다.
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
| `404` | `not found` | 없는 경로나 메서드 | 아니요 |
| `413` | `too large` | 본문이 256KB를 넘는다 | 나눠서 보낸다 |
| `5xx` | (형식 없음) | 서버 문제 | 예. 같은 신호는 한 번만 저장된다 |

## `GET /manifest`

최신 묶음 목록(`manifest.json`)을 받을 S3 서명 URL을 준다. 목록의 형식과 확인 순서는 [bundle-manifest.md](bundle-manifest.md)에 있다.

```json
{"manifest_url": "https://<버킷>.s3.ap-northeast-2.amazonaws.com/manifest.json?...", "expires_in": 300}
```

- `expires_in`은 초다. 지나면 `GET /manifest`를 다시 부른다. 주소를 저장하거나 로그에 남기지 않는다.
- 첫 묶음이 나오기 전에도 `200`이다. 이때는 받은 주소가 S3에서 `404`를 준다.

## `POST /signals`

고객사 관리자가 승인한 신호를 올린다. 한 번에 1~500개, 본문 256KB까지다.

```json
{"signals": [{
  "business_no": "1234567890",
  "item_concept": "육각 볼트",
  "spec": {"axis": "나사 지름", "value": "M8"},
  "evidence": "goods_received",
  "base_month": "2026-12",
  "signal_id": "06e518abcf8a3d97efe4fa8fd3455a56832a4e27097332ba7d944ccf1d5652e2"
}]}
```

| 필드 | 뜻 | 검사 |
|---|---|---|
| `business_no` | 공급사 사업자번호 | 숫자(0-9) 10자리. `-`는 지운다 |
| `item_concept` | 표준 품목 개념(용어집 기준) | 1~100자 |
| `spec.axis`, `spec.value` | 표준 규격 축과 값 | 각 1~100자 |
| `evidence` | 근거 유형 | `goods_received`(입고 완료)만 |
| `base_month` | 기준 월 | `YYYY-MM`, 한국 시각으로 이번 달까지 |
| `signal_id` | 신호 ID | 안 보내도 된다. 보내면 아래 계산과 같아야 한다 |

- **금지 필드가 하나라도 있으면 요청 전체를 거부한다**(중첩된 곳까지 본다): `customer_name`, `customer_id`, `internal_item_name`, `item_code`, `quantity`, `unit_price`, `due_date`, `transaction_date`, `po_number`. 표에 없는 다른 필드도 거부한다.
- 신호 하나가 틀려도 요청 전체를 거부한다.

성공은 `202`다.

```json
{"accepted": 2, "stored": 1, "duplicates": 1, "id": "<요청 해시>"}
```

| 필드 | 뜻 |
|---|---|
| `accepted` | 받은 신호 수. 한 요청 안의 같은 신호는 하나로 센다 |
| `stored` | 이번에 새로 저장한 수 |
| `duplicates` | 이 고객사가 전에 이미 보낸 수 |
| `id` | 신호 ID를 정렬해 이은 문자열의 sha256. 문의할 때 쓴다 |

### 신호 ID 계산

1. 글자 값의 앞뒤 공백과 사업자번호의 `-`를 지운다.
2. 다섯 필드를 키 이름순 JSON으로 적는다(`spec` 안도). 구분자는 `, `와 `: `(뒤에 공백 하나)이고, 한글은 `\u`로 바꾸지 않는다.
3. 그 문자열의 UTF-8 바이트를 sha256으로 계산해 소문자 16진수 64자로 적는다.

위 예시의 2번 결과(이 문자열로 구현을 확인한다):

```
{"base_month": "2026-12", "business_no": "1234567890", "evidence": "goods_received", "item_concept": "육각 볼트", "spec": {"axis": "나사 지름", "value": "M8"}}
```

JSON 라이브러리마다 공백이 달라 어긋나기 쉽다. 자신 없으면 `signal_id`를 빼고 보낸다. 중복은 똑같이 걸러진다.

### 저장 위치 (중앙 수집 배치가 읽는다)

- 신호: `signals/<고객사ID>/<받은 날, KST>/<신호 ID>.json`. 내용은 다섯 필드, `signal_id`, `received_at`(UTC)이다.
- 표식: `signals/_ids/<고객사ID>/<신호 ID>`. 다른 날 다시 온 같은 신호를 막는다. 배치는 건너뛴다.

## 확인 필요

- **Parquet 파일을 받는 방법:** 지금은 `manifest.json` 주소만 준다. 안은 [bundle-manifest.md](bundle-manifest.md) "확인 필요"에 있다.
- `item_concept`과 `spec`을 용어집에 있는 값만 받을지
- 자모가 나뉜 한글(NFD)로 오면 눈으로는 같아도 다른 신호가 된다. 용어집 값을 그대로 쓰면 문제가 없다. 서버가 맞춰 줄지는 위 항목과 함께 정한다
