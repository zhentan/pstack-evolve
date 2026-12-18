---
name: evolve-skill
description: Run the eval-gated Karpathy keep-or-revert skill hill-climber against a single target skill file with mechanical anti-cheating locks, byte/cost budgets, and locked holdouts.
disable-model-invocation: true
---

# `/evolve-skill` — Eval-Gated Autonomous Skill Optimizer

Drives the bundled `evolve-skill` engine in a strict keep-or-revert loop against **one allowlisted target skill file**, preventing both reward hacking and prompt-bloat creep.

## Bundled CLI Resolution

Resolve the CLI portably (never hardcode harness plugin install paths):
```bash
run_cli() {
  if command -v pstack-evolve >/dev/null 2>&1; then
    pstack-evolve "$@"
  else
    # <plugin-root> is two levels above this skill directory (`../..`)
    python3 "<plugin-root>/lib/pstack_evolve/cli.py" "$@"
  fi
}
```

## Mode A — Fast Personal Skill Evals (`evolve-skill run-personal`)

Use for personal skills under `<memory-dir>/skills/<name>/SKILL.md` with `<memory-dir>/evals/<name>/{cases,holdout_cases,grader.md}`:

```bash
run_cli evolve-skill run-personal \
  --repo "${PSTACK_MEMORY_DIR:-$HOME/Projects/.pstack-evolve/memory}" \
  --target-file "skills/<name>/SKILL.md" \
  --eval-dir "${PSTACK_MEMORY_DIR:-$HOME/Projects/.pstack-evolve/memory}/evals/<name>" \
  --runner-vendor auto \
  --max-iters 10 \
  --runs-per-case 1 \
  --max-step-bytes 1024 \
  --max-total-bytes 4096 \
  --max-cost-ratio 1.25
```

- Single-file edit lock aborts and reverts if any file outside `--target-file` changes.
- Deleting bytes while keeping pass rate `>=` incumbent with `0` regressions earns **`KEEP (PRUNE)`**.
- **Fail-closed cross-vendor grading:** On single-vendor hosts (such as Codex-only without `agy` or `claude`), fails closed unless `--grader-cmd` or explicit `--allow-same-vendor-grader` is passed.
- Locked `holdout_cases/` execute **once** at the end and emit `OVERFIT_WARNING` if holdout score dropped.

## Mode B — Coding-Harness Benchmark Evals (`evolve-skill init|commit-candidate|decide|finalize`)

Use in a **dedicated git worktree** on a scratch branch targeting a single file under `--target-prefix` (never run on `main`, `master`, `dev`, `develop`, `trunk`, `release/*`, or `bench/*`):

1. **Initialize scratch state** (dev tasks `pilot-01-ledger`, `pilot-02-pipeline`; locked holdouts `pilot-03-openrayneo-remote`, `pilot-04-lark-scan`):
   ```bash
   run_cli evolve-skill init --mode benchmark \
     --repo "<worktree>" \
     --target-file "<relpath-to-target-skill>" \
     --target-prefix "<allowed-target-prefix>" \
     --dev-task pilot-01-ledger --dev-task pilot-02-pipeline \
     --holdout-task pilot-03-openrayneo-remote --holdout-task pilot-04-lark-scan \
     --state-dir "<state-dir>"
   ```
2. **Per iteration:** Edit ONLY `--target-file`, run `run_cli evolve-skill commit-candidate --repo "<worktree>" --state-dir "<state-dir>" --hypothesis "..."`, launch dev tasks via `benchmarks/docker_bench.py` + `benchmarks/score_run.py` + `benchmarks/judge_pair.py` against cached incumbent dev runs (feeding the proposer only repo tests + blind critiques, never `holdout/`), then run `run_cli evolve-skill decide --repo "<worktree>" --state-dir "<state-dir>" --candidate-run <run1> --candidate-run <run2> --pair-dir <pair1> --pair-dir <pair2>`.
3. **Finalize:** Run locked holdout tasks once on baseline vs final kept head and run `run_cli evolve-skill finalize --repo "<worktree>" --state-dir "<state-dir>" --baseline-holdout <h1_base> --baseline-holdout <h2_base> --final-holdout <h1_final> --final-holdout <h2_final>`.
