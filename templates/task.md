+++
id = "<task-id>"
title = "<English commit and pull request title>"  # printable ASCII, one line, max 72
target = "rota"
grade = "L2"                  # L1 | L2 | L3 | L3R (risk area)
lane = "C"                    # C (Claude) | D (interactive) | B (Codex, rota 0.41.0 and later, ADR 0060)
model = "sonnet"              # C/D: L1 haiku | L2 sonnet | L3 sonnet | L3R opus; B: gpt-6.3-astra
# effort = "high"             # C/D: L3 only; B: medium (ADR 0060 D5)
timeout_min = 45
modify = ["src/rota/<module>.py"]
read = ["src/rota/**", "tests/**", "docs/design/**"]
verify = ".venv/bin/python -m pytest tests/<group>/test_<module>.py"  # no network, no writes outside the worktree
depends_on = []
# tests = "none"              # L1 only: dispatch without a test commit
# review = true               # risk area: adds a review; L3 and L3R always get one
# milestone = "M17"           # roadmap milestone id; accepted from rota 0.21.0 (schema v7)
# replaces = "<old-task-id>"  # the discarded task this one replaces, once; from rota 0.21.0
+++

<!-- Write the body in Korean. Keep identifiers and paths in English. -->

# Purpose

<!-- One or two sentences defining the finished state. -->

# Confirmed facts

<!-- Facts the main agent has verified. No guesses. -->

# GitHub tracking

<!-- Main-owned reference data; no new TOML fields. Implementation sub-agents do
     not update GitHub. Use the target repository, not automatically the hub.
     Record key: <stable record id in R/github-tracking.json>
     Issue: <existing or approved new issue URL>
     Project: <group project URL>
     Completion owner: task | aggregate | harness | manual
     Replaces: <old task/issue if discarded and reissued; otherwise none>
     Do not close an aggregate issue because this one task merged. -->

# Planning

<!-- Main-owned; no new TOML fields. Keep the priority line format exactly:
     rota reads it for R/plans/<group>.md (ADR 0025). Task dependencies go in
     depends_on only. -->

- 작업 우선도: P2
- 우선도 이유: <영향, 기한 또는 풀리는 작업>
- 그 밖의 선행 조건: <설치, 측정, 결정, 수락과 그 근거, 또는 없음>

# Interface

<!-- Signatures and schemas to implement. Omit if not applicable.
     Stubs in the first commit have `raise NotImplementedError` bodies; list their
     files in `modify`. -->

# Verification

Passing `verify` above is required. Gates G1 to G3 run again afterwards.

Gate G3 runs ruff, so also pass these on the files you changed:

- `.venv/bin/python -m ruff check <paths>`
- `.venv/bin/python -m ruff format --check <paths>`

# Budget

- Time: `timeout_min`, enforced.
- Tokens: <guideline only, not enforced>
- Retries allowed: 1

# Stop conditions

Stop immediately and report if any of these occur:

- A confirmed fact does not match the code: `BLOCKED`, reason `spec_mismatch`.
- The task needs a change outside `modify`: `BLOCKED`, reason `out_of_scope`.
- The budget is exceeded: `FAILED`.
- A usage limit error occurs: `BLOCKED_QUOTA`.

# Prohibited

Do not re-analyze this specification. Do not change the design. Do not modify test
files. Do not run `git commit`, `git push` or merge. Do not run commands in the
background.

# Result report

Before you finish, write `.rota-result.json` in the worktree root, conforming to
`schemas/result.json`, with `task_id` set to this task's `id` and `log_path` set to
`~/.rota/rota/logs/<task-id>.log`; the runner replaces it with this run's log.
Leave your changes uncommitted.
