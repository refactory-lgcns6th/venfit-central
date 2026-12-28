#!/bin/bash
# 에이전트가 시작할 때 비공개 문서 레포 venfit-docs를 최신으로 받는다. 출력은 에이전트가 읽는다. 실패해도 작업은 막지 않는다.
repo=$(cd "$(dirname "$0")/.." && pwd)
# 로그인이나 호스트 키를 묻는 창에서 멈추지 않게 한다.
export GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=false
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-$(git -C "$repo" config core.sshCommand || echo ssh)} -o BatchMode=yes"
# worktree에서도 원래 레포 옆의 같은 폴더를 쓴다.
docs=$(dirname "$(dirname "$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)")")/venfit-docs
old=$(git -C "$docs" rev-parse HEAD 2>/dev/null)

sync() {
  if [ ! -d "$docs/.git" ]; then
    # 이 레포와 같은 방식(HTTPS나 SSH)으로 받는다.
    git clone -q "$(git -C "$repo" remote get-url origin | sed 's#/[^/]*$#/venfit-docs.git#')" "$docs" || return 1
  fi
  [ "$(git -C "$docs" branch --show-current)" = main ] &&
    git -C "$docs" fetch -q origin main &&
    git -C "$docs" merge -q --ff-only origin/main &&
    [ "$(git -C "$docs" rev-parse HEAD)" = "$(git -C "$docs" rev-parse origin/main)" ]
}

# 여러 에이전트가 동시에 시작하면 잠금이 겹치므로 한 번 더 시도한다.
if ! { sync || { sleep 3; sync; }; } >/dev/null 2>&1; then
  echo "기준 문서를 최신으로 받지 못함($docs). 옛 문서일 수 있음. 사용자에게 알리고 GitHub 로그인, 그 폴더의 브랜치가 main인지, 올리지 않은 커밋이나 수정이 있는지 확인한 뒤 bash .agents/docs-sync.sh를 다시 실행함."
  exit 0
fi
new=$(git -C "$docs" rev-parse HEAD)
echo "기준 문서를 최신으로 받음. 폴더: $docs, 커밋: $new"
if [ -n "$old" ] && [ "$old" != "$new" ]; then
  echo "지난번 뒤에 바뀐 문서:"
  git -C "$docs" -c core.quotepath=off diff --name-only "$old" "$new" | head -20
fi
echo "작업 전에 관련 문서를 읽음. 작업으로 문서 내용이 달라지면 AGENTS.md의 '기준 문서'대로 구글 시트나 md도 고침."
