# Venfit 쇼핑몰 파이프라인 · 로컬 설치 검증본

이 폴더는 독립 실행용이다. 중앙 서버가 자동 실행하지 않는다. 규격 추출 개선과 신규 업체 매핑, v6.0 적재기 전환은 후속 작업이다.

## 신규 설치

Windows PowerShell에서 data-pipeline으로 이동한다. Python 3.12, Node 26과 npm을 사용했다. 의존성 설치에 패키지 저장소 접근이 필요하다. 검증에는 실제 회사 자료, 외부 API 키, 별도 DB 서버가 필요 없다.

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd ci --ignore-scripts --no-audit --no-fund
.\.venv\Scripts\python.exe -B -X utf8 check_offline.py
~~~

uv 환경에서는 uv venv --python 3.12 후 uv pip install -r requirements.txt로 대체할 수 있다. .venv는 작업 폴더 밖에 두어도 된다. check_offline.py는 프로젝트 루트, 파이프라인, 수집기와 intake를 별도 프로세스로 시험한다. 기본 프로필의 skipped는 과거 데이터가 필요한 항목이다. 실패는 즉시 중단한다.

## 수집기

collectors/A, B, C, D는 각각 A42, B392, C351, Extra38 D Lite의 Python 코어와 배포 설정이다. 오프라인 검사는 이 판본의 코드와 설정 해시를 대조한다. 이력과 외부 리소스 허용 목록은 공개본에 포함하지 않는다. public11.json과 wiki_png.json은 비어 있으므로 추가 리소스 접근은 기본 차단된다. 기존 운영 배포본과 혼용하지 않는다. 실수집을 위해서는 승인된 입력 및 허용 목록과 함께 별도 배포본을 구성하고 무결성을 재검증해야 한다. 각 담당의 requirements.txt가 같아 통합 설치에서 A 파일을 한 번 참조한다. 수집기의 HTML·첨부 처리, 차단·속도 제어, 재개 및 무결성 코드는 원본 그대로다. 설치 시험은 8개 몰별 가상 URL의 정상·오류 처리 및 CLI 로딩까지만 수행한다.

- 원격 수집은 자동으로 실행하지 않는다. 담당자별 실제 배정표, 이전 진행 기록, 잠금, seed, 선정 원자료와 배포용 외부 런처는 포함하지 않는다. 승인된 배정 및 이력 파일이 없으면 실수집을 시작하지 않는다. release 파일의 입력 해시 검사와 중복 방지 장치를 우회하지 않는다.
- 8개 몰 URL 식별과 L1 매핑은 구분한다. buyKOREA의 전용 L1 매핑은 이 기준본에 없다. 기존 7개 L1 샘플로 파싱·패킷 생성·메모리 SQLite 왕복을 확인한다. 별도 intake는 코머신 B 구간용이다.
- mappings/komachine_role_reviews.json 기본값은 빈 객체다. 검토되지 않은 제조사 연결을 만들지 않는다. 기존 특정 상품 판정을 재현하려면 별도 승인한 검토 데이터가 필요하다.

## 검증 범위

python -m pipeline.offline은 합성 문서에서 파싱과 패킷 생성을 수행한다. tests/test_l4_pipeline.py는 합성 상품과 보류 관계를 이용해 규격 귀속을 검증한다. npm test는 정밀도 오류와 PGlite 메모리 조회를 검증한다. 이 시험은 실제 v6.0 적재나 기존 유료 파이프라인 전체 실행을 보증하지 않는다.

이전 판본 재현은 별도의 데이터가 있는 격리 환경에서만 한다. 환경변수 VENFIT_ARCHIVE_TESTS=1을 지정한 뒤 python -m unittest discover -s tests로 실행한다. 필요한 이전 버전 파일이 없으면 실패한다. Node의 과거 DDL 시험은 npm run test:legacy로 보존했다. 원래의 --pilot20 --dry-run도 과거 검증 결과가 필요하다. 과거 스키마나 운영 자료를 이 폴더에 커밋하지 않는다.
