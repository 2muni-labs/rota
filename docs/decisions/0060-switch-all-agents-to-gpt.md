# 0060. rota의 모든 에이전트를 GPT(Codex)로 옮김

- 상태: 결정됨
- 날짜: 2026-12-20
- 관련 문서: 요건 정의(역할, 레인), 기술 설계(레인, 5.6 메인, 4.13 selfcheck, 리뷰), 실행 설계(레인, 메인 세션, 훅, 서비스), 보안 설계(Codex 프로필과 프록시, 메인 신뢰 경계), 화면 설계(에이전트 세션 로그), `config/main.md`, `config/settings.json`, `config/agents/`, `config/pins.toml`, `CLAUDE.md`, `templates/task.md`, `docs/daily/plan-report.md`, `docs/measurements/codex-main.md`, `docs/measurements/codex-sandbox.md`, ADR 0012, 0016, 0018, 0020, 0022, 0028, 0029, 0032, 0034, 0040, 0041, 0046, 0047, 0049, 0050, 0052

> 사실 가운데 "미확인"으로 표시한 것은 측정 단계(1단계)에서 잽니다.

## 맥락

ADR 0052(2026-12-08)는 GPT 사용을 멈추고 메인, 구현, 탐색, 리뷰를 모두 Claude로 통일했습니다. 그에 따라 v0.34.0에서 다음을 지웠습니다(#871~#881).

- 구현 레인 B(`codex exec`)와 Codex 샌드박스 프로필, 허용 목록 프록시(ADR 0016, 0018, 0028)
- `rota explore`와 답 형식(ADR 0029, 0040), `rota review --by codex`
- Codex 메인 실행 경로: 전용 `CODEX_HOME`, 훅·규칙 주입, `rota bg`와 통지 대기열, `[main] agent`(ADR 0049, 0050)
- Codex selfcheck와 `rota versions`·`doctor`·최신 버전 확인의 Codex 항목, `~/.rota/bin/codex`

2026-12-19 사용자가 rota의 에이전트 전체를 GPT로 옮기는 계획을 요청했고, 2026-12-20 이 ADR의 권장안(D1~D8)을 승인했습니다. 이 ADR은 ADR 0052를 되돌립니다(Dots 접수 중지는 유지). ADR 0049·0050의 Codex 메인 설계는 2026-12-06에 codex-cli 0.172.0으로 측정하고 v0.33.0에서 구현했던 것이라 출발점으로 씁니다. 다만 지금 Codex 버전에서 다시 재야 합니다.

지금 Claude에만 있는 것은 다음과 같습니다.

| # | Claude 의존 | 지금 하는 일 |
| --- | --- | --- |
| K1 | 메인 세션(Claude Code, `rota open`) | 설계, 지시서·테스트 작성, 배분, 판정, PR |
| K2 | 훅과 deny 규칙(`config/settings.json`, guard) | 레인 우회, 강제 push, 머지, 비밀 경로 차단. `ask`로 `rota resume`·`kill` 확인 |
| K3 | 하위 에이전트 `rota-explorer`, `rota-reviewer` | 읽기 전용 탐색, 구현 리뷰(`rota review save`) |
| K4 | 구현 레인 C(`claude -p`), D(대화형) | 구현 |
| K5 | 클라우드 예약 작업: 가벼운 리뷰, 깊은 리뷰, 사용자 승인 머지 | 라벨로 시작, 판정 댓글, 승인, 머지(ADR 0020, 0022). 판정 신뢰 규칙은 `performed_via_github_app`가 null 또는 `claude`(ADR 0041) |
| K6 | 세션 예약 작업(CronCreate) | 매일 08:57 KST 일일 보고와 계획(ADR 0046) |
| K7 | Claude Docs | 일일 보고 문서(ADR 0047, `docs/daily/plan-report.md`) |
| K8 | 백그라운드 명령 완료 통지 | `rota run`, `rota wait` 등이 끝나면 메인 턴이 이어짐 |
| K9 | 입력 대기 감지(`idle_prompt`)와 자동 재개 | `rota.resume`, `rota handoff done`(ADR 0033, 0034) |
| K10 | `--remote-control` | claude.ai에서 메인 세션 보기 |
| K11 | 자동 메모리 | `~/.claude/projects/…/memory` → `R/memory/` 심볼릭 링크(12-07부터, 이미 런타임에 있음) |
| K12 | selfcheck·versions·pins의 Claude 항목, 모델 별칭 확인(ADR 0032) | 버전 추종과 안전 전제 재측정 |
| K13 | `scripts/guard_regress.py`, `scripts/usage_baseline.py` | Claude 전사본에서 guard 오탐, 사용량 기준 |
| K14 | 작업공간(M20·M21)의 에이전트 화면 | W-M9 화면 시드는 Claude Code TUI로 측정, roadmap-36 세션 로그 파서는 Claude 로그 기준 |
| K15 | Claude GitHub App(`claude`), Claude 유료 플랜 | K5의 실행 주체와 판정 댓글 경로 |

## 선택지

**A. 전환 범위**

1. 전부 옮김: K1~K15를 Codex 또는 로컬 장치로 대체하고, 끝나면 Claude 의존을 0으로 만듦.
2. 워커만 옮김: 구현·탐색·리뷰(K3, K4)만 Codex로, 메인과 예약 작업은 Claude 유지. ADR 0049 이전 구성에 가깝습니다.
3. 병행 유지: 두 계열을 설정으로 고르게 두고 기본만 Codex로.

**B. 예약 리뷰·머지(K5)의 대체**

1. 로컬 서비스 `rota.verify`(launchd)가 라벨을 감지하고 Codex로 리뷰해 판정 댓글, 승인, 머지를 함. 승인과 머지에는 사용자 계정 토큰이 필요합니다. 12-08에 검토한 격리 방식(로그인 계정은 개인 PAT, 서비스 계정은 App 봇)을 다시 씁니다.
2. GitHub Actions + OpenAI API. 워크플로는 사용자만 바꿀 수 있고(봇에 `workflows` 권한 없음), API 종량 결제와 승인 주체(자기 PR 승인 불가) 문제가 있습니다.
3. 모든 PR을 사용자가 직접 머지(ADR 0049 D1의 대비책). 무인 머지가 없어집니다.
4. Codex 쪽의 클라우드 예약 실행 기능. 존재와 권한 모델은 **미확인**입니다.

**C. 일일 보고(K6, K7)의 대체**

1. launchd `rota.daily`가 08:57 KST에 메인 패널에 일일 보고 프롬프트를 넣고, 보고서는 `R/reports/<날짜>.md`(마크다운)에 씀. v0.33.0에 구현했던 방식입니다. 휴대폰 알림은 ADR 0051로 폐지됐으므로 사용자는 맥이나 작업공간에서 읽습니다.
2. 1과 같되 보고서를 GitHub 비공개 위치에 올림. 허브가 공개 저장소라 허브 이슈는 쓸 수 없고, 비공개 저장소를 새로 두어야 합니다.

**D. 교차 리뷰의 독립성**

1. Codex 구현을 새 Codex 세션이 다른 추론 강도로 리뷰하고, L3 이상과 안전 경로 변경은 사용자가 확인(ADR 0049 D6).
2. 같은 계열이라도 사용자 확인을 더하지 않음(ADR 0052의 Claude 단일화와 같은 기준). 클라우드 리뷰를 B로 대체하므로 그 재검토가 독립 검증 역할을 합니다.

## 결정

- **A1 전부 옮김.** 다만 마지막 단계 전까지 Claude 경로를 지우지 않고 설정으로 고를 수 있게 둡니다(되돌리기 위해).
- **B: 3에서 시작해 1로.** 전환 직후에는 사용자가 직접 머지하고, `rota.verify`는 측정과 별도 ADR(토큰 보관, 범위, ADR 0041 판정 신뢰 규칙 개정)을 거친 뒤 들입니다. B4는 1단계에서 존재만 확인합니다.
- **C1.**
- **D1.** Claude 단일화 때와 달리 클라우드 리뷰(B)가 당분간 없으므로 사용자 확인을 더합니다. `rota.verify`가 들어오면 D2로 바꿀지 다시 정합니다.

구성 요소별 대체는 다음과 같습니다.

| # | 대체 | 근거와 남는 차이 |
| --- | --- | --- |
| K1 | 대화형 Codex 메인. `rota open`이 `~/.rota/codex-main/`(전용 `CODEX_HOME`)에 인증 링크, 훅, 규칙, 하위 에이전트 정의를 쓰고 `config/main.md`를 `developer_instructions`로 주입 | ADR 0049·0050 설계. 지시문은 v0.33.0 때보다 커졌으므로(`config/main.md` + 허브 규칙) 적용 한도를 다시 잽니다 |
| K2 | guard를 Codex PreToolUse 훅으로, 꼭 막을 명령은 규칙 파일 `forbidden`으로 한 번 더 | Codex 훅은 실패하거나 시간을 넘기면 열리고 `ask`는 허용으로 처리됩니다(0.172.0 측정). `ask` 명령(`rota resume`, `rota kill`, selfcheck 적용)은 deny로 바꾸고 사용자가 직접 실행합니다. Claude보다 약한 점을 보안 설계에 남깁니다 |
| K3 | 탐색은 `rota explore`(Codex 읽기 전용) 복원, 리뷰는 `rota review --by codex` 복원(강도를 달리한 새 세션). 보조로 Codex `agents.<name>` 읽기 전용 정의 | ADR 0029, 0040의 답 검사(파일·줄 확인)를 그대로 씁니다. ADR 0038(메인이 지시서와 테스트의 최종 작성자)은 유지 |
| K4 | 구현 레인 B(`codex exec`)를 기본 레인으로 복원. Codex 자체 샌드박스는 끄고 rota 프로필과 허용 목록 프록시 안에서 실행 | ADR 0016, 0018, 0028 복원. 프로필은 지금 macOS 15.8.3에서 다시 잽니다. 레인 C·D는 전환 완료까지 남깁니다 |
| K5 | 결정 B대로: 처음에는 사용자 머지(`[merge] mode = "user"` 복원), 뒤에 `rota.verify` | 자동 머지가 없는 기간에는 PR이 사용자 머지를 기다립니다 |
| K6 | launchd `rota.daily` 복원 | 세션 예약 작업과 달리 세션이 바뀌어도 남습니다 |
| K7 | `R/reports/<날짜>.md` | `docs/daily/plan-report.md`의 형식 절을 바꿉니다. 문서 댓글로 승인하던 흐름이 없어지고, 승인은 메인 패널 입력으로 받습니다 |
| K8 | `rota bg` 복원. 완료 통지는 tmux 입력 대신 `codex queue --thread <id> --message`로 넣음(D9) | 1단계 측정(0.178.0): queue는 입력 대기 중이면 곧바로 새 턴으로, 턴 실행 중이면 그 턴을 마친 뒤 실행되어 턴을 끊지 않습니다. tmux 입력은 여전히 실행 중인 턴을 바꿉니다(C-M6) |
| K9 | Stop 훅 기록으로 입력 대기 판정, `rota.resume`는 Codex 첫 프롬프트 인자로 인계 | ADR 0049. `rota handoff done`의 `bundle_end` 흐름은 그대로 |
| K10 | 대체 없음 | 휴대폰에서 메인을 볼 수단은 작업공간(M21)이 생길 때까지 없습니다 |
| K11 | 메모리는 이미 `R/memory/`에 있음. Codex 메인 규칙에 세션 시작 때 `MEMORY.md`를 읽는 단계를 넣음(12-07 #855 방식) | 링크는 되돌리기용으로 그대로 둡니다 |
| K12 | `config/pins.toml`에 `[codex]` 복원, Codex selfcheck(차단 검사: 훅 차단 동작, 규칙, 샌드박스, 지시문 주입) 복원, 모델 별칭 확인을 Codex 모델 기록으로 | 메인 모델 확인(ADR 0032)의 기준을 Codex 모델로 바꿉니다. 모델 이름은 1단계에서 정합니다(12-09 외부 리뷰는 gpt-6-astra high) |
| K13 | guard_regress와 usage_baseline이 Codex 세션 파일(rollout)을 읽게 함 | 숫자 요약만 밖으로 내는 규칙은 그대로 |
| K14 | W-M9 화면 시드를 Codex TUI로 다시 재고, roadmap-36 로그 파서는 Codex rollout 기준 | W-M8(클라이언트 스택)은 에이전트와 무관해 영향이 없습니다 |
| K15 | 전환 완료 뒤 사용자가 Claude App 제거, 플랜 정리 | 되돌리기 기간이 끝난 뒤에만(아래) |

유지하는 것: 작업 상태 머신, 게이트 G1~G3와 게이트 프로필, `rota pr`·`update`·`wait`의 리스 규칙, 머지 정책 가운데 "에이전트는 머지하지 않음", ADR 0047(작업 중 사용자 개입 없음), Dots 접수 중지(ADR 0052의 6항은 이 ADR로 되살리지 않음), 휴대폰 알림 폐지(ADR 0051).

## 진행 순서

각 단계는 앞 단계가 끝나고 사용자가 승인한 뒤 시작합니다. 단계마다 일일 계획에 올려 승인받습니다.

| 단계 | 내용 | 산출물 | 되돌리기 |
| --- | --- | --- | --- |
| 0 결정 | 이 ADR과 결정 A~D 승인 | ADR 0060 하네스 PR(사용자 머지 대상 아님, verify-deep) | revert PR |
| 1 측정 | guard 측정 예외(위 "1단계의 측정 수단") 뒤, 현재 Codex 버전으로 C-M1~C-M6(지시문 주입 한도, 훅 차단·실패 동작, 입력 대기 판정, 하위 에이전트, 턴 중 입력) 재측정, 레인 B 프로필·프록시를 macOS 15.8.3에서 재측정, `codex exec` 읽기 전용 리뷰의 종료 코드와 출력, B4 존재 확인, 사용량 여유. 측정은 Claude 메인이 별도 시험 tmux에서 함 | `docs/measurements/codex-main.md` 갱신, `codex-sandbox.md` 갱신 | 측정만 하므로 되돌릴 것 없음. 시험 홈과 시험 세션을 지움 |
| 2 문서 | 설계 문서, `config/main.md`(Codex 메인 절, 레인, 탐색, 리뷰, 머지 정책의 사용자 머지 기간), `CLAUDE.md`, `templates/task.md`, `docs/daily/plan-report.md` | 하네스 PR 2~3개 | PR 되돌림(revert PR) |
| 3 코드 복원 | v0.33.0의 구현을 출발점으로 복원하고 지금 코드에 맞춤. 작업: 레인 B·프로필·프록시, explore, review --by codex, Codex 메인·bg·통지, selfcheck·versions·pins, rota.daily, `[main] agent`·`[merge] mode` 선택. 기본값은 여전히 Claude. 구현은 레인 C(Claude)로 함(레인 B가 아직 없으므로) | rota 작업 6~8개, 버전 PR(v0.41.0) | 기본값이 Claude라 동작이 바뀌지 않음. 필요하면 `rota upgrade`의 되돌리기나 이전 태그로 |
| 4 병행 운용 | `[main] agent = "codex"`로 전환하고 Codex 메인으로 실제 묶음 2개 이상. 구현은 레인 B, 리뷰는 `--by codex`. 클라우드 예약 작업은 아직 켜 둠(머지 정책 그대로) | 운용 기록, 장애 P0/P1 수정 | `[main] agent = "claude"`로 되돌리고 `rota open`으로 Claude 메인을 엶. 지시서 기본 레인을 C로. 예약 작업이 살아 있어 머지 흐름은 끊기지 않음 |
| 5 머지 이행 | 사용자가 클라우드 예약 작업 3개를 멈추고 `[merge] mode = "user"`. 이후 `rota.verify`는 별도 측정·ADR | 예약 작업 정지(사용자), 설정 변경 | 사용자가 예약 작업을 다시 켜고 `[merge] mode`를 지움 |
| 6 정리 | 되돌리기 기간(2주 이상, D7) 뒤 Claude 경로(레인 C·D, Claude 메인 주입, `rota-explorer`·`rota-reviewer`, Claude selfcheck) 제거, 사용자가 Claude App 제거와 플랜 정리 | rota 작업, 버전 PR | 되돌릴 수 없는 지점. 이 단계는 따로 승인받고, 그 전에는 Claude 플랜과 App을 유지 |

- 일정은 승인일에서 셉니다. 1단계 1일, 2단계 1~2일, 3단계 3~4일, 4단계 7일 이상, 5단계 1일, 6단계는 4·5단계 뒤 2주 이상입니다.
- W-M8 기기 측정과 겹치지 않게 합니다. 4단계(메인 전환)는 W-M8이 끝난 뒤 시작합니다(D6). W-M8은 에이전트와 무관하지만, 같은 날 메인과 작업공간을 함께 바꾸면 장애 원인을 가리기 어렵습니다.

### 1단계의 측정 수단

guard(`src/rota/guard.py`)는 `codex` 직접 실행을 막습니다. 이 차단은 우회하지 않습니다. 1단계 측정은 다음 순서로 합니다.

1. 작은 rota 작업으로 guard에 측정용 예외를 넣습니다. `CODEX_HOME=~/.rota/codex-measure/<이름> codex …`처럼 명령 앞에 붙인 할당이 측정 홈 아래를 가리키는 최상위 실행만 허용하고, `env`·`sudo` 같은 감싸는 명령을 거친 실행과 그 밖의 `codex` 실행은 그대로 막습니다(기술 설계의 pre-bash 판정). guard는 안전 경로라 L3 리뷰와 깊은 리뷰를 거칩니다.
2. 예외가 머지·설치된 뒤 Claude 메인이 별도 시험 tmux에서 측정합니다.
3. 3단계에서 rota가 Codex 경로(레인 B, explore, review)를 다시 갖추면 이 예외의 범위를 다시 정합니다. 6단계 전까지 메인이 Codex를 직접 실행할 다른 이유는 없습니다.

## 진행 시점

- 0~3단계는 2026-12-20 승인으로 시작합니다. 각 단계의 작업은 그날 일일 계획에 올립니다.
- 2단계 문서 PR이 머지되기 전까지 `config/main.md`의 ADR 0052 규칙(GPT 미사용, 레인 B·`rota explore`·`--by codex` 금지)이 그대로 적용됩니다.
- 4단계(메인 전환)는 W-M8 측정이 끝난 뒤 시작합니다. W-M8 측정일은 사용자가 정합니다.
- 5단계는 4단계 운용 뒤 사용자가 합니다.
- 6단계는 이 승인에 들어 있지 않습니다. 4·5단계 뒤 2주 넘게 운용한 다음 따로 승인받습니다.

## 되돌리는 방법

- **설정으로 되돌리기(3~5단계).** Claude 경로를 지우지 않았으므로 `~/.rota/config`의 `[main] agent`와 `[merge] mode`를 지우면 기본값(Claude, 클라우드 머지)으로 돌아갑니다. 메인은 `rota handoff done`으로 인계를 쓴 뒤 `rota open rota`로 Claude 메인을 다시 엽니다. 열린 작업은 레인과 상관없이 상태 머신이 같으므로 그대로 이어집니다. 레인 B로 배분한 작업은 끝까지 B로 돌리거나 `rota discard` 뒤 레인 C로 다시 배분합니다.
- **코드로 되돌리기.** 3단계 버전에 문제가 있으면 `rota upgrade`가 남긴 백업(state.db 포함)으로 이전 버전(0.40.x)에 되돌립니다. 문서·규칙은 revert PR로 되돌립니다.
- **예약 작업 되돌리기(5단계 뒤).** 사용자가 클라우드 예약 작업 3개를 다시 켭니다. 판정 신뢰 규칙(ADR 0041)은 `claude` 앱을 계속 인정하므로 바꿀 것이 없습니다. 그래서 6단계 전에는 Claude App을 지우지 않습니다.
- **메모리.** `R/memory/`가 원본이고 Claude 쪽은 링크이므로 두 메인이 같은 메모리를 씁니다.
- **되돌릴 수 없는 지점.** 6단계(Claude 코드 제거, Claude App 제거, 플랜 정리)뿐입니다. 이 단계는 별도 승인을 받습니다.

## 결과

- 메인, 구현, 탐색, 리뷰가 Codex 한 계정의 사용량 한도를 나눠 씁니다. 한도가 차면 작업이 `BLOCKED_QUOTA`로 멈추고, 6단계 뒤에는 넘길 다른 계열이 없습니다.
- 명령 차단은 Codex 훅의 실패 개방 때문에 Claude보다 약합니다. 규칙 파일이 핵심 명령만 보조합니다.
- 5단계부터 `rota.verify`가 들어올 때까지 자동 머지가 없어 PR이 사용자 머지를 기다리고, L3 이상과 안전 경로 변경에 사용자 확인이 늘어납니다.
- 일일 보고가 Claude Docs에서 로컬 마크다운으로 바뀌어, 휴대폰에서 보고서와 메인 세션을 볼 수단이 작업공간 전까지 없어집니다.
- 지운 코드를 되살리므로 Codex CLI, 프로필, 프록시, Codex selfcheck가 다시 유지 범위와 공격 면에 들어옵니다.
- 사용자가 할 일: Codex 플랜과 로그인 유지 확인, 5단계의 예약 작업 정지, 6단계의 Claude App 제거와 플랜 정리.

## 1단계 결과 (2026-12-20)

codex-cli 0.178.0으로 잰 결과는 `docs/measurements/codex-main.md`와 `codex-sandbox.md`의 2026-12-20 절에
있습니다. 사용량은 ChatGPT Plus 한도 기준입니다. 결정에 영향을 준 것은 다음과 같습니다.

- 지시 주입, 훅 차단(실패 개방 포함), 규칙 파일, 하위 에이전트는 0.172.0과 같습니다. K1~K4의 대체는
  그대로 갑니다.
- 새 `codex queue`가 턴을 끊지 않고 메시지를 넣습니다. K8은 이것으로 합니다(D9).
- 레인 B 프로필은 지금의 게이트 프로필 위에서도 동작합니다. skills 디렉터리 쓰기 거부 오류만
  새로 생겼습니다(D10).
- 읽기 전용 `exec`가 실패해도 0바이트 `-o` 파일을 만듭니다(D11). `schemas/review.json`은 여전히
  strict 출력 스키마로 쓸 수 없어 rota가 직접 검증합니다.
- `exec resume --last`는 현재 디렉터리의 세션만 고르므로, 재개는 세션 id로 합니다.
- B4(Codex 쪽 클라우드 예약 실행)는 CLI에서 확인되지 않습니다. 결정 B는 그대로입니다.
- 남은 측정: 대화형 `codex resume <id> "<프롬프트>"`, rota guard 훅에서 `rota resume`이 차단된 원인.
  둘 다 4단계 전에 확인합니다.

## 3단계 보충 (2026-12-21)

- v0.33.0 코드를 그대로 되살리면 `[agents] codex`가 없는 설치에서 `codex_auth`와 `agent_versions`가
  장애가 되어, 0.41.0이 자동으로 설치된 뒤 레인 C를 포함한 새 배분이 모두 멈춥니다. 3단계의 조건
  "기본값이 Claude라 동작이 바뀌지 않음"에 맞게, `[main] agent`가 `"claude"`이고 `[agents] codex`가
  없으면 두 점검을 건너뜁니다(기술 설계 4.13).
- `rota versions`의 형식은 v1으로 되돌리지 않고 v2에 `codex`를 더합니다. ADR 0052 뒤에 만든 중계기와
  작업공간이 v2를 씁니다.
- Codex 메인은 첫 프롬프트를 항상 넘겨 엽니다(2026-12-22). 0.178.0에서 SessionStart 훅이 첫 프롬프트와
  함께 와서, 프롬프트 없이 열면 `main_hooks_missing`이 잘못 걸리기 때문입니다(기술 설계 5.6).

## 사용자 결정 (2026-12-20 승인)

| # | 결정 | 승인한 내용 |
| --- | --- | --- |
| D1 | 전환 범위(A) | 1 전부. 6단계 전까지 Claude 경로 유지 |
| D2 | 예약 리뷰·머지 대체(B) | 3(사용자 머지)으로 시작, 1(`rota.verify`)은 별도 ADR |
| D3 | 일일 보고(C) | 1 로컬 마크다운 + `rota.daily` |
| D4 | 교차 리뷰(D) | 1 L3 이상과 안전 경로는 사용자 확인 |
| D5 | Codex 모델과 강도 | `gpt-6.3-astra`. 메인·리뷰 high, 구현 medium. 4단계 첫 묶음 뒤 사용량을 보고 다시 정함(2026-12-20) |
| D6 | 4단계 시작 시점 | W-M8 측정이 끝난 뒤 |
| D7 | 되돌리기 기간 | 4·5단계 뒤 2주. 그동안 Claude 플랜과 App 유지 |
| D8 | Dots 접수 | 중지 유지 |
| D9 | 통지 대기열(K8) | `codex queue`로 넣음(2026-12-20) |
| D10 | 레인 B 프로필의 skills 디렉터리 | `$CODEX_HOME/skills`만 쓰기 허용(2026-12-20) |
| D11 | Codex 읽기 전용 실행의 성공 판정 | 종료 코드 0과 `-o` 내용 검사. 파일 존재만으로 판정하지 않음(2026-12-20) |
