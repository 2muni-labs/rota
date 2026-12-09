# 배분 전 테스트 수집 검사 측정 (`dispatch-collect`)

외부 리뷰(#891)의 "지시서 사전 점검" 제안을 실제 실패에 맞춰 바꾼 검사의 근거입니다. 관련 이슈: #894.

- 측정: 2026-12-09 UTC, 허브 `main` `48203f3`, 설치된 rota v0.35.1, 메인 에이전트
- 환경: 12코어 맥, 모든 실행은 `rota sandbox run`(게이트 프로필) 아래

## 대상

Claude 레인으로 바꾼 뒤(2026-12-08) C 레인 작업은 13건이고, 그중 3건이 폐기됐습니다. 세 건 모두 범위(`modify`) 문제가 아니라 메인이 쓴 테스트 커밋이나 지시서의 오류였습니다.

| 작업 | 테스트 커밋 | 폐기 원인 |
| --- | --- | --- |
| `m-codex-main-remove` | `24dd741` | 지워야 할 남은 테스트(`run_hook(agent=...)`)가 구현 뒤 실패 |
| `m-notify-retire-a` | `9fe8212` | 지시서 오류(남은 사용처), 서로 모순인 두 테스트 |
| `m-notify-retire-a-2` | `4b64ecb` | 지운 fixture `notes`를 import하는 남은 테스트 파일 |

## 방법

각 테스트 커밋을 임시 워크트리(`git worktree add --detach`)로 꺼내 `uv sync --frozen`을 샌드박스 밖에서 돌린 뒤, 아래를 샌드박스 안에서 돌렸습니다.

```
rota sandbox run --dir <worktree> -- .venv/bin/python -m pytest --collect-only -q -n0
```

## 결과

| 테스트 커밋 | 종료 코드 | 수집 | 수집 오류 | 시간 |
| --- | --- | --- | --- | --- |
| `24dd741` | 0 | 9297 | 없음 | 8.6초 |
| `9fe8212` | 2 | 8441 | 2 | 7.8초 |
| `4b64ecb` | 2 | 8441 | 2 | 7.7초 |

두 커밋의 수집 오류는 같습니다.

- `tests/execute/test_waiter_token.py`: `ImportError: cannot import name 'notes' from 'test_waiter'`. 폐기 원인 그 자체입니다. 이 파일의 테스트는 스텁 상태에서도 구현 뒤에도 한 번도 돌지 않았습니다.
- `tests/track/test_track_cli.py`: `TypeError: SyncReport.__init__() missing 1 required keyword-only argument: 'notified'`. 테스트 모듈이 모듈 수준에서 바뀔 dataclass를 새 시그니처로 만들어, 스텁 상태에서는 파일 전체가 수집되지 않습니다. 구현 뒤에는 수집되므로 결함은 아니지만, 스텁 상태에서 이 파일의 테스트가 "기대한 이유로 실패하는지"를 확인할 수 없게 가립니다(메인 규칙의 "스텁이 먼저 실패해 가린다"와 같은 문제).

## 해석

- 수집 검사는 세 폐기 가운데 `m-notify-retire-a-2`의 원인을 잡습니다. `m-notify-retire-a`에도 같은 결함이 있어, 그때 잡았다면 다시 배분한 작업에서 반복되지 않았습니다.
- 남은 테스트가 구현 뒤에 실패하는 경우(`m-codex-main-remove`)와 서로 모순인 테스트는 수집으로 잡지 못합니다. 이쪽은 제거 작업 전 남은 이름 검색과 참조 구현 실행(메인 절차)이 맡습니다.
- 측정한 수집 오류 4건은 모두 배분 전에 메인이 고쳐야 하는 것이었습니다. 그래서 수집 오류가 하나라도 있으면 배분을 거부해도 정당한 커밋을 막지 않습니다.
- 비용은 한 번에 약 8초입니다.
