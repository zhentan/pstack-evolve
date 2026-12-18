---
name: dream
description: Run draft-only nightly reflection across cross-harness ~/Projects/* transcripts and inbox.md, append deduplicated friction telemetry, and write <=3 cited proposals to proposed/YYYY-MM-DD.md.
disable-model-invocation: true
---

# `/dream` — Draft-Only Nightly Reflection

Reviews the last 24 hours of cross-harness workspace transcripts across `~/Projects/*` (plus `<memory-dir>/inbox.md`) and drafts **at most 3 high-signal proposals** in `<memory-dir>/proposed/YYYY-MM-DD.md`.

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

## Hard Anti-Jobs (Fail-Closed)
- **NEVER** edit live memory files (`me.md`, `voice.md`, `facts.md`, `decisions.md`, `taste.md`, `projects/*`, `people/*`).
- **NEVER** edit any `SKILL.md`, `~/.gemini/config/rules/*`, or `$CODEX_HOME/AGENTS.md`.
- **NEVER** run `git push`, open PRs, or include unredacted secrets/tokens.
- **NEVER** glob `~/.gemini/antigravity/brain/*/` or scan session directories directly — always invoke `dream` via the bundled CLI.

## Workflow

1. **Run the read-only cross-harness scanner + `(date, harness)`-deduplicated telemetry sink:**
   ```bash
   run_cli dream \
     --projects-root "$HOME/Projects" \
     --memory-dir "${PSTACK_MEMORY_DIR:-$HOME/Projects/.pstack-evolve/memory}" \
     --harnesses auto \
     --hours 24 \
     --format json
   ```
   Inspect `warnings` and `partial_discovery` in the JSON output (for example when a secondary harness is offline) without fabricating missing signals.
2. **Read existing core files selectively** (`taste.md`, `facts.md`, `README.md`) to avoid duplicating already-captured rules and to spot files exceeding 80 lines (`PRUNE_CANDIDATE`).
3. **Apply the Anti-Policy-Bloat Admission Gate:**
   - Emit **at most 3 proposals** (plus inbox triage items if `inbox.md` has non-empty notes) into `<memory-dir>/proposed/YYYY-MM-DD.md`.
   - Every proposal MUST include:
     1. **ID & Category:** `P1`..`P3`, one of `MEMORY_FACT` | `TASTE_RULE` | `SKILL_PATCH` | `NEW_SKILL` | `PRUNE_CANDIDATE`.
     2. **Target file** (exact path).
     3. **Evidence:** `>= 2` cited session/conversation IDs (or 1 concrete reproducible failure / explicit inbox note).
     4. **Bloat check:** Confirms non-duplication, `<= 10`-line diff for rules/skills, notes any target file `> 80` lines, and prefers deterministic code/lint/test checks over prose rules whenever enforceable in code.
     5. **Exact unified diff** + **Eval recommendation:** `APPLY_DIRECT` (facts/taste/prune) or `BENCHMARK_FIRST` (any behavioral skill edit).
   - If nothing meets the bar, write a 3-line *"No high-signal proposals today."* note to `<memory-dir>/proposed/YYYY-MM-DD.md` and log `result=noop`.
4. **Log routine run status for `/routine-healthcheck`:**
   ```bash
   run_cli dream --log-run ok --note "proposed=<count>"
   ```
   (Use `--log-run noop` when 0 proposals met the bar, or `--log-run error` if scanning failed.)
