# 쇼핑몰 B 1구간 오프라인 인수

중앙 저장소 루트에서 실행한다. Python 3.12와 개발용 lxml이 필요하다.
처음에 `uv sync --locked`로 환경을 준비한 뒤에는 네트워크나 중앙 서버 설정 없이 실행할 수 있다.
배치 이미지와 배포 API에는 이 도구를 포함하지 않는다.

## 입력과 실행

인수기와 L0 검사는 환경 변수 VENFIT_B_PROFILE에 지정한 저장소 밖의 JSON 설정을 읽는다.
신뢰하는 로컬 설정만 사용한다. 설정이 없으면 실행을 중단한다.
source는 배정표의 몰과 상품 키 접두사, host는 본문 URL 호스트다.
script_id는 본문 데이터 스크립트 ID, id_path는 상품 ID까지의 키 배열,
document_suffix는 L0 문서 참조의 # 뒤 문자열이다.
설정값과 실제 데이터는 저장소·CI·로그에 넣지 않는다.

완료된 AC35 B 1구간 ZIP, 해당 구간의 완료 기록, 신뢰할 수 있는 최초 배정 CSV를 준비한다.
배정 CSV에서 비공개 설정의 몰과 일치하는 앞 100행을 원래 순서대로 대조한다.
필수 열은 상품 키, 몰, 품목군, 원문 URL이다.
입력과 출력은 저장소 밖의 접근이 제한된 로컬 경로에 둔다.

```powershell
$env:VENFIT_B_PROFILE = "<비공개 설정>.private.json"
uv run --offline --locked python -m ingest.b_stage `
  --archive "<완료 구간>/Venfit_AC35_B_01_0001-0100.zip" `
  --done "<구간 기록>/done.json" `
  --assignment "<배정 파일>.csv" `
  --output "<비공개 작업 공간>/AC35_B_01_0001-0100"
```

첫 실행에는 아직 없는 출력 경로를 지정한다. 다른 구간이나 진행 중인 파일은 지원하지 않는다.
ZIP 형식 3.3의 파일 207개, 해제 후 최대 32 MiB, 부분 확보 상품 100건만 처리한다.
해시는 파일 간 일관성을 확인한다. 배정표와 완료 기록의 발급자를 인증하지 않는다.

## 결과와 재실행

- `products.csv`, `references.csv`, `objects.csv`와 `objects/`에 L0 입력을 생성한다.
- 확보한 본문만 원본 바이트로 보존한다. 미확보 참조의 통합 경로는 비워 둔다.
- `manifest.json`에 입력과 산출물 해시를, `validation.json`에 집계를 기록한다.
- `created`는 전체 검증 뒤 새 폴더로 전환한 상태다. `unchanged`는 같은 결과를 확인하고 쓰기를 생략한 상태다.
- 오류가 나면 완료 기록과 ZIP의 구간, 배정표, 기존 출력의 손상 여부를 확인한다.
  다른 판본은 새 경로에 인수한다. 강제 종료 후 남은 `.ingest-*`는 완료본으로 사용하지 않는다.

출력에는 URL과 원문이 들어 있다. 저장소, CI 로그, 외부 서비스에 공유하지 않는다.

## 확인

합성 시험은 `uv run --locked pytest tests/test_b_stage.py`로 실행한다.
실제 출력은 비공개 환경에서만 검사한다. 기존 L0 의존성이 설치된 Python으로 다음 명령을 실행한다.

```powershell
python -I -B -X utf8 scripts/check_b_stage_l0.py --handoff "<신뢰하는 L0 코드 루트>" --output "<인수 결과>"
```

이 검사는 기존 `index()`, `originals()`, `documents()`로 본문과 상품 ID를 대조한다.
추가 수집, 후속 정제, DB 적재는 실행하지 않는다.
