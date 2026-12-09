# 0055. 작업공간은 rota의 하위 패키지로 같은 wheel에 넣음

- 상태: 결정됨
- 날짜: 2026-12-09
- 관련 문서: 기술 설계 0장·4.14·4.15, 실행 설계 1장, `보안 설계.md` 6장, 구축 절차 M20

## 맥락

ADR 0053은 작업공간 서버를 Python 3.14 표준 라이브러리로 정했습니다. 설계 문서는 작업공간을 저장소의 `workspace/`에 따로 두기로 했고, `h-workspace-base`(#898)가 그 아래에 xterm.js를 두었습니다.

서버는 launchd `rota.workspace`가 `rota workspace serve`로 띄웁니다(실행 설계 4장). 그러려면 설치된 rota에서 서버 코드와 정적 파일을 찾을 수 있어야 합니다.

측정(2026-12-09, uv 0.13.4, `uv_build` 0.13):

- `tool.uv.build-backend`의 `module-root`는 하나만 받습니다.
- `module-root = ""`에 `module-name = ["src.rota", "workspace.rota_workspace"]`를 주면 wheel 안 경로가 `src/rota/`, `workspace/rota_workspace/`가 됩니다. 그러면 `import rota`가 깨집니다.
- `src/rota/workspace/` 하위 패키지로 두면 `.py`가 아닌 정적 파일(`client/vendor/xterm/xterm.mjs`, `VENDOR.toml`)도 wheel의 `rota/workspace/` 아래에 들어갑니다.

기존 경계 테스트(`tests/cli/test_contract.py`)는 `src/rota`의 어떤 모듈도 `workspace`나 `rota.workspace`를 import하지 못하게 합니다. 함수 안의 import와 `import_module`도 막습니다.

## 선택지

1. 하위 패키지 `src/rota/workspace/`로 같은 wheel에 넣음
2. `workspace/`에 두고, 서버가 정적 파일을 허브 클론(`ROTA_HUB`)에서 읽음
3. 빌드 백엔드를 여러 뿌리를 받는 것(hatchling 등)으로 바꿈
4. 작업공간을 별도 배포 단위(두 번째 패키지)로 나눔

## 결정

**선택지 1을 택합니다.**

- 서버와 클라이언트를 `src/rota/workspace/`에 둡니다. xterm.js는 `src/rota/workspace/client/vendor/xterm/`로 옮깁니다.
- `rota.upgrade`가 rota를 설치하면 서버, 클라이언트, 파이프라인이 같은 태그로 함께 바뀝니다.
- 파이프라인은 `rota.workspace`를 import하지 않는다는 경계를 유지합니다. 경계 테스트는 `src/rota/workspace/` 아래만 파이프라인에서 뺍니다.
- `rota workspace serve`는 같은 인터프리터로 `python -m rota.workspace`를 `exec`합니다. import가 아니므로 경계를 넘지 않습니다.
- 작업공간 모듈은 표준 라이브러리와 `rota.workspace`만 import합니다(`tests/workspace/test_package.py`).
- 서버 골격, 인증, tmux, 터미널, 입력 권한 모듈은 파일이 생기기 전에 안전 장치 경로로 등록합니다(기술 설계 4.15 표).

2는 허브 클론이 설치된 버전보다 앞서 있을 수 있어 서버와 클라이언트 버전이 어긋납니다. 3은 빌드 의존성을 늘리고 지금의 `uv_build` 설정과 lock을 바꿉니다. 4는 설치와 갱신 경로가 둘이 됩니다(ADR 0033의 자동 업그레이드를 둘로 나눠야 함).

## 결과

- 작업공간 파일은 `src/rota/` 아래에 있으므로, 테스트 묶음 `integration`의 소스 glob(`src/rota/**`)에도 걸립니다. 작업공간만 바뀐 PR에서도 `integration`이 돕니다. 선택 규칙 2(작업공간만 바뀌면 `workspace`와 계약 테스트만)와 어긋나므로, 시간이 문제가 되면 묶음 정의를 다시 봅니다.
- 파이프라인만 쓰는 대상 저장소에도 작업공간 코드가 설치되지만, import하지 않으므로 동작에는 영향이 없습니다.
- M20 작업은 구축 절차의 "M20 작업 분해" 표대로 나눕니다.
