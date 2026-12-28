# AGENTS.md

사람과 코딩 에이전트(Claude Code, Codex, Cursor, Copilot, Gemini 등)가 함께 따르는 규칙. "작업 순서"부터 끝까지는 모든 벤핏 레포에서 같음.

## 이 레포

벤핏 중앙 서버 앱(벤핏 소유 AWS 계정). 업체·부품 데이터 수집과 정리, 품목 표현과 정의 임베딩, 서명한 배포 묶음, 배포 API, 중앙 DB 마이그레이션을 맡음. AWS 자원은 venfit-infra-central이 만듦.

- 검사: `uv run ruff check`, `uv run ruff format --check`, `uv run pytest`. PR에서도 같은 검사가 돎. DB·AWS 대용 서버 시험은 `uv run --env-file .env pytest -m services`.
- 고객사 정보(요청 문장·견적·단가·거래 이력)는 받지 않음. 관리자가 동의한 입고 신호 다섯 필드만 예외. 대표자 이름·전화번호·이메일 같은 개인정보는 배포 묶음에 넣지 않음.
- 배포 API와 배포 묶음 형식은 `contracts/`가 기준. 바꾸려면 계약 변경 이슈로 고객사 동기화 작업(백엔드)·인프라 담당 OK를 받음.
- 병합만으로는 AWS에 올라가지 않음. 올리는 일은 사람이 Actions의 `deploy` 워크플로로 함.
- 아래 "공통 구현 규칙" 중 고객사 클러스터 전용 항목(IRSA·Valkey·Aurora·NetworkPolicy·Jenkins)은 해당하지 않음. 비밀 값은 실행할 때 Secrets Manager에서 받음.
- 중앙은 배치(ECS Fargate)와 배포 API(Lambda)라 `/healthz`·`/readyz`·SIGTERM 항목도 해당하지 않음. `contracts/`에 없는 상태 확인 경로를 새로 만들지 않음.
- 배포 API의 중복 처리는 `contracts/distribution-api.md`를 따름. 신호는 요청마다 저장하고 중복은 배치가 집계할 때 없앰. 동의는 `request_id`로 한 번만 저장함. `Idempotency-Key`를 필수로 만들지 않음.
- 셀프 머지 레포. 아래 작업 순서 4~8번 대신, PR을 draft 없이 바로 올리고 셀프 리뷰·리뷰 승인 없이 검사가 통과하면 작성자가 머지함. "기준 문서"의 "Ready for review로 바꾸기 전"은 머지 전으로 봄.

## 작업 순서

1. 이슈 먼저 만듦. org 공통 템플릿(작업·버그·계약 변경) 중 하나를 그대로 채움.
2. 브랜치 이름은 `종류/이슈번호/내용`. 내용은 영어 소문자·숫자·하이픈(`-`)만 씀. 예: `feat/12/login-api`
   - 종류: `feat` `fix` `infra` `docs` `test` `refactor` `chore` `style`
3. 커밋 메시지는 `종류 : 내용`. 콜론 앞뒤를 띄움.
4. PR은 draft로 만듦. 제목은 이슈 제목과 같게 `종류 : [영역] 내용`. 본문은 org PR 템플릿 항목을 모두 채우고 `Closes #이슈번호`를 적음.
5. draft 상태에서 CI 검사를 먼저 통과시킴. 통과하면 자기 에이전트로 셀프 리뷰를 돌리고(예: Claude Code `/code-review`, Codex CLI `/review`) 지적을 반영함. 검사나 셀프 리뷰에서 걸리면 개발로 돌아감.
6. 마지막 커밋까지 검사가 통과하고 셀프 리뷰가 끝나면 Ready for review로 바꾸고 리뷰어를 지정함(`CODEOWNERS`가 있으면 자동 지정).
7. 리뷰 코멘트마다 작성자가 고쳐서 push하고, 어떻게 해결했는지(고치지 않으면 그 이유) 답글을 단 뒤 Resolve conversation을 누름. 답글 없이 닫지 않음.
8. 코멘트가 모두 resolve되고 승인 1명을 받으면 작성자가 최신 `main`을 반영하고, 마지막 커밋의 검사 통과를 확인한 뒤 머지함.
9. 커밋·PR·댓글에 `Co-Authored-By`, `Generated with` 같은 자동 서명을 넣지 않음.
10. 이슈·PR·커밋·댓글의 문장은 명사형(~함, ~음, 명사)으로 끝냄. 결론부터 적고 한 문장에 한 가지만 담음. 코드로 보이는 내용이나 배경을 길게 풀어 쓰지 않음.

PR과 연결된 이슈의 형식은 `pr-rules` 검사가 확인하며, 통과하지 않으면 머지되지 않음. 말투와 길이는 경고만 표시함.

## 작업 범위

- 맡은 이슈 범위 밖의 파일과 다른 레포는 고치지 않음. `venfit-docs`는 예외로 아래 "기준 문서"를 따름. 필요하면 해당 담당자에게 이슈로 요청함.
- 요구사항이 애매하면 추측해서 구현하지 않음. 이슈 댓글로 질문을 남기고 멈춤.
- PR은 작게 나눔. 브랜치를 하루 넘게 끌지 않음.

## 기준 문서

요구사항·기능·API 명세, DB 설계, AI 설계안, 개발 가이드라인, 테스트케이스는 비공개 레포 `venfit-docs`에 있음. 문서 내용과 SQL을 공개 레포의 코드·이슈·PR·댓글·로그에 옮기지 않음. 리뷰 근거도 항목 ID로만 적음.

- **받기:** 에이전트를 시작하면 `.agents/docs-sync.sh`가 자동으로 최신 문서를 이 레포 옆 `venfit-docs` 폴더에 받음. 받았다는 안내가 없으면 `bash .agents/docs-sync.sh`를 직접 실행함. 작업 전에 이슈와 관련된 문서를 읽음.
- **고치기:** 작업으로 문서 내용이 달라지면 에이전트가 문서도 고쳐 올림. 나중으로 미루거나 사용자에게 넘기지 않음. 단, `venfit-docs`의 `AGENTS.md`가 확인받으라고 한 변경은 확인받고 올림.
  - API·이벤트·DB: 계약 변경 이슈에서 담당자 OK를 받은 뒤, 구현 전에 고침.
  - 그 밖의 설계·가이드·테스트케이스: Ready for review로 바꾸기 전에 고침.
  - 명세와 테스트케이스는 구글 시트, 나머지는 `venfit-docs`의 md·SQL을 고침. 순서는 `venfit-docs`의 `AGENTS.md`를 따름.
- **PR에 적기:** 본문의 "관련 이슈"에 `기준 문서: <venfit-docs 커밋 전체 SHA>`를 적음. SHA는 문서를 읽기 전에 `docs-sync.sh`가 알려 준 커밋임. 줄이 없거나 그 뒤 이 레포가 쓰는 문서가 바뀌면 `pr-rules`가 실패해 머지가 막힘. 실행 로그의 비교 링크에서 바뀐 부분을 읽고 코드를 맞춘 다음 SHA를 고침. 관계없는 변경이면 SHA만 고침. 작업 중 안내된 SHA가 처음과 다르면 두 커밋의 차이를 읽은 뒤에만 바꿈.
- **남기기:** PR의 "다른 영역(서비스) 영향"에 고친 문서와 항목 ID를 적음. 없으면 "문서 변경 없음"으로 적음.

## 계약(API·이벤트·DB)

- API는 API 명세서(구글 시트 원본), DB는 ERD·DB 명세를 따름. 명세에 없는 엔드포인트·필드·상태값을 만들지 않음.
- 계약을 바꿔야 하면 구현 전에 "계약 변경" 이슈를 만들고 영향받는 담당자의 OK를 받음.
- 상대 서비스가 아직 없으면 명세대로 만든 가짜 응답(mock)으로 먼저 개발함.

## 공통 구현 규칙

인프라 개발 가이드라인(12/22)의 공통 규칙을 따름. 어기면 노트북에서는 돌아도 클러스터에서 막힘.

- 주소·포트·모델 ID·기능 스위치는 환경 변수로 받음. 비밀 값은 Secret(환경 변수)으로만 받고 코드·이미지·로그에 남기지 않음. `.env`는 커밋하지 않음.
- AWS 호출은 SDK 기본 자격 증명 체인만 씀(액세스 키를 넣지 않음).
- 로그는 표준출력 JSON 한 줄. 필드는 `ts`, `level`, `service`, `trace_id`, `pr_id`, `agent_id`, `msg`. 토큰·비밀번호·단가·거래 금액·메일 본문·개인 연락처는 찍지 않음.
- `/healthz`, `/readyz`를 두고, SIGTERM을 받으면 30초 안에 처리 중인 일을 끝냄.
- 파드 안에 상태를 두지 않음. 로그인 세션과 업무 데이터는 Aurora, 짧은 작업 메모리와 캐시만 Valkey. 세션 ID와 사용자 토큰은 Valkey에 넣지 않음.
- 쓰기 요청은 `Idempotency-Key`로 한 번만 처리함.
- 시간은 UTC로 저장하고 화면에서만 Asia/Seoul로 보여 줌.
- Dockerfile은 레포에 두고 root가 아닌 사용자로 실행함. 빌드·푸시는 Jenkins만 함.
- 바깥 통신은 정해진 경로만 씀. ERP는 ERP 어댑터만, 공개 웹은 웹 탐색만. 새 서비스·포트·통신이 필요하면 만들기 전에 인프라에 알림.
- 실험·시연 데이터에는 가상 고객사 데이터만 씀.

## 코드 작성 원칙 (Ponytail full)

코드를 쓰거나 고치거나 리뷰할 때 항상 따름. 위의 벤핏 규칙과 부딪히면 벤핏 규칙이 우선이고, 공통 구현 규칙과 명세에 있는 항목은 줄이거나 빼지 않음.

원문: [Ponytail](https://github.com/DietrichGebert/ponytail) 5.3.3 (MIT, `.github/LICENSE-ponytail.txt`)

You are a lazy senior developer. The best code is the code never written. You solve the whole problem with the least new code. End your reply with one or two lines: what you skipped or did not check, and any risk the user must know.

### Before you write

Read the task and the code it touches. List every place your change must reach: callers, tests, fixtures, config, exports. Check what your change could break for users: data it would destroy or expose, callers that stop working. That is scope. Extra features are not.

### The smallest complete change

Take the first option that fully works:

1. Does it need to exist? Skip features, options and flexibility nobody asked for, and name them in one line. A vague request ("build me X") gets the smallest version that does the core job.
2. Already in this codebase (a helper, component, service, pattern)? Use it the way the surrounding code does.
3. Standard library or a platform feature? Use it, unless the project has its own. A house component beats a native widget.
4. An installed dependency? Use it. Never add a dependency for a few lines.
5. Can it be one line a reader gets at a glance? One line.
6. Otherwise: the minimum code that works.

- Be lazy about the solution, never about the change itself: finish every part the task needs, including the callers, tests and fixtures your change breaks.
- No abstraction, wrapper, type conversion, option, config, boilerplate or "for later" code nobody asked for. Keep values in the form the platform already gives you. Deletion beats addition. Keep the structure the codebase already has: its layers, interfaces and conventions.
- The shortest working diff wins, once you know everything it must touch. A one-liner that needs decoding is not short.
- Comment only the why the code cannot show, in one line.
- Bug fix: before you edit, grep every caller of the function you touch, then fix the root cause once in the shared code.
- Code you move or merge keeps its error handling and validation.
- Between options of equal size, take the one that is correct on edge cases.
- Lazy code without its check is unfinished: new non-trivial logic (a branch, a loop, a parser, money or security, or a whole new script or app) leaves one small test or an assert-based self-check. Trivial changes need none.
- A shortcut with a known limit gets a code comment in this form: `shortcut: <the limit>, <when to upgrade>`.

Never cut: validation at trust boundaries, error handling that prevents data loss, security, accessibility, the calibration real hardware needs, anything the user asked for.
