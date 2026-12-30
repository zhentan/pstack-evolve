---
name: design-principles
description: Establish, refine, lint, and empirically evaluate durable per-project design principles (falsifiable decision tradeoffs) so agents make aligned autonomous calls.
disable-model-invocation: true
---

# `/design-principles` — Durable Per-Project Decision Principles

Maintain a sharp, `<= 80`-line `design-principles.md` per repository so agents resolve architectural tradeoffs consistently instead of guessing.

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
- Default (`--scope repo`): `<repo>/.agents/design-principles.md`.
- Shared/coworker repos (`--scope private`): `<memory-dir>/projects/<repo-slug>/design-principles.md` (never commits personal agent docs onto shared branches).
- Always locate first: `run_cli project locate --repo .`.

## Modes

### 1. `/design-principles init [--private]`
1. Run `run_cli project init --repo . --kind principles --scope <repo|private>`.
2. Inspect the codebase's existing architecture, tests, and config, then interview the user briefly (`<= 5` focused questions) to lock in **3–8 durable, falsifiable principles (`P1..Pn`)**.
3. **Anti-platitude filter:** Every principle MUST pass the reversal test (*could a reasonable team choose the opposite?*). Require explicit **Tradeoff** (`When X vs. Y, choose X`), **Default** (choice when ambiguous), and **Check** (how a diff, linter, or test verifies it). Put non-negotiable rules under `## Hard Invariants` and enforce them in code, types, or CI — never prose alone.
4. Run `run_cli project check --repo .` and fix any line-cap, placeholder, or missing-tradeoff failures before finishing.

### 2. `/design-principles add "<decision>"`
- Distill a real tradeoff or post-mortem lesson into one numbered `P<N>` entry (or sharpen/merge an existing one), keeping total file length `<= 80` lines. Re-run `run_cli project check --repo .`.

### 3. `/design-principles eval [ref|PR|diff]`
- Evaluate whether the principles actually work against real history: inspect the target diff/PR (or last 5–10 commits) and score each touched decision against `P1..Pn`:
  - **GUIDED** (principle cleanly settled a real call),
  - **SILENT** (recurring real tradeoff missing a principle), or
  - **WRONG / STALE** (following the principle caused rework or was repeatedly overridden).
- Propose concrete edits (prune/revise wrong principles, promote `SILENT` gaps) and append a 1-line date-stamped eval note under `## Principle Evals Log`.
