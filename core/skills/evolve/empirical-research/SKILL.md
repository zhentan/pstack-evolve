---
name: empirical-research
description: Evaluate a new ask, feature idea, or technical choice against the project's design principles, subsystem goals, and installed skills using real empirical probes before building.
disable-model-invocation: true
---

# `/empirical-research` — Principles-Anchored Empirical Investigation

Stress-test new asks and ideas against the project's `design-principles.md`, `project-goals.md`, and relevant skills using **real measurements and probes** before writing production code.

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

## Workflow
1. **Load project anchors (never skip):**
   - Run `run_cli project locate --repo .`.
   - Read `design-principles.md` and `project-goals.md` if present (if either is missing, note the gap explicitly and offer `/design-principles init` or `/project-goals init` afterward — do not invent fake principles).
   - Scan installed skills and existing repo utilities/tests to see whether the problem is already solved or constrained by existing architecture.
2. **Isolate 1–4 load-bearing assumptions:**
   - Separate what is already known from what could make the idea fail, violate a `P#` principle, or regress a subsystem metric in `project-goals.md`.
3. **Check every key assumption empirically (no armchair guessing):**
   - Run small, concrete, read-only or isolated probes: timed micro-benchmarks, throwaway scratch prototypes (cleaned up or kept strictly in scratch/tmp), primary official docs/source inspection, real API/CLI behavior tests, or git/runtime data queries.
   - Record exact commands, versions/commits, and raw observed numbers — never extrapolate unobserved behavior.
4. **Emit the decision brief:**
   - Scaffold via `run_cli project research-init --repo . --slug "<short-slug>" --title "<ask>"` (when neither `design-principles.md` nor `project-goals.md` exists yet, pass `--scope private` for shared/coworker repos or `--scope repo` explicitly).
   - Fill every section concisely: cite exact `P#` alignments/conflicts, affected subsystem metrics, the table of observed probes, an explicit `Not verified` list, and one clear verdict:
     - **`BUILD`** — aligns with principles/goals and probes confirm feasibility; state the minimal next slice.
     - **`ADAPT`** — viable only with a stated scope/design change; name the exact change.
     - **`SKIP`** — conflicts with durable principles, fails empirical probes, or doesn't move any project goal.
