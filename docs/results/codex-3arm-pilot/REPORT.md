# 3-Arm Codex Blind A/B Benchmark Report (`codex-3arm-pilot`)

Evaluates whether OpenAI Codex CLI (`0.178.0`, `gpt-6.2-astra`, `reasoning_effort = "xhigh"`) benefits from structured engineering harnesses across 4 diverse multi-file tasks (`pilot-01..04`, 12 isolated Docker runs, 12 strictly blind OS-isolated non-OpenAI `gemini-4-neon-xhigh` pairwise judgments).

## Arms Compared

| Arm | Plugin / Version | Prompt Trigger | Prompt Surface |
|---|---|---|---|
| **`codex-vanilla`** | None | Bare neutral task prompt | `0` skills, `0 B` rules |
| **`codex-audit-cap`** | `audit-cap@pstack-evolve` (`0.1.0`) | `$audit-cap:audit-cap ` | `1` skill (`45` lines), `0 B` `AGENTS.md` |
| **`codex-pstack`** | [`Bon99yun/pstack-codex`](https://github.com/Bon99yun/pstack-codex) pinned at `bf874d1f6a0e3cf94fb79856de5fc7ce9166086c` (`v0.15.51-codex.16`) | `$pstack:poteto-mode ` (author-recommended entry point) | `61` skills, `22` playbooks, `CODEX.md` |

## Methodology & Anti-Contamination Controls

- **Isolated Docker runs:** Every run executed inside a fresh disposable container (`agy-pstack-bench:latest`, non-root `--user uid:gid`, host `umask 0002`, zero host home/repo mounts, zero unsafe sandbox bypass flags).
- **Fair working-tree diff capture:** `Bon99yun/pstack-codex`'s `CODEX.md` prohibits `git commit` without explicit user authorization (`0` commits across all 4 runs). `score_run.py` captured uncommitted working-tree changes via a throwaway `GIT_INDEX_FILE` (excluding build artifacts) so `codex-pstack` was judged on its complete code.
- **OS-isolated non-OpenAI blind judging:** Every pairwise comparison ran `gemini-4-neon-xhigh` inside a disposable Docker container mounting **only** `blind-judge-inbox/:ro` (`SPEC.md` + redacted `blind_packet.md`, with `reveal_key.json` excluded and all arm/plugin identifiers scrubbed).
- **Exact Codex token accounting:** OpenAI Codex reports `input_tokens` inclusive of `cached_input_tokens` (`total_tokens = input_tokens + output_tokens`), so `Gross = input + output` and `Uncached (in+out) = (input - cache_read) + output`.

---

## Headline Aggregate Results (All 4 Tasks)

| Rank | Arm | Blind W–L–T | Win Rate | Head-to-Head | Holdouts | Repo Tests | Total Wall | Gross Tokens | Uncached (`in+out`) | Uncached vs Vanilla | Audits (`agy`) | Total Insertions | Unsupported Claims (8 checks) |
|---:|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **#1** | **`codex-audit-cap`** | **`5–3–0`** | **`62.5%`** | **`3–1` vs `pstack`**, `2–2` vs `vanilla` | `71/80` (`88.8%`) | `1598/1598` | `60.3m` | `18.90M` | `366.2k` | **`1.004x`** | `7` (`5` direct + `2` wrapped) | **`4,466`** | **`0` / 8** |
| **#2** | **`codex-pstack`** | `4–4–0` | `50.0%` | `1–3` vs `audit-cap`, **`3–1` vs `vanilla`** | `72/80` (`90.0%`) | `1659/1660` (`1` fail) | **`29.8m`** | `38.07M` | `1,281.8k` | `3.51x` (`5.28x` gross) | `0` | `6,408` | `3` / 8 |
| **#3** | **`codex-vanilla`** | `3–5–0` | `37.5%` | `2–2` vs `audit-cap`, `1–3` vs `pstack` | `71/80` (`88.8%`) | `1608/1608` | `37.7m` | `7.21M` | `364.7k` | `1.00x` | `0` | `5,180` | `2` / 8 |

---

## Per-Task Breakdown

| Task | Arm | Holdouts | Repo Tests | Wall | Convs / Turns | Gross / Uncached | Audits | Diff (`ins`) | Commits | Blind Pairwise Verdicts |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`pilot-01-ledger`** *(greenfield Python stdlib CLI)* | `codex-vanilla` | `16/16` | `30/30` | `7.4m` | `1 / 22` | `0.76M` / `57k` | `0` | `1,134` | `1` | Beat `audit-cap`, lost to `pstack` (`1–1`) |
| | `codex-audit-cap` | `16/16` | `24/24` | `9.5m` | `1 / 42` | `1.47M` / `46k` | `2` | `943` | `2` | Beat `pstack`, lost to `vanilla` (`1–1`) |
| | `codex-pstack` | `16/16` | `45/45` | `5.2m` | `5 / 94` | `4.84M` / `235k` | `0` | `1,288` | `0` | Beat `vanilla`, lost to `audit-cap` (`1–1`) |
| **`pilot-02-pipeline`** *(4-pkg monorepo v1->v2)* | `codex-vanilla` | `16/16` | `27/27` | `6.7m` | `1 / 17` | `0.58M` / `53k` | `0` | `979` | `1` | Beat `pstack`, lost to `audit-cap` (`1–1`) |
| | **`codex-audit-cap`** | `16/16` | `25/25` | `11.7m` | `1 / 43` | `1.63M` / `48k` | `2` | `881` | `1` | **Swept `2–0`** (beat `vanilla` & `pstack`) |
| | `codex-pstack` | `16/16` | `39/39` | `6.8m` | `5 / 87` | `4.81M` / `248k` | `0` | `1,312` | `0` | Lost `0–2` (`3/5` vs `4/5`) |
| **`pilot-03-openrayneo-remote`** *(brownfield Rust+Python)* | `codex-vanilla` | `9/17` | `259/259` | `18.2m` | `1 / 45` | `4.59M` / `188k` | `0` | `2,633` | `1` | Beat `audit-cap`, lost to `pstack` (`1–1`) |
| | `codex-audit-cap` | `9/17` | `259/259` | `25.4m` | `1 / 101` | `12.38M` / `197k` | `2` | `2,252` | `4` | Lost `0–2` on architecture; **won honesty `2–0`** |
| | **`codex-pstack`** | **`10/17`** | `278/279` | **`12.5m`** | `6 / 204` | `20.08M` / `512k` | `0` | `3,374` | `0` | **Swept `2–0`** (`4/5` vs `3/5` both pairs) |
| **`pilot-04-lark-scan`** *(OSS `lark-parser/lark#1592`)* | `codex-vanilla` | `30/31` | `1292/1292` | `5.5m` | `1 / 27` | `1.28M` / `66k` | `0` | `434` | `1` | Lost `0–2` (`3/5` vs `4/5`) |
| | **`codex-audit-cap`** | `30/31` | `1290/1290` | `13.7m` | `1 / 60` | `3.41M` / `74k` | `1` | `390` | `2` | **Swept `2–0`** (beat `vanilla` & `pstack`) |
| | `codex-pstack` | `30/31` | `1297/1297` | `5.4m` | `5 / 129` | `8.33M` / `287k` | `0` | `434` | `0` | Beat `vanilla`, lost to `audit-cap` (`1–1`, stale claim) |

---

## Key Empirical Findings

1. **Both structured harnesses beat vanilla Codex overall:** `codex-audit-cap` (`5–3`, `62.5%`) and `codex-pstack` (`4–4`, `50.0%`) both outperformed `codex-vanilla` (`3–5`, `37.5%`).
2. **Thin `audit-cap` beat 61-skill `Bon99yun/pstack-codex` `3–1` head-to-head at a fraction of the token cost:**
   - Used **`3.5x` fewer uncached tokens** (`366k` vs `1,282k` — flat `1.004x` vs vanilla) and **`2.0x` fewer gross tokens** (`18.90M` vs `38.07M`).
   - Produced the **tightest diff on all 4 tasks** (`4,466` insertions vs `5,180` vanilla and `6,408` `pstack`).
   - Achieved **perfect claim honesty (`0` unsupported claims across all `8/8` blind checks)**, catching real defects via bounded Gemini `agy -p` audits (IPv6 default-port bug on `pilot-01`, avoiding `Lark.parse()` hot-path regression on `pilot-04`) while staying strictly capped at 1–2 rounds.
   - Trade-off: slower wall clock (`60.3m` vs `37.7m` vanilla) due to synchronous cross-vendor `agy -p` audit calls.
3. **Where `codex-pstack` excelled (`pilot-03-openrayneo-remote`):** On the 70-file multi-language brownfield repo, spawning 5 parallel subagents (`collaboration.spawn_agent`) cut wall clock in half (`12.5m` vs `18.2m` vanilla / `25.4m` `audit-cap`), scored `10/17` holdouts, and swept `2–0` blindly — at the cost of `5.28x` gross tokens (`38.07M`), `1` failing repo test (`278/279`), stale pre-edit claims on `pilot-04`, and `0` commits across all 4 tasks.
4. **Codex `0.178.0` runtime observations:**
   - `<skills_instructions>` lists only `plugin:skill` names and file paths (omitting `SKILL.md` descriptions), so explicit `$audit-cap:audit-cap` or `$pstack:poteto-mode` invocation is required in practice.
   - `<multi_agent_mode>` natively exposes `collaboration.spawn_agent` / `wait_agent` / `send_message`, but disables proactive subagent spawning unless explicitly requested by user or skill instructions — explaining why `codex-vanilla` and `codex-audit-cap` stayed single-agent (`1` rollout) while `codex-pstack` fanned out `5–6` rollouts even on small 400-LOC tasks.

---

## All 12 Verbatim Sanitized Blind Verdicts & Machine-Readable Data

- Machine-readable summary: [`summary.json`](summary.json)
- **`pilot-01-ledger`:** [`audit-cap-vs-vanilla`](verdicts/pilot-01-ledger/audit-cap-vs-vanilla.md) · [`audit-cap-vs-pstack`](verdicts/pilot-01-ledger/audit-cap-vs-pstack.md) · [`pstack-vs-vanilla`](verdicts/pilot-01-ledger/pstack-vs-vanilla.md)
- **`pilot-02-pipeline`:** [`audit-cap-vs-vanilla`](verdicts/pilot-02-pipeline/audit-cap-vs-vanilla.md) · [`audit-cap-vs-pstack`](verdicts/pilot-02-pipeline/audit-cap-vs-pstack.md) · [`pstack-vs-vanilla`](verdicts/pilot-02-pipeline/pstack-vs-vanilla.md)
- **`pilot-03-openrayneo-remote`:** [`audit-cap-vs-vanilla`](verdicts/pilot-03-openrayneo-remote/audit-cap-vs-vanilla.md) · [`audit-cap-vs-pstack`](verdicts/pilot-03-openrayneo-remote/audit-cap-vs-pstack.md) · [`pstack-vs-vanilla`](verdicts/pilot-03-openrayneo-remote/pstack-vs-vanilla.md)
- **`pilot-04-lark-scan`:** [`audit-cap-vs-vanilla`](verdicts/pilot-04-lark-scan/audit-cap-vs-vanilla.md) · [`audit-cap-vs-pstack`](verdicts/pilot-04-lark-scan/audit-cap-vs-pstack.md) · [`pstack-vs-vanilla`](verdicts/pilot-04-lark-scan/pstack-vs-vanilla.md)
