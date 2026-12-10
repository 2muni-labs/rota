# 0058. 작업공간 모드의 rota open은 전용 tmux 소켓에 세션을 열고, 서버가 터미널 목록을 알림

- 상태: 결정됨
- 날짜: 2026-12-10
- 관련 문서: 기술 설계 4.15, 실행 설계 6장, `보안 설계.md` 4장·5장, `화면 설계.md` 2장, 구축 절차 M20

## 맥락

`m-ws-wire`(실제 `serve` 진입점의 통합 연결)의 지시서를 쓰기 전에 두 가지가 비어 있었습니다.

1. 작업공간 서버 프로필은 전용 tmux 소켓 하나로만 연결을 허용하고 기본 소켓은 막습니다(`m-ws-profile`, S-M3). 그런데 `rota open`은 기본 소켓에 `rota-<대상>` 세션을 만들고, 전용 소켓에 창을 만드는 코드는 없습니다. 설계는 "터미널 패널은 rota가 만든 창에만 붙고, 창은 rota가 명령을 지정해서만 만든다"(`보안 설계.md` 4장)고 했으나, 어느 소켓인지 잇는 단계가 없었습니다.
2. 클라이언트는 `term_open`에 세션 인스턴스 ID를 넣어야 하는데, 그 ID를 클라이언트에 알려 주는 메시지가 프로토콜(`schemas/workspace/protocol.v1.json`)에 없습니다. `welcome`, `snapshot`, `event`에 터미널 목록이 없습니다.

선택에 영향을 준 코드의 사실:

- 서버의 전용 소켓은 지금 `~/.rota/workspace/tmux.sock`입니다(`sandbox.workspace_sandbox`). 이 경로는 서버 프로필이 쓰기를 허용하는 상태 디렉터리 안이라, 서버가 소켓 파일을 지울 수 있습니다. 중계기 소켓은 같은 이유로 상태 디렉터리 밖에 두었습니다(ADR 0057).
- 프로필 안의 서버가 tmux 서버를 처음 띄우면 tmux 서버와 그 창의 프로세스가 서버 프로필을 물려받습니다. 메인 Claude Code가 그 안에서 돌면 안 되므로, 전용 소켓의 tmux 서버는 샌드박스 밖의 `rota`가 띄워야 합니다.
- 파이프라인의 tmux 어댑터(`src/rota/terminal/tmux.py`의 `TmuxTerminal`)는 소켓 인자 없이 `tmux`를 부릅니다. `rota.resume`과 `rota.session`, `rota doctor`도 이 어댑터와 `~/.rota/<대상>/terminal.json` 기록을 씁니다.
- 전용 소켓의 설정(모든 키 표 해제, `mouse off`, `default-command /usr/bin/false`, `remain-on-exit on`)은 로컬에서 붙은 터미널에서도 같습니다. 그 소켓에서는 tmux 키로 창을 옮기거나 분리하거나 스크롤할 수 없습니다.

측정(2026-12-10, tmux 3.8, macOS 15.8.3, 임시 소켓):

- `tmux -f <설정 파일> -S <소켓> new-session -d ...`로 서버를 띄우면, 설정 파일의 `unbind-key -a`(기본 표와 `copy-mode`, `copy-mode-vi`, `move`, `root` 표)와 `set-option -g`가 첫 창보다 먼저 적용됩니다. 직후 `list-keys`는 0줄, `show-options -gv default-command`는 `/usr/bin/false`였습니다. 키가 붙은 채 열려 있는 틈이 없습니다.
- `list-panes -a -F '#{pid}\t#{session_name}\t#{window_id}\t#{window_name}\t#{pane_id}\t#{pane_pid}\t#{pane_dead}'`는 패널마다 한 줄을 냈습니다(`5713	rota-x	@0	main	%0	5714	0`).
- `kill-server` 뒤에도 소켓 파일은 남습니다.

## 선택지

**소켓**

1. 작업공간 모드의 `rota open`이 전용 소켓에 세션을 엽니다. 서버 프로필과 보안 설계는 그대로입니다. 로컬 터미널에서는 tmux 키를 쓸 수 없습니다.
2. 서버 프로필에 기본 소켓을 허용합니다. 기본 소켓의 키 바인딩과 로그인 셸 `default-command`로, 붙은 클라이언트가 guard 없는 셸을 열 수 있습니다(`보안 설계.md` 4장). 거부합니다.
3. 전용 소켓의 창 안에서 기본 소켓 세션에 다시 붙습니다(중첩 attach). 안쪽 tmux가 기본 소켓의 키를 그대로 받으므로 2와 같은 셸 경로가 생깁니다. 거부합니다.
4. 전용 소켓에 셸을 열지 않는 키만 남긴 키 표를 둡니다(창 이동, 분리, 복사 모드). `list-keys` 0개 확인과 S-M3 측정을 다시 해야 하고, 남긴 키가 셸 경로가 아님을 tmux 판마다 증명해야 합니다. v1에서는 하지 않습니다.

**터미널 목록**

A. 서버가 자기 전용 소켓을 고정 형식의 `list-panes -a`로 직접 조회하고, 스냅샷과 이벤트로 알립니다.
B. 중계기가 `terminal.json` 기록을 계약 데이터로 보냅니다. 기록은 늦거나 틀릴 수 있어 서버가 tmux로 다시 확인해야 하고, 중계기 계약과 프로필이 넓어집니다.

## 결정

**소켓은 선택지 1, 터미널 목록은 A를 택합니다(2026-12-10 사용자 승인, 권장안).**

소켓:

- 작업공간 모드는 `~/.rota/config`에 `[workspace]`가 있을 때입니다. `rota.workspace`·`rota.relay` 설치 조건과 같습니다. 이 절이 없으면 `rota open`은 지금처럼 기본 소켓을 씁니다.
- 전용 소켓은 `~/.rota/tmux/workspace.sock`으로 옮깁니다. 디렉터리는 0700이고, 서버 프로필은 이 경로 하나로 나가는 연결만 허용하며 디렉터리 쓰기는 허용하지 않습니다. 서버는 소켓을 지우거나 바꿔치기할 수 없습니다.
- 작업공간 모드의 `rota open`은 샌드박스 밖에서 `tmux -f <고정 설정> -S <전용 소켓>`으로 세션을 엽니다. 고정 설정은 wheel에 들어간 파일 하나이고, 내용은 서버의 `tmux.py` 설정 단계와 같습니다(키 표 해제와 세 옵션). 사용자 `~/.tmux.conf`는 읽지 않습니다. 서버는 붙기 전에 `verify()`로 설정을 확인하고, 맞지 않으면 그 소켓의 터미널을 열지 않습니다.
- `terminal.json` 기록에 소켓 경로를 넣습니다. `TmuxTerminal`은 기록된 소켓으로 `-S`를 붙여 부릅니다. `rota.resume`의 `respawn-pane`, `rota.session`의 입력 대기, `rota doctor`의 메인 패널 확인도 같은 소켓을 씁니다. 기록에 소켓이 없으면 기본 소켓입니다(지금 기록과 호환).
- 작업공간 모드에서 `rota open`은 관찰 패널을 분할하지 않습니다. 실행 로그와 상태는 작업공간 패널이 보입니다. 로컬 `attach`는 `TMUX`를 비운 새 클라이언트로 붙고(`switch-client`는 다른 tmux 서버로 건너가지 못함), 메인 패널 하나만 씁니다.
- 이미 기본 소켓에서 도는 세션은 그대로 둡니다. 다음 `rota open`이나 `rota open --resume`이 새 소켓에 세션을 만듭니다. 같은 대상의 세션이 두 소켓에 함께 있으면 `rota open`은 거부하고 기본 소켓 세션을 끝내라고 알립니다.

터미널 목록:

- `tmux.py`의 허용 목록에 고정 형식의 `list-panes -a -F <형식>` 하나를 더합니다. 형식은 tmux 서버 pid, 세션 이름, `window_id`, 창 이름, `pane_id`, `pane_pid`, `pane_dead`입니다.
- 세션 이름이 `rota-<대상>`이고 그 대상이 계약 데이터의 대상 목록에 있는 패널만 터미널로 봅니다. 창 이름은 표시용 라벨이며 권한 판단에 쓰지 않습니다. 작업공간 모드의 `rota open`은 메인 창에 `main`이라는 이름을 줍니다. 세션 인스턴스 판정은 지금처럼 (tmux 서버 pid, `window_id`, `pane_id`, `pane_pid`)입니다.
- 서버는 1초마다, 그리고 `term_open`과 스냅샷 요청 때 목록을 조회합니다. 바뀌면 상태 이벤트 `terminals`(대상별 전체 목록)를 보내고, `snapshot`에도 `terminals`를 넣습니다. 항목은 `{instance, target, label, dead}`이고, tmux의 창·패널 ID와 pid는 클라이언트에 보내지 않습니다.
- 메시지 스키마는 `m-ws-wire`의 테스트 커밋에서 메인이 더합니다(부 버전 증가, 주 버전 1 유지).

## 결과

- 파이프라인 작업 `m-open-socket`이 생깁니다: `[workspace]` 판정, 고정 tmux 설정 파일, `TmuxTerminal`의 소켓 인자, `terminal.json`의 소켓 필드, `rota open`의 소켓 선택, 메인 창 이름 `main`, 두 소켓 충돌 거부. `src/rota/terminal/`과 `cli.py`의 `rota open` 부분을 고칩니다. `m-ws-wire`는 이 작업에 의존합니다.
- `m-ws-wire`는 `list-panes` 허용과 터미널 목록, 소켓 경로 이동(`sandbox.py`의 서버 프로필)을 함께 맡습니다. 안전 장치 경로(`tmux.py`, `sandbox.py`)를 바꾸므로 L3R입니다.
- 작업공간 모드의 로컬 터미널에서는 tmux 키, 마우스, 스크롤이 없습니다. 작업공간 v1이 관찰과 조작 화면을 맡는다는 결정(ADR 0006)을 따른 비용입니다. 키 표가 필요해지면 선택지 4를 새 측정과 함께 다시 엽니다.
- 같은 사용자의 샌드박스 밖 프로세스는 전용 소켓에 붙을 수 있습니다. 기본 소켓도 같으므로 새 노출은 아닙니다.
