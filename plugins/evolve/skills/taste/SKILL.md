---
name: taste
description: Capture rejections as 1-line taste rules, optionally turn failures into reusable eval cases, run cross-vendor editorial reviews (SHIP / FIX / START OVER), or distill recurring taste patterns.
disable-model-invocation: true
---

# `/taste` — Rejection-Driven Quality Bar & Cross-Vendor Editor

Maintain `<memory-dir>/taste.md` (`${PSTACK_MEMORY_DIR:-~/Projects/.pstack-evolve/memory}/taste.md`) as a sharp, low-bloat taste bar that prevents repeated mistakes.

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

## Modes

### 1. `/taste log "<reason>" [--eval-case <slug>]`
- Distill the rejection into **one concrete, falsifiable line** prefixed with today's date (`- YYYY-MM-DD: <rule>`).
- Append under `## Rejections & Lessons` in `<memory-dir>/taste.md`.
- Check line count: if `taste.md` exceeds 80 lines, propose merging/pruning redundant lines instead of blindly appending.
- If `--eval-case <slug>` is passed (or the user wants a regression case), run:
  ```bash
  run_cli add-case \
    --memory-dir "${PSTACK_MEMORY_DIR:-$HOME/Projects/.pstack-evolve/memory}" \
    --slug "<slug>" \
    --source-session "<session-or-manual>" \
    --failure-summary "<repro prompt or failure summary>" \
    --expected-behavior "<expected quality bar>"
  ```
- Commit the update locally in the private memory git repo (never push).

### 2. `/taste review <file|diff|text>`
- Read `<memory-dir>/taste.md` and `<memory-dir>/voice.md` (if present).
- Run an independent cross-vendor read-only editorial review (from Codex prefer read-only `agy -p` or `claude -p`; from Antigravity/Claude prefer `codex exec -s read-only`; if no second vendor CLI is available, run a fresh-context fallback and disclose that explicitly) grading ONLY against `taste.md` + `voice.md`.
- Output one strict verdict: **`SHIP`** | **`FIX`** | **`START OVER`**, quoting the exact offending line(s) and the exact broken rule without rewriting the artifact unless asked.

### 3. `/taste distill`
- Inspect `taste.md`, `metrics/decisions.jsonl`, and `proposed/archive/` decisions to identify recurring implicit rules or duplicate/stale rules to prune. Present a compact diff for explicit approval.
