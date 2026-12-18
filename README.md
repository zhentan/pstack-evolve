# pstack-evolve

A zero-dependency, multi-harness self-improvement toolkit and bounded cross-vendor code audit plugin built from a single Python 3.10+ stdlib core (`core/pstack_evolve/`) for **OpenAI Codex CLI (`0.178.0+`)** and **Antigravity** (with a Phase 2 stub adapter for Claude Code).

## What's Included

`scripts/build_plugins.py` deterministically vendors `core/` into two self-contained, dual-manifest plugins under `plugins/` and a native Codex marketplace at `.agents/plugins/marketplace.json`:

| Plugin | Codex ID | Antigravity Name | Invocation | Scope |
|---|---|---|---|---|
| `evolve` | `evolve@pstack-evolve` | `pstack-evolve` | 6 manual-only skills | Private workspace memory (`<= 500 B` pointer), `/taste`, cross-harness `/dream`, `/dream-review`, `/evolve-skill` |
| `audit-cap` | `audit-cap@pstack-evolve` | `pstack-audit-cap` | 1 model-invocable skill (`/audit-cap`) | Bounded 2-round cross-vendor audit loop, runtime vendor-independent Loop-Exit Arbiter, fail-closed `Not verified` / `Residue` (zero always-on `AGENTS.md` or rule bloat) |

### Skills

- **`/memory-init`** — Scaffolds an idempotent, private git memory repo (`~/Projects/.pstack-evolve/memory/` or `$PSTACK_MEMORY_DIR`), installs a `<= 500 B` pointer rule/block, stages one nightly scheduler, and runs a short setup interview.
- **`/memory-handoff`** — Captures a `<= 60`-line session handoff under `handoffs/`.
- **`/taste`** — Logs rejection rules as dated 1-line entries in `taste.md` (`log`), captures regression eval cases (`add-case`), runs cross-vendor editorial reviews returning `SHIP` / `FIX` / `START OVER` (`review`), and distills stale/duplicate rules (`distill`).
- **`/dream`** — Draft-only cross-harness transcript scanner across `~/Projects/*` and `inbox.md`. Deduplicates telemetry by `(date, harness)`, redacts secrets, and writes `<= 3` cited proposals to `proposed/YYYY-MM-DD.md` without modifying live memory, rules, or skills.
- **`/dream-review`** — Morning proposal triage (`approve` / `reject` / `benchmark` / `prune` recorded in `metrics/decisions.jsonl`), weekly hygiene cleanup, and 3-layer progress reports (`reports/YYYY-Www.md`).
- **`/evolve-skill`** — Eval-gated Karpathy keep-or-revert hill-climber with single-file edit locks, byte/cost budgets, and locked holdouts (Mode A personal evals + Mode B benchmark worktrees).
- **`/audit-cap`** — Opt-in bounded cross-vendor verification loop: Round 1 full audit with live test evidence on `stdin` -> Round 2 post-fix invariant audit -> vendor-independent triage-only Loop-Exit Arbiter (`REAL_BLOCKER` vs `SYNTHETIC_LIMITATION`, non-downgrade, anti-over-hardening, fast-exit on zero blockers, max 1 scoped post-Arbiter diff check). Codex primary pipes to read-only `agy -p` / `claude -p`; Antigravity/Claude primary pipes to `codex exec -s read-only`.

---

## Installation

### OpenAI Codex CLI (`0.178.0+`)

Native 1-command marketplace install (zero build step):

```bash
codex plugin marketplace add zhentan/pstack-evolve
codex plugin add evolve@pstack-evolve
# Optional model-invocable cross-vendor audit loop:
codex plugin add audit-cap@pstack-evolve
```

Run `/memory-init` in Codex, or install the `<= 500 B` `AGENTS.md` pointer block and nightly scheduler from a local checkout:

```bash
python3 scripts/install.py --harness codex --plugins evolve,audit-cap --bin-dir ~/.local/bin --write-pointer --write-schedule
```

Codex home resolution follows: `--codex-dir` > `--codex-account <profile>` > `$CODEX_HOME` > `codex-account path` > `~/.codex`.

### Antigravity

```bash
python3 scripts/install.py --harness antigravity --plugins evolve,audit-cap --bin-dir ~/.local/bin
```

`scripts/install.py` validates each bundle with `agy plugin validate --strict --json`, atomically upgrades `pstack-evolve` in place under `~/.gemini/config/plugins/` (installing `pstack-audit-cap` alongside it), and never mutates host `config.json`. Add `--write-pointer --write-schedule` to write `~/.gemini/config/rules/pstack-memory.md` (`<= 500 B`, `0600`) and stage the `pstack-evolve-dream` sidecar.

### Dual-Harness Install (`--harness all`)

```bash
python3 scripts/install.py --harness all --plugins evolve,audit-cap --bin-dir ~/.local/bin --write-pointer --write-schedule
```

Under `--harness all`:
- **Dual `<= 500 B` pointers:** Writes standalone `~/.gemini/config/rules/pstack-memory.md` and updates only the delimited `<!-- BEGIN pstack-evolve-memory --> ... <!-- END pstack-evolve-memory -->` marker block inside `$CODEX_HOME/AGENTS.md`, preserving all surrounding user prose.
- **Single-scheduler coordination:** Enables **one** nightly scheduler by default (preferring Antigravity's `pstack-evolve-dream` sidecar when Antigravity is present so a single nightly run scans both harnesses, or pass `--schedule-harness codex` to write user `systemd` units under `~/.config/systemd/user/` or `--schedule-format cron` to print a `crontab` entry).
- **Telemetry deduplication:** `metrics/daily_telemetry.jsonl` deduplicates rows by `(date, harness)` so scanning from both harnesses never double-counts.

---

## Cross-Harness `/dream` & `/evolve-skill`

### Unified Cross-Harness `/dream`

`pstack-evolve dream --harnesses auto --projects-root "$HOME/Projects"` (or `python3 plugins/evolve/lib/pstack_evolve/cli.py dream --harnesses auto --projects-root "$HOME/Projects"` if `--bin-dir ~/.local/bin` was omitted) merges signals from all detected harnesses:
- **Antigravity:** Queries project metadata (`~/.gemini/config/projects/*.json`) and loopback-only `ConversationService/ListConversations` (`ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`). When run offline (e.g., from Codex or a standalone `systemd` timer), it records `partial_discovery: true` rather than globbing `~/.gemini/antigravity/brain/*/`.
- **Codex:** Scans `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl` read-only (`O_NOFOLLOW`, zero SQLite writes), filtered strictly by `session_meta.payload.cwd` under `projects_root`, excluding dot-dirs, `/tmp`, `blind-judge-inbox`, `memory_dir`, and its own nightly dream rollouts (`PSTACK_EVOLVE_DREAM_RUN=1`).

### Eval-Gated `/evolve-skill` (Mode A + Mode B)

- **Mode A (`run-personal`):** Hill-climbs `<memory-dir>/skills/<name>/SKILL.md` against `<memory-dir>/evals/<name>/{cases,holdout_cases,grader.md}` under a single-file edit lock, byte caps (`--max-step-bytes`, `--max-total-bytes`), cost ratio cap (`--max-cost-ratio 1.25`), `KEEP (PRUNE)` rewards for shorter parity skills, and locked `holdout_cases/` (`OVERFIT_WARNING`). Fails closed on single-vendor hosts unless `--grader-cmd` or explicit `--allow-same-vendor-grader` is passed.
- **Mode B (`init` / `commit-candidate` / `decide` / `finalize`):** Runs in a dedicated git worktree against a single file under `--target-prefix` (with optional `--restore-cmd`), evaluating dev tasks (`pilot-01-ledger`, `pilot-02-pipeline`) and gating final promotion on locked holdouts (`pilot-03-openrayneo-remote`, `pilot-04-lark-scan`).

---

## 3-Arm Codex Blind A/B Benchmark

Phase 1 includes a Dockerized 3-arm Codex benchmark suite ([`benchmarks/specs/codex-3arm-pilot.json`](benchmarks/specs/codex-3arm-pilot.json)) comparing:

1. **`codex-vanilla`** — bare `codex exec`, zero plugins
2. **`codex-audit-cap`** — Codex + self-contained `plugins/audit-cap` (`zero-claude` profile providing `agy -p` as 3rd-vendor auditor)
3. **`codex-pstack`** — Codex + [`Bon99yun/pstack-codex`](https://github.com/Bon99yun/pstack-codex) pinned to an explicit commit SHA via `--codex-marketplace-plugin`

Every container runs with `-s workspace-write`, `[sandbox_workspace_write] network_access = true`, host `umask` parity, credential scrubbing, and zero unsafe sandbox bypass flags.

```bash
# 1. Build the benchmark image and verify OAuth / Codex credentials
python3 benchmarks/docker_bench.py build
python3 benchmarks/docker_bench.py auth-init
python3 benchmarks/docker_bench.py auth-status --require-codex

# 2. Pin Bon99yun/pstack-codex SHA in benchmarks/specs/codex-3arm-pilot.json, then run:
python3 benchmarks/docker_bench.py run-suite \
  --spec benchmarks/specs/codex-3arm-pilot.json \
  --tasks-dir <path-to-tasks> \
  --concurrency 2

# 3. Grade pairs with an OS-isolated non-OpenAI blind judge (mounts ONLY blind-judge-inbox/:ro)
python3 benchmarks/judge_pair.py \
  --run-a <run_a_dir> --run-b <run_b_dir> \
  --task-dir <task_id> --tasks-dir <path-to-tasks> \
  --out-dir <pair_dir> --judge-vendor gemini

# 4. Unblind completed verdicts and aggregate the 3-arm summary
python3 benchmarks/summarize_suite.py --pair-dir <pair1> --pair-dir <pair2> --out summary.md
```

`judge_pair.py` enforces a fail-closed cross-vendor guard (refusing `--judge-vendor codex` on Codex runs) and supports `--judge-vendor gemini` (`agy-docker`) or `--judge-vendor claude` (`agy-docker` or standalone `claude`). Phase 2 Layer-3 `pstack` work for Codex is data-gated on `codex-pstack` beating both `codex-vanilla` and `codex-audit-cap` blindly without regressing holdouts or exceeding `1.25x` cost.

---

## Development & Verification

After editing anything under `core/`, regenerate and drift-check the committed plugin bundles before running tests:

```bash
python3 scripts/build_plugins.py
python3 scripts/build_plugins.py --check
python3 -W error -m unittest discover -s tests -p "test_*.py" -v
```

## License

MIT License — see [`LICENSE`](LICENSE) and third-party attributions in [`NOTICE`](NOTICE).
