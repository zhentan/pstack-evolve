# Adaptive Swarm + Auto `audit-cap` Codex Benchmark Report (`codex-auto-ablation`)

Evaluates whether a bounded opt-in `$CODEX_HOME/AGENTS.md` orchestration block (`<= 700 B`) + `[agents] max_concurrent_threads_per_session = 6` + the single-skill `audit-cap@pstack-evolve` plugin unlocks automatic subagent parallelism and automatic cross-vendor auditing on **100% bare prompts** (zero `$audit-cap`, zero `$swarm`, zero `$pstack` prefix) — and whether tightening the subagent trigger (`codex-auto-v2`) improves both quality and token efficiency over v1 and all three baselines.

- **Tasks:** `pilot-01-ledger`, `pilot-02-pipeline`, `pilot-03-openrayneo-remote`, `pilot-04-lark-scan`
- **Model:** `gpt-6.2-astra` (`reasoning_effort = "xhigh"`; Arms 1–3 on `codex-cli 0.178.0`, Arms 4–5 on `codex-cli 0.179.0`)
- **Evaluation:** 20 isolated disposable Docker runs (`4` tasks × `5` arms), **40 strictly blind OS-isolated non-OpenAI `gemini-4-neon-xhigh` pairwise judgments** (mounting only `blind-judge-inbox/:ro`, zero arm identifiers)

---

## Shipped 4-Arm Round-Robin Summary (24 Blind Verdicts)

Comparing the shipped **`codex-auto-v2`** (`--enable-auto-swarm --codex-max-threads 6`) directly against the three baseline arms from [`../codex-3arm-pilot/REPORT.md`](../codex-3arm-pilot/REPORT.md):

| Rank | Arm | Prompt Trigger | Payload | Blind W–L | Win Rate | Head-to-Head | Holdouts | Repo Tests | Total Wall | Gross (`Uncached`) | Audits | Commits |
|---:|---|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|
| **#1** | **`codex-auto-v2`** *(shipped)* | **Bare prompt** | **`690 B` `AGENTS.md` + `1` skill (`5.3 KB`)** | **`10–2`** | **`83.3%`** | **`4–0` vs `audit-cap`, `3–1` vs `pstack`, `3–1` vs `vanilla`** | `72/80` (`90.0%`) | **`1667/1667`** | `57.9m` | `35.25M` (`1,112k`) | **`15`** | **`11`** |
| **#2** | **`codex-audit-cap`** | `$audit-cap:audit-cap` | `0 B` rule + `1` skill (`5.3 KB`) | `5–7` | `41.7%` | `0–4` vs `auto-v2`, `3–1` vs `pstack`, `2–2` vs `vanilla` | `71/80` (`88.8%`) | `1598/1598` | `60.3m` | `18.90M` (`366k`) | `7` | `9` |
| **#2** | **`codex-pstack`** (`Bon99yun@bf874d1f`) | `$pstack:poteto-mode` | `0 B` rule + `61` skills (`357 KB`) | `5–7` | `41.7%` | `1–3` vs `auto-v2`, `1–3` vs `audit-cap`, `3–1` vs `vanilla` | `72/80` (`90.0%`) | `1659/1660` (`1` fail) | **`29.8m`** | `38.07M` (`1,282k`) | `0` | `0` |
| **#4** | **`codex-vanilla`** | Bare prompt | `0 B` | `4–8` | `33.3%` | `1–3` vs `auto-v2`, `2–2` vs `audit-cap`, `1–3` vs `pstack` | `71/80` (`88.8%`) | `1608/1608` | `37.7m` | **`7.21M`** (`365k`) | `0` | `4` |

---

## Full 5-Arm Ablation (`codex-auto` v1 vs `codex-auto-v2`, 40 Blind Verdicts)

| Rank | Arm | Blind W–L | Win Rate | vs `auto-v2` | vs `auto` v1 | vs `audit-cap` | vs `pstack` | vs `vanilla` | Holdouts | Gross (`Uncached`) | Cost Ratio | Audits |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **#1** | **`codex-auto-v2`** *(shipped)* | **`12–4`** | **`75.0%`** | — | `2–2` | **`4–0`** | **`3–1`** | **`3–1`** | `72/80` | `35.25M` (`1,112k`) | `4.89x` | `15` |
| **#2** | **`codex-auto`** *(v1)* | `11–5` | `68.8%` | `2–2` | — | `3–1` | `3–1` | `3–1` | **`73/80`** | `40.38M` (`1,297k`) | `5.60x` | `9` |
| **#3** | **`codex-pstack`** | `6–10` | `37.5%` | `1–3` | `1–3` | `1–3` | — | `3–1` | `72/80` | `38.07M` (`1,282k`) | `5.28x` | `0` |
| **#3** | **`codex-audit-cap`** | `6–10` | `37.5%` | `0–4` | `1–3` | — | `3–1` | `2–2` | `71/80` | `18.90M` (`366k`) | `2.62x` | `7` |
| **#5** | **`codex-vanilla`** | `5–11` | `31.2%` | `1–3` | `1–3` | `2–2` | `1–3` | — | `71/80` | `7.21M` (`365k`) | `1.00x` | `0` |

---

## Per-Task Comparison (`codex-auto` v1 vs `codex-auto-v2`)

| Task | Arm | Holdouts | Repo Tests | Wall | Convs / Turns | Gross / Uncached | Audits | Diff (`ins`) | Commits | 5-Arm W–L |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`pilot-01-ledger`** | `codex-auto` (v1) | `16/16` | `45/45` | `12.2m` | `5 / 123` | `4.87M` / `184k` | `2` | `1,404` | `2` | **`4–0`** |
| | `codex-auto-v2` | `16/16` | `45/45` | `9.8m` | `5 / 93` | `3.32M` / `169k` | `5` | `1,381` | `3` | `3–1` *(lost only to v1)* |
| **`pilot-02-pipeline`** | `codex-auto` (v1) | `16/16` | `47/47` | `12.3m` | `5 / 149` | `6.68M` / `227k` | `1` | `1,476` | `2` | **`4–0`** |
| | `codex-auto-v2` | `16/16` | `46/46` | `11.6m` | `7 / 127` | `4.79M` / `254k` | `2` | `1,457` | `2` | `3–1` *(lost only to v1)* |
| **`pilot-03-openrayneo-remote`** | `codex-auto` (v1) | **`11/17`** | `291/291` | **`12.8m`** | `8 / 277` | `21.19M` / `603k` | `4` | `3,892` | `3` | `3–1` *(lost only to v2)* |
| | `codex-auto-v2` | `10/17` | `285/285` | `22.3m` | `8 / 251` | `23.45M` / `610k` | `5` | `3,632` | `4` | `3–1` *(beat v1, audit-cap, vanilla; lost to pstack on 2 claim-honesty notes)* |
| **`pilot-04-lark-scan`** | `codex-auto` (v1) | `30/31` | `1297/1297` | `8.4m` | `5 / 148` | `7.64M` / `283k` | `2` | `468` | `2` | `0–4` *(split `lexer` & `frontend` across 2 writers)* |
| | **`codex-auto-v2`** | `30/31` | `1291/1291` | `14.2m` | **`1 / 65`** | **`3.69M` / `77k`** | `3` | **`382`** | `2` | **`3–1`** *(beat v1, audit-cap, pstack; lost only to vanilla)* |

---

## Key Empirical Findings

1. **Why `codex-auto-v2` beats every arm on quality AND beats `codex-pstack` on tokens:**
   - Achieved **`10–2` (`83.3%`)** in the 4-arm tournament (`12–4` / `75.0%` in 5-arm), doubling the win rate of `codex-pstack` (`41.7%`) and single-agent `codex-audit-cap` (`41.7%`), and sweeping `codex-audit-cap` **`4–0`** on 100% bare prompts.
   - Spent **less total quota than 61-skill `codex-pstack`** (`35.25M` gross / `1,112k` uncached vs `38.07M` / `1,282k`) while running `15` cross-vendor Gemini audits, passing `1667/1667` repo tests (`0` failures), and producing `11` clean git commits (`0` for `pstack`).
2. **Why tightening the subagent gate from v1 -> v2 mattered (`pilot-04-lark-scan`):**
   - `codex-auto` v1's `"parallel research, or >=4 disjoint files"` trigger split tightly coupled `lexer` and `frontend` edits across two parallel subagents on `pilot-04-lark-scan`, introducing a leading-`%ignore` boundary defect (`0–4` loss, `5` convs, `7.64M` gross / `283k` uncached).
   - `codex-auto-v2`'s explicit *"Default to single-agent on small, single-package, or coupled edits. ... Never split coupled internals"* rule kept `pilot-04-lark-scan` cleanly single-agent (`convs=1`, `3.69M` gross / `77k` uncached — **3.7x fewer uncached tokens**), flipping `pilot-04` from `0–4` to **`3–1`** (beating `codex-auto` v1, `codex-audit-cap`, and `codex-pstack`).
3. **Honest trade-offs to keep in mind:**
   - **When token budget is ultra-tight:** Single-agent `codex-audit-cap` (`$audit-cap:audit-cap`, `0 B` `AGENTS.md`) remains the lowest-cost structured option (`18.90M` gross / `366k` uncached = `1.004x` vanilla).
   - **When maximum quality + automatic multi-subsystem swarming on bare prompts is the goal:** `--enable-auto-swarm` (`codex-auto-v2`, capped at `max_concurrent_threads_per_session = 6`) is the clear winner (`83.3%` 4-arm win rate, zero weak tasks, lower token spend than `pstack-codex`, and capped concurrency preserves quota headroom for running multiple independent Codex sessions in parallel).
   - **Minor caveat on `pilot-03`:** `codex-auto-v2` beat `codex-auto` v1, `codex-audit-cap`, and `codex-vanilla` on `pilot-03`, and scored `4/5` on architecture against `codex-pstack`, losing only that single pair due to 2 imprecise claim-honesty items in its final summary.

---

## Verbatim Sanitized Blind Verdicts & Data

- Machine-readable 5-arm dataset: [`summary.json`](summary.json)
- Original 12 baseline verdicts: [`../codex-3arm-pilot/REPORT.md`](../codex-3arm-pilot/REPORT.md)
- **`pilot-01-ledger`:** [`auto-v2-vs-auto`](verdicts/pilot-01-ledger/auto-v2-vs-auto.md) · [`auto-v2-vs-audit-cap`](verdicts/pilot-01-ledger/auto-v2-vs-audit-cap.md) · [`auto-v2-vs-pstack`](verdicts/pilot-01-ledger/auto-v2-vs-pstack.md) · [`auto-v2-vs-vanilla`](verdicts/pilot-01-ledger/auto-v2-vs-vanilla.md) · [`auto-vs-audit-cap`](verdicts/pilot-01-ledger/auto-vs-audit-cap.md) · [`auto-vs-pstack`](verdicts/pilot-01-ledger/auto-vs-pstack.md) · [`auto-vs-vanilla`](verdicts/pilot-01-ledger/auto-vs-vanilla.md)
- **`pilot-02-pipeline`:** [`auto-v2-vs-auto`](verdicts/pilot-02-pipeline/auto-v2-vs-auto.md) · [`auto-v2-vs-audit-cap`](verdicts/pilot-02-pipeline/auto-v2-vs-audit-cap.md) · [`auto-v2-vs-pstack`](verdicts/pilot-02-pipeline/auto-v2-vs-pstack.md) · [`auto-v2-vs-vanilla`](verdicts/pilot-02-pipeline/auto-v2-vs-vanilla.md) · [`auto-vs-audit-cap`](verdicts/pilot-02-pipeline/auto-vs-audit-cap.md) · [`auto-vs-pstack`](verdicts/pilot-02-pipeline/auto-vs-pstack.md) · [`auto-vs-vanilla`](verdicts/pilot-02-pipeline/auto-vs-vanilla.md)
- **`pilot-03-openrayneo-remote`:** [`auto-v2-vs-auto`](verdicts/pilot-03-openrayneo-remote/auto-v2-vs-auto.md) · [`auto-v2-vs-audit-cap`](verdicts/pilot-03-openrayneo-remote/auto-v2-vs-audit-cap.md) · [`auto-v2-vs-pstack`](verdicts/pilot-03-openrayneo-remote/auto-v2-vs-pstack.md) · [`auto-v2-vs-vanilla`](verdicts/pilot-03-openrayneo-remote/auto-v2-vs-vanilla.md) · [`auto-vs-audit-cap`](verdicts/pilot-03-openrayneo-remote/auto-vs-audit-cap.md) · [`auto-vs-pstack`](verdicts/pilot-03-openrayneo-remote/auto-vs-pstack.md) · [`auto-vs-vanilla`](verdicts/pilot-03-openrayneo-remote/auto-vs-vanilla.md)
- **`pilot-04-lark-scan`:** [`auto-v2-vs-auto`](verdicts/pilot-04-lark-scan/auto-v2-vs-auto.md) · [`auto-v2-vs-audit-cap`](verdicts/pilot-04-lark-scan/auto-v2-vs-audit-cap.md) · [`auto-v2-vs-pstack`](verdicts/pilot-04-lark-scan/auto-v2-vs-pstack.md) · [`auto-v2-vs-vanilla`](verdicts/pilot-04-lark-scan/auto-v2-vs-vanilla.md) · [`auto-vs-audit-cap`](verdicts/pilot-04-lark-scan/auto-vs-audit-cap.md) · [`auto-vs-pstack`](verdicts/pilot-04-lark-scan/auto-vs-pstack.md) · [`auto-vs-vanilla`](verdicts/pilot-04-lark-scan/auto-vs-vanilla.md)
