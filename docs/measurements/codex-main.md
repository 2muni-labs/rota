# Codex 메인 대체 측정 (M22)

메인 에이전트를 Claude Code에서 Codex로 옮기기 전에(ADR 0049, 이슈 #805), 메인 역할의 각
기능을 Codex가 대신할 수 있는지 잰 기록입니다.

- 측정: 2026-12-06 UTC, codex-cli 0.172.0(그날 selfcheck가 검증한 버전), macOS 15.8.3,
  모델 `gpt-6.2-sol`(`model_reasoning_effort=low`), `--disable plugins`
- 방법: 사용자가 메인 셸에서 측정 스크립트 세 개를 실행(메인 세션은 `codex`를 직접 실행하지
  않음). 매번 임시 디렉터리에 전용 `CODEX_HOME`을 만들고 `auth.json`만 심볼릭 링크로 연결해
  사용자의 `~/.codex`는 쓰지 않음. 대화형 측정은 tmux 세션 하나에서 함
- 기록에 남긴 것: 종료 코드, 최종 메시지, 파일 생성 여부, 훅 입력의 이벤트 이름과 필드 이름,
  tmux 화면의 끝부분, `rate_limits`의 사용률. 토큰, 설정 내용, 개인 경로는 남기지 않음
- 각 항목은 한 번씩 측정했습니다. Codex 버전이 바뀌면 다시 잽니다.

## C-M1 지시 주입

모델에게 지시문 속 표식 문자열을 말하게 하는 방법은 쓸 수 없었습니다. 모델은 AGENTS.md의
표식만 말하고 developer 지시의 표식은 말하지 않았습니다. 그래서 "모든 답의 마지막 줄에
정해진 표식을 쓰라"는 지시를 넣고 실제 답에 표식이 나오는지로 판정했습니다.

| 경로 | 결과 |
| --- | --- |
| 지시 없음(대조) | 표식 없음 |
| `-c developer_instructions="..."` | 표식 있음 |
| `--profile main`, 프로필 파일의 `developer_instructions`에 `config/main.md` 전체(36,012바이트)와 끝에 지시 | 표식 있음 |
| 위 세션을 `exec resume --last`로 프로필 없이 재개 | 표식 있음(주입한 지시가 세션에 남음) |
| `model_instructions_file` | 표식 있음 |
| 하위 에이전트 `agents.<name>.config_file`의 `developer_instructions` | 하위 에이전트 답에 표식 있음 |

프로필 파일은 `$CODEX_HOME/<이름>.config.toml`에 두고 `--profile <이름>`으로 고릅니다.

## C-M2 명령 차단

**훅 신뢰.** `$CODEX_HOME/hooks.json`의 훅과 `config.toml`에 직접 쓴 훅은 신뢰 등록 없이는
경고 없이 건너뛰었습니다(훅 기록 0줄, 명령 7개 모두 실행). `--dangerously-bypass-hook-trust`를
주면 `codex exec`와 대화형 모두에서 실행되었습니다.

**PreToolUse 응답.** 훅 시간 제한 5초로 잰 결과입니다.

| 훅 동작 | 결과 |
| --- | --- |
| `hookSpecificOutput.permissionDecision: "deny"` JSON | 차단, 이유가 모델에 전달됨 |
| 종료 코드 2와 stderr 이유 | 차단 |
| `permissionDecision: "ask"` | 실행됨(허용과 같음) |
| 종료 코드 1 | 실행됨 |
| JSON이 아닌 출력 | 실행됨 |
| 8초 대기(시간 초과) | 실행됨 |

훅이 실패하거나 시간을 넘기면 명령은 실행됩니다(실패 개방).

**훅 입력.** 셸 명령은 `tool_name: "Bash"`, `tool_input.command`로 왔습니다. `apply_patch`
도구는 `tool_name: "apply_patch"`로 왔고 deny로 차단되었습니다. 받은 이벤트는 SessionStart,
UserPromptSubmit, PreToolUse, PostToolUse, Stop이었습니다.

**rota guard.** `rota hook pre-bash || exit 2`를 그대로 PreToolUse 훅으로 쓰자 강제 push,
`gh pr merge`, `~/.rota/secrets` 경로 읽기는 차단되었고, guard가 `ask`를 내는 `rota resume`은
실행되었습니다.

**규칙 파일.** `$CODEX_HOME/rules/default.rules`의 `prefix_rule`입니다.

- `codex execpolicy check`에서 `git push --force origin x`와 `gh pr merge 1`은 `forbidden`,
  `rota resume t`는 `prompt`로 맞았습니다. `git push origin x --force`(옵션이 뒤에 옴),
  `bash -c 'gh pr merge 1'`, `bash -lc 'cd /tmp && gh pr merge 1'`은 어느 규칙에도 맞지
  않았습니다. 앞부분 비교라서 guard의 분석을 대신할 수 없습니다.
- 실제 실행(`approval_policy = "never"`)에서 `forbidden`은 차단되었고, `prompt`는 "승인 요청이
  꺼져 있다"는 이유로 차단되었습니다.

## C-M3 세션 시작·턴 끝·재개

- SessionStart 입력에 `session_id`, `transcript_path`, `source`(`startup` 또는 `resume`)가
  있습니다.
- Stop은 턴이 끝날 때마다 `turn_id`와 함께 한 번 옵니다. 마지막 Stop 뒤에 UserPromptSubmit이
  없으면 세션은 입력을 기다리는 중입니다.
- SessionEnd는 세션을 닫거나 tmux 세션을 없앴을 때 왔습니다.
- `codex resume <session_id> "<프롬프트>"`는 세션을 이어 열고 그 프롬프트를 바로 실행했습니다
  (2초 뒤 Stop). `codex resume --last`도 같은 세션을 열었습니다.
- 대기 중에 Ctrl-C 한 번으로 종료 코드 0으로 끝나고 재개 명령을 출력했습니다. `/quit` 입력은
  앞서 쌓인 입력과 섞여 명령으로 처리되지 않았습니다.

## C-M4 하위 에이전트

`[agents.<name>]`의 `description`과 `config_file`로 정의한 하위 에이전트를 메인이 생성했습니다
(`collab_tool_call` 이벤트). 그 설정 파일의 `sandbox_mode = "read-only"`가 적용되어 하위
에이전트는 파일을 쓰지 못했습니다.

## C-M5 사용량

저노력 호출 약 12회(측정 1부)에 5시간 창 사용률이 4%에서 8%로, 주간 창이 9%에서 10%로
올랐습니다. 메인 세션의 실제 사용량은 병행 운용(M25)에서 잽니다.

## C-M6 tmux 입력

| 입력 방법 | 결과 |
| --- | --- |
| `send-keys -l` 직후 Enter | 제출되지 않고 줄바꿈으로 입력창에 쌓임 |
| `paste-buffer -p`(괄호 붙여넣기) 뒤 0.3초, Enter | 제출 |
| `paste-buffer -p` 뒤 1초, Enter | 제출 |
| `send-keys -l` 뒤 1초, Enter | 제출 |
| 턴 실행 중(`sleep 25` 명령 중) 새 프롬프트 제출 | 같은 `turn_id`로 UserPromptSubmit이 오고, 첫 프롬프트의 답(`D-FIRST`) 없이 새 프롬프트에만 답한 채 시작 8초 만에 턴이 끝남 |

턴 실행 중에 넣은 입력은 대기열에 쌓이지 않고 진행 중인 턴의 방향을 바꿉니다. 메인 패널에
입력을 넣는 장치는 Stop 뒤 입력 대기 중에만 넣어야 합니다.
