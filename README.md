# pstack-evolve

A zero-dependency, multi-harness self-improvement toolkit and bounded cross-vendor code audit plugin built from a single Python 3.10+ stdlib core (`core/pstack_evolve/`) for **OpenAI Codex CLI (`0.178.0+`)** and **Antigravity** (with a Phase 2 stub adapter for Claude Code).

## What's Included

`scripts/build_plugins.py` deterministically vendors `core/` into two self-contained, dual-manifest plugins under `plugins/` and a native Codex marketplace at `.agents/plugins/marketplace.json`:

| Plugin | Codex ID | Antigravity Name | Invocation | Scope |
|---|---|---|---|---|
| `evolve` | `evolve@pstack-evolve` | `pstack-evolve` | 9 manual-only skills | Private workspace memory (`<= 500 B` pointer), `/taste`, cross-harness `/dream`, `/dream-review`, `/evolve-skill`, plus per-project `/design-principles`, `/project-goals`, `/empirical-research` |
| `audit-cap` | `audit-cap@pstack-evolve` | `pstack-audit-cap` | 1 model-invocable skill (`/audit-cap`) | Bounded 2-round cross-vendor audit loop, runtime vendor-independent Loop-Exit Arbiter, fail-closed `Not verified` / `Residue` (zero always-on `AGENTS.md` or rule bloat) |

### Skills

- **`/memory-init`** — Scaffolds an idempotent, private git memory repo (`~/Projects/.pstack-evolve/memory/` or `$PSTACK_MEMORY_DIR`), installs a `<= 500 B` pointer rule/block, stages one nightly scheduler, and runs a short setup interview.
- **`/memory-handoff`** — Captures a `<= 60`-line session handoff under `handoffs/`.
- **`/taste`** — Logs rejection rules as dated 1-line entries in `taste.md` (`log`), captures regression eval cases (`add-case`), runs cross-vendor editorial reviews returning `SHIP` / `FIX` / `START OVER` (`review`), and distills stale/duplicate rules (`distill`).
- **`/dream`** — Draft-only cross-harness transcript scanner across `~/Projects/*` and `inbox.md`. Deduplicates telemetry by `(date, harness)`, redacts secrets, and writes `<= 3` cited proposals to `proposed/YYYY-MM-DD.md` without modifying live memory, rules, or skills.
- **`/dream-review`** — Morning proposal triage (`approve` / `reject` / `benchmark` / `prune` recorded in `metrics/decisions.jsonl`), weekly hygiene cleanup, and 3-layer progress reports (`reports/YYYY-Www.md`).
- **`/evolve-skill`** — Eval-gated Karpathy keep-or-revert hill-climber with single-file edit locks, byte/cost budgets, and locked holdouts (Mode A personal evals + Mode B benchmark worktrees).
- **`/design-principles`** — Establishes, lints (`<= 80` lines, falsifiable tradeoffs), and evaluates durable per-project decision principles under `.agents/design-principles.md` (or `--private` in personal memory for shared repos).
- **`/project-goals`** — Defines, lints, and measures concrete project + per-subsystem success predicates backed by runnable verification commands under `.agents/project-goals.md` (or `--private`).
- **`/empirical-research`** — Evaluates new asks and ideas against the repo's principles, subsystem goals, and skills using real empirical probes before building, outputting a `BUILD` / `ADAPT` / `SKIP` brief.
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

Run `/memory-init` in Codex, or install the `<= 500 B` `AGENTS.md` pointer block, nightly scheduler, and optional adaptive swarm + automatic `audit-cap` orchestration (`<= 700 B` `AGENTS.md` block + `[agents] max_concurrent_threads_per_session = 6` in `config.toml`) from a local checkout:

```bash
# Memory pointer + nightly dream scheduler:
python3 scripts/install.py --harness codex --plugins evolve,audit-cap --bin-dir ~/.local/bin --write-pointer --write-schedule

# Opt-in automatic adaptive subagents (capped at 6) + automatic audit-cap on bare prompts:
python3 scripts/install.py --harness codex --plugins evolve,audit-cap --enable-auto-swarm --codex-max-threads 6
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

`judge_pair.py` enforces a fail-closed cross-vendor guard (refusing `--judge-vendor codex` on Codex runs) and supports `--judge-vendor gemini` (`agy-docker`) or `--judge-vendor claude` (`agy-docker` or standalone `claude`).

### Headline Empirical Results (`codex-3arm-pilot` & `codex-auto-ablation`)

Evaluated across `pilot-01..04` (`gpt-6.2-astra:xhigh`, isolated Docker runs, OS-isolated `gemini-4-neon-xhigh` blind pairwise verdicts — see **[`docs/results/codex-auto-ablation/REPORT.md`](docs/results/codex-auto-ablation/REPORT.md)** for the complete 4-arm/5-arm 40-verdict analysis and **[`docs/results/codex-3arm-pilot/REPORT.md`](docs/results/codex-3arm-pilot/REPORT.md)** for the initial 3-arm baseline):

| Arm | Prompt Trigger | Payload | 4-Arm Blind W–L | Win Rate | Head-to-Head | Holdouts | Wall Clock | Gross (`uncached`) | Audits |
|---|---|---|---:|---:|---|---:|---:|---:|---:|
| **`codex-auto-v2`** (`--enable-auto-swarm`) | **Bare prompt** | `690 B` `AGENTS.md` + `1` skill | **`10–2`** | **`83.3%`** | **`4–0` vs `audit-cap`, `3–1` vs `pstack`, `3–1` vs `vanilla`** | `72/80` (`90.0%`) | `57.9m` | `35.25M` (`1,112k`) | **`15`** |
| **`codex-audit-cap`** (`1` skill, 45 lines) | `$audit-cap:audit-cap` | `0 B` rule + `1` skill | `5–7` *(3-arm: `5–3`)* | `41.7%` | `0–4` vs `auto-v2`, **`3–1` vs `pstack`**, `2–2` vs `vanilla` | `71/80` (`88.8%`) | `60.3m` | `18.90M` (`366k`) | `7` |
| **`codex-pstack`** (`Bon99yun@bf874d1f`, `61` skills) | `$pstack:poteto-mode` | `0 B` rule + `61` skills (`357 KB`) | `5–7` *(3-arm: `4–4`)* | `41.7%` | `1–3` vs `auto-v2`, `1–3` vs `audit-cap`, `3–1` vs `vanilla` | `72/80` (`90.0%`) | **`29.8m`** | `38.07M` (`1,282k`) | `0` |
| **`codex-vanilla`** (`0` plugins) | Bare prompt | `0 B` | `4–8` *(3-arm: `3–5`)* | `33.3%` | `1–3` vs `auto-v2`, `2–2` vs `audit-cap`, `1–3` vs `pstack` | `71/80` (`88.8%`) | `37.7m` | **`7.21M`** (`365k`) | `0` |

- **Takeaway (Zero-bloat single-agent mode):** Thin `audit-cap` (`$audit-cap:audit-cap`, `0 B` `AGENTS.md`) beat 61-skill `Bon99yun/pstack-codex` **`3–1` head-to-head** with **`3.5x` fewer uncached tokens** (`1.004x` vanilla), the tightest diff on all 4 tasks, and `0` unsupported claims across all 8 blind checks.
- **Takeaway (Opt-in `--enable-auto-swarm` mode):** Adding a `690 B` gated `AGENTS.md` block + `[agents] max_concurrent_threads_per_session = 6` unlocks native adaptive subagents and automatic cross-vendor `audit-cap` on **100% bare prompts** — doubling the 4-arm win rate to **`10–2` (`83.3%`)** (`12–4` / `75.0%` in the 5-arm ablation), beating every other arm head-to-head (`4–0` vs `audit-cap`, `3–1` vs `pstack`, `3–1` vs `vanilla`) at **lower token spend than `pstack-codex`** (`35.25M` vs `38.07M`).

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
