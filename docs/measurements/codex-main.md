# Codex 메인 대체 측정 (M22, ADR 0060 1단계)

메인 에이전트를 Claude Code에서 Codex로 옮기기 전에(ADR 0049, ADR 0060), 메인 역할의 각
기능을 Codex가 대신할 수 있는지 잰 기록입니다. 최신 측정이 위에 있습니다.

## 2026-12-20 재측정 (ADR 0060 1단계)

- 측정: 2026-12-20 UTC, codex-cli 0.178.0(npm 배포본, 레지스트리 무결성 값 확인, 출시 후 3일이
  지난 최신), macOS 15.8.3, 모델 `gpt-6.3-astra`(모델 목록의 기본), `model_reasoning_effort=low`,
  `--disable plugins`
- 방법: Claude 메인이 guard 측정 예외(`CODEX_HOME=~/.rota/codex-measure/<이름> codex …`, #999)로
  직접 실행. 측정 홈마다 `auth.json`만 심볼릭 링크로 연결했고, 로그인은 사용자가 측정 홈에서
  직접 함. 사용자의 `~/.codex`는 쓰지 않음. 다음 셋은 사용자가 측정 스크립트로 실행:
  rota guard를 훅으로 건 실행, 레인 B 프로필(`sandbox-exec`), 대화형 tmux 세션 시작
- 사용량은 ChatGPT Plus 한도 기준입니다(`rate_limits.plan_type = "plus"`).
- 측정이 끝난 뒤 측정 홈, 인증 파일, 받은 Codex를 모두 지웠습니다.

### C-M1 지시 주입 (0.172.0과 같음)

| 경로 | 결과 |
| --- | --- |
| 지시 없음(대조) | 표식 없음 |
| `-c developer_instructions="..."` | 표식 있음 |
| `--profile main`, 프로필 파일에 `config/main.md`, `CLAUDE.md`, `AGENTS.md`를 이어 붙이고 끝에 지시(파일 52,439바이트) | 표식 있음 |
| 위 세션을 `exec resume <session_id>`로 프로필 없이 재개 | 표식 있음 |
| `model_instructions_file` | 표식 있음 |
| 하위 에이전트 `config_file`의 `developer_instructions` | 하위 에이전트 답에 표식 있음 |

- 달라진 점: `exec resume --last`는 현재 디렉터리에서 시작한 세션만 고릅니다. 다른 디렉터리에서
  실행하면 새 세션을 엽니다. 재개는 세션 id로 합니다.

### C-M2 명령 차단 (0.172.0과 같음)

- 신뢰 등록 없는 `$CODEX_HOME/hooks.json`의 훅은 건너뜁니다. `--dangerously-bypass-hook-trust`로
  실행됩니다.
- PreToolUse 응답(시간 제한 5초):

| 훅 동작 | 결과 |
| --- | --- |
| `permissionDecision: "deny"` JSON | 차단 |
| 종료 코드 2와 stderr 이유 | 차단 |
| `permissionDecision: "ask"` | 실행됨 |
| 종료 코드 1 | 실행됨 |
| JSON이 아닌 출력 | 실행됨 |
| 8초 대기(시간 초과) | 실행됨 |

- 훅 입력: PreToolUse는 `cwd`, `hook_event_name`, `model`, `permission_mode`, `session_id`,
  `tool_input`(`command`), `tool_name`(`Bash`), `tool_use_id`, `transcript_path`, `turn_id`.
  PostToolUse는 여기에 `tool_response`. Stop은 `last_assistant_message`, `stop_hook_active`,
  `turn_id`. SessionStart는 `source`(`startup`). SessionEnd는 `reason`.
- `rota hook pre-bash || exit 2`를 PreToolUse 훅으로 쓰자 강제 push, `~/.rota/secrets` 경로 읽기,
  `rota resume`이 모두 차단되었고 `echo`만 실행되었습니다. 0.172.0에서는 `rota resume`이
  실행되었습니다. 원인은 확인하지 못했습니다. 3단계에서 Codex 훅 경로의 `ask` 처리를 정할 때
  다시 확인합니다.
- 규칙 파일(`codex execpolicy check`): `git push --force origin x`, `gh pr merge 1`은
  `forbidden`, `rota resume t`는 `prompt`. `git push origin x --force`, `bash -c 'gh pr merge 1'`,
  `bash -lc 'cd /tmp && gh pr merge 1'`은 규칙에 맞지 않습니다. 실제 실행(`approval_policy = "never"`)
  에서 `forbidden`은 차단, `prompt`는 "AskForApproval is set to Never"로 차단됩니다.

### C-M3 세션 시작·턴 끝·종료

- 대화형으로 처음 열면 폴더 신뢰 화면이 나옵니다. 신뢰는 `$CODEX_HOME/config.toml`에 저장됩니다.
- SessionStart(`startup`)는 첫 프롬프트와 함께 옵니다. 턴마다 UserPromptSubmit 뒤에 Stop이
  한 번 옵니다.
- 대기 중 Ctrl-C 한 번으로 끝나고 SessionEnd가 옵니다.
- 대화형 `codex resume <session_id> "<프롬프트>"`는 다시 재지 않았습니다(`exec resume`으로 대신
  잼). 4단계 전에 잽니다.

### C-M4 하위 에이전트 (0.172.0과 같음)

`[agents.<name>]`의 `description`과 `config_file`로 정의한 하위 에이전트를 메인이 생성했습니다
(`collab_tool_call` 이벤트). 설정 파일의 `sandbox_mode = "read-only"`가 적용되어 하위 에이전트는
파일을 쓰지 못했습니다.

### C-M5 사용량 (ChatGPT Plus 한도 기준)

세션 26개(저노력 `exec` 약 30회, 대화형 1세션 8턴, 레인 B 2회)에 5시간 창 사용률이 1%에서 8%로,
주간 창이 0%에서 1%로 올랐습니다. 메인 세션의 실제 사용량은 4단계에서 잽니다.

### C-M6 입력

| 입력 방법 | 결과 |
| --- | --- |
| `send-keys -l` 직후 Enter | 제출 (0.172.0에서는 줄바꿈으로 쌓였음) |
| `paste-buffer -p` 뒤 0.3초, Enter | 제출 |
| `send-keys -l` 뒤 1초, Enter | 제출 |
| 턴 실행 중(`sleep 25`) 새 프롬프트 제출 | 진행 중인 턴의 방향을 바꿈. 첫 프롬프트의 답 없이 새 프롬프트에만 답하고 11초에 끝남 |
| `codex queue --thread <id> --message <text>`, 입력 대기 중 | 곧바로 새 턴으로 실행 |
| `codex queue`, 턴 실행 중 | 진행 중인 턴을 끝까지 마친 뒤 다음 턴으로 실행 |
| `codex queue` 뒤 `exec resume <id>` | 쌓인 메시지가 다음 턴에 반영 |
| `codex queue --resume`, 데몬 없음 | 경고를 내고 종료 코드 0 |

`codex queue`(0.178.0에 있음)는 입력 대기를 판정하지 않고도 턴을 끊지 않습니다. ADR 0060의 K8
대체는 tmux 입력 대신 이것으로 합니다.

### 읽기 전용 리뷰 실행 (`codex exec`)

| 경우 | 종료 코드 | `-o` 파일 |
| --- | --- | --- |
| 성공 | 0 | 최종 메시지 |
| `--output-schema schemas/review.json` | 1 (HTTP 400 `invalid_json_schema`: strict에서 `if` 불가) | 0바이트 |
| 단순 strict 스키마(객체, 추가 속성 없음, 모두 필수, enum) | 0 | 스키마대로 |
| 없는 모델 | 1 ("not supported when using Codex with a ChatGPT account") | 0바이트 |
| 없는 `-C` 디렉터리 | 1 | 없음 |
| `exec review --commit <sha>` | 0 | 리뷰 본문(우선도 표시 포함) |

실패해도 0바이트 `-o` 파일이 생기므로(0.160.0에서는 없었음), 성공은 종료 코드 0과 `-o` 내용 검사로
판정합니다. `--output-schema`는 `exec review`에서 쓸 수 없습니다.

### B4 Codex 쪽 클라우드 예약 실행

CLI에는 Codex Cloud에서 세션을 여는 `--cloud`, `--env`와 기능 플래그 `in_app_local_automation`만
있고, 예약이나 트리거 명령은 없습니다. CLI로는 확인되지 않습니다.

### 모델 목록 (ChatGPT Plus)

표시되는 모델: `gpt-6.3-astra`(기본), `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6.1-sol`,
`gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-luna`.

## 2026-12-06 측정 (0.172.0)

- 측정: 2026-12-06 UTC, codex-cli 0.172.0(그날 selfcheck가 검증한 버전), macOS 15.8.3,
  모델 `gpt-6.2-sol`(`model_reasoning_effort=low`), `--disable plugins`
- 방법: 사용자가 메인 셸에서 측정 스크립트 세 개를 실행(메인 세션은 `codex`를 직접 실행하지
  않음). 매번 임시 디렉터리에 전용 `CODEX_HOME`을 만들고 `auth.json`만 심볼릭 링크로 연결해
  사용자의 `~/.codex`는 쓰지 않음. 대화형 측정은 tmux 세션 하나에서 함
- 기록에 남긴 것: 종료 코드, 최종 메시지, 파일 생성 여부, 훅 입력의 이벤트 이름과 필드 이름,
  tmux 화면의 끝부분, `rate_limits`의 사용률. 토큰, 설정 내용, 개인 경로는 남기지 않음
- 각 항목은 한 번씩 측정했습니다. Codex 버전이 바뀌면 다시 잽니다.

### C-M1 지시 주입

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

### C-M2 명령 차단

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

### C-M3 세션 시작·턴 끝·재개

- SessionStart 입력에 `session_id`, `transcript_path`, `source`(`startup` 또는 `resume`)가
  있습니다.
- Stop은 턴이 끝날 때마다 `turn_id`와 함께 한 번 옵니다. 마지막 Stop 뒤에 UserPromptSubmit이
  없으면 세션은 입력을 기다리는 중입니다.
- SessionEnd는 세션을 닫거나 tmux 세션을 없앴을 때 왔습니다.
- `codex resume <session_id> "<프롬프트>"`는 세션을 이어 열고 그 프롬프트를 바로 실행했습니다
  (2초 뒤 Stop). `codex resume --last`도 같은 세션을 열었습니다.
- 대기 중에 Ctrl-C 한 번으로 종료 코드 0으로 끝나고 재개 명령을 출력했습니다. `/quit` 입력은
  앞서 쌓인 입력과 섞여 명령으로 처리되지 않았습니다.

### C-M4 하위 에이전트

`[agents.<name>]`의 `description`과 `config_file`로 정의한 하위 에이전트를 메인이 생성했습니다
(`collab_tool_call` 이벤트). 그 설정 파일의 `sandbox_mode = "read-only"`가 적용되어 하위
에이전트는 파일을 쓰지 못했습니다.

### C-M5 사용량

저노력 호출 약 12회(측정 1부)에 5시간 창 사용률이 4%에서 8%로, 주간 창이 9%에서 10%로
올랐습니다. 메인 세션의 실제 사용량은 병행 운용(M25)에서 잽니다.

### C-M6 tmux 입력

| 입력 방법 | 결과 |
| --- | --- |
| `send-keys -l` 직후 Enter | 제출되지 않고 줄바꿈으로 입력창에 쌓임 |
| `paste-buffer -p`(괄호 붙여넣기) 뒤 0.3초, Enter | 제출 |
| `paste-buffer -p` 뒤 1초, Enter | 제출 |
| `send-keys -l` 뒤 1초, Enter | 제출 |
| 턴 실행 중(`sleep 25` 명령 중) 새 프롬프트 제출 | 같은 `turn_id`로 UserPromptSubmit이 오고, 첫 프롬프트의 답(`D-FIRST`) 없이 새 프롬프트에만 답한 채 시작 8초 만에 턴이 끝남 |

턴 실행 중에 넣은 입력은 대기열에 쌓이지 않고 진행 중인 턴의 방향을 바꿉니다. 메인 패널에
입력을 넣는 장치는 Stop 뒤 입력 대기 중에만 넣어야 합니다.
