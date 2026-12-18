---
name: memory-init
description: Scaffold the private workspace memory git repository, run a concise setup interview, install <=500 B pointer rules, and stage nightly dreaming.
disable-model-invocation: true
---

# `/memory-init` — Initialize Private Workspace Memory & Nightly Dreaming

Sets up your private local git memory repo (default `~/Projects/.pstack-evolve/memory/`, configurable via `--memory-dir` or `PSTACK_MEMORY_DIR`) and wires it across every `~/Projects/*` repository without adding bloat to global rules.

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

## Workflow

1. **Resolve paths:** Check `PSTACK_MEMORY_DIR` or default to `~/Projects/.pstack-evolve/memory` with `--projects-root "$HOME/Projects"`.
2. **Run deterministic scaffolder:**
   ```bash
   run_cli init \
     --memory-dir "${PSTACK_MEMORY_DIR:-$HOME/Projects/.pstack-evolve/memory}" \
     --projects-root "$HOME/Projects" \
     --seed-projects \
     --write-pointer \
     --write-schedule \
     --harnesses auto
   ```
   - Idempotent: never overwrites existing user Markdown files; creates private `0700` directories and `0600` files.
   - Installs `<= 500 B` global pointer rules per detected harness (`~/.gemini/config/rules/pstack-memory.md` on Antigravity; updates only the delimited `<!-- BEGIN pstack-evolve-memory --> ... <!-- END pstack-evolve-memory -->` block in `$CODEX_HOME/AGENTS.md` on Codex, preserving all user prose).
   - Stages one primary nightly scheduler (`~/.gemini/config/sidecars/pstack-evolve-dream/sidecar.json` without modifying `config.json`, or `~/.config/systemd/user/pstack-evolve-dream.{service,timer}` on Codex; pass `--schedule-format cron` to print a crontab line or `--schedule-harness codex|antigravity` to override).
3. **Optional concise interview (skip if files already filled):** Ask up to 3 short batches (max 10–15 high-leverage questions total; never dump 25 questions at once) to populate `me.md`, `voice.md`, `taste.md`, and `facts.md` under `<= 1` page each, then commit locally inside the private memory repo.
4. **Handoff for activation:** Never silently enable schedules or edit host configs.
   - If an Antigravity sidecar was staged, share `[Open Automations Dashboard](sidecar://dashboard)` so the user can enable `pstack-evolve-dream` themselves.
   - If Codex systemd units or a crontab line were returned in `schedules[].activation_hint`, print the exact activation command (for example `systemctl --user enable --now pstack-evolve-dream.timer`) so the user can enable it explicitly.

## Hard Constraints
- Never copy private memory files into public code repos.
- Never push the private memory repo to any remote without explicit user instruction.
- Never mutate host Antigravity `config.json` or Codex `auth.json`.
