---
name: project-goals
description: Define, lint, and measure concrete success criteria for a project and each of its subsystems using runnable commands, metrics, and alert thresholds.
disable-model-invocation: true
---

# `/project-goals` — Measurable Project & Subsystem Success Criteria

Maintain a sharp, `<= 80`-line `project-goals.md` per repository defining how success is measured for the overall project and every critical subsystem.

## Bundled CLI Resolution
```bash
run_cli() {
  if command -v pstack-evolve >/dev/null 2>&1; then
    pstack-evolve "$@"
  else
    python3 "<plugin-root>/lib/pstack_evolve/cli.py" "$@"
  fi
}
```

## Storage Scope
- Default (`--scope repo`): `<repo>/.agents/project-goals.md`.
- Shared/coworker repos (`--scope private`): `<memory-dir>/projects/<repo-slug>/project-goals.md`.
- Locate existing scope first: `run_cli project locate --repo .`.

## Modes

### 1. `/project-goals init [--private]`
1. Run `run_cli project init --repo . --kind goals --scope <repo|private>`.
2. Survey the repo's entry points, packages/apps, tests, CI, and live endpoints to propose the **North Star outcome**, an explicit **Priority Order** (`1. ... > 2. ...` tie-breaker when subsystem goals compete), and **3–7 core subsystems** (e.g., Auth, API, Data/Settlement, UI, Worker).
3. For each subsystem, pin down:
   - **Metric:** Concrete target or invariant (latency, error budget, zero-data-loss, pass rate, core flow).
   - **Verify:** An actual fail-closed runnable command, test suite, or live probe (zero-work guarded: must fail if 0 tests run or silently skipped — never a vague prose wish).
   - **Alert / Rollback:** Exact condition that blocks shipping or requires rollback.
4. Run `run_cli project check --repo .` and resolve every violation before finishing.

### 2. `/project-goals update "<subsystem or metric change>"`
- Update the affected subsystem target or verification command, keeping total length `<= 80` lines (retire obsolete goals instead of stacking). Re-run `run_cli project check --repo .`.

### 3. `/project-goals measure [subsystem]`
- Read `project-goals.md` and inspect each documented `Verify:` command before running it — verify it is genuinely read-only (no destructive mutations, credential reads, or unexpected network writes) and confirm with the user if a repo-scoped command looks untrusted or mutating.
- Execute the verified read-only `Verify:` commands/probes for all subsystems (or the named one).
- Report a crisp table (`Subsystem | Target | Observed | Status: PASS / FAIL / NOT VERIFIED`) with exact exit codes and measured values — never claim a metric passed without observing it live.
