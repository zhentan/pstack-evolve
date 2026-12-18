---
name: audit-cap
description: Run a bounded 2-round cross-vendor code audit loop with live test evidence on stdin, post-fix invariant checks, a runtime vendor-independent Loop-Exit Arbiter, and fail-closed verification honesty. Use on substantial multi-file changes, refactors, or explicit /audit-cap requests; skip on trivial 1-line fixes or non-code tasks.
---

# `/audit-cap` — Bounded Cross-Vendor Audit Loop & Loop-Exit Arbiter

Enforce a disciplined, bounded cross-vendor verification loop (maximum 2 full audit rounds + merged Loop-Exit Arbiter + at most 1 scoped post-Arbiter diff check) with fail-closed honesty and zero speculative ceremony.

## Cross-Vendor Auditor Selection (Symmetric by Host Harness)

Pick an independent non-author vendor CLI in **read-only** mode (never pass unsafe sandbox bypass flags):
- **When running in Codex (OpenAI author):** pipe spec, line-numbered diff, and live test output on `stdin` to read-only `agy -p` (non-OpenAI model configured on host) or read-only `claude -p`.
- **When running in Antigravity or Claude:** pipe spec, line-numbered diff, and live test output on `stdin` to `codex exec -s read-only` (or another configured non-author vendor).
- **No hardcoded unavailable slugs:** Never hardcode vendor model slugs absent from user configuration. If no second-vendor CLI is installed/authenticated, run a fresh-context same-vendor audit as fallback and **explicitly disclose the same-vendor fallback under `Not verified`**.

## Bounded Audit Loop

1. **Round 1 — Full Independent Audit + Live Test Evidence:**
   - Run the project's relevant test suite and checks **live** in the primary workspace first (so read-only auditors such as `codex exec -s read-only` are not blinded by blocked tempdirs, write restrictions, or loopback sockets).
   - Pipe the **live test output**, spec/requirements, and line-numbered diff on **stdin** to the independent cross-vendor auditor for a full audit.
   - Fix all valid findings. If Round 1 returns `PASS` with zero findings, stop the audit loop and ship.

2. **Round 2 — Post-Fix Invariant Audit (Not Blind Diff-Only):**
   - Re-run live tests after Round 1 fixes.
   - Audit Round 1 fixes **and** check post-fix invariants across every file modified in Round 1 (for example: reader/writer `LOCK_SH`/`LOCK_EX` symmetry, global lock ordering, write/`fsync`/rollback/truncation completeness, lockfile/target aliasing, symlink/`O_NOFOLLOW` containment, and sibling error paths) against the spec — without opening unrelated synthetic fuzz classes outside those files.
   - If Round 2 returns `PASS`, stop the audit loop and ship.

3. **Merged Loop-Exit Arbiter at Round 2 (Hard Ceiling — Never Launch Round 3/4 Full Audits):**
   - If Round 2 leaves open findings, do **not** start another full audit round.
   - Spawn **one** runtime vendor-independent **Loop-Exit Arbiter** (a different vendor from the implementer/fixer's actual runtime model — e.g., `agy -p` / `claude -p` when Codex implemented/fixed, or `codex exec -s read-only` when Antigravity/Claude implemented/fixed) in strict **triage-only mode** (never hunting for new bugs) to classify every remaining item as:
     - `REAL_BLOCKER`: fix once in a single consolidated pass.
     - `SYNTHETIC_LIMITATION` (or `DUPLICATE`): document under `Residue` and exit.
   - **Non-downgrade rule:** Never downgrade real data-loss, durability (`fsync`/rollback/truncation), concurrency/locking symmetry, or security/aliasing defects to `SYNTHETIC_LIMITATION`.
   - **Anti-over-hardening guardrail:** Do not harden past the spec in ways that break valid callers (for example, rejecting legitimate writes into sticky `/tmp`, requiring `O_RDONLY` on search-only `0111` ancestor directories, or rejecting documented legacy inputs).

4. **Fast-exit on zero blockers vs Single Scoped Post-Arbiter Diff Check:**
   - **Fast-exit on zero `REAL_BLOCKER`s:** If the Loop-Exit Arbiter classifies **zero** `REAL_BLOCKER` findings (every remaining item is `SYNTHETIC_LIMITATION` or `DUPLICATE`), skip any post-Arbiter edit and skip any post-Arbiter diff check, document the residue under `Residue`, and exit immediately.
   - **Max 1 Scoped Post-Arbiter Diff Check:** Whenever `>= 1` `REAL_BLOCKER` is patched post-Arbiter, run **at most one** scoped read-only diff check (`git diff <pre-arbiter>..HEAD`, confirming only the patched blockers and zero regressions) and re-run live tests before declaring `PASS`. Never chain additional full audit cycles; if that scoped check still finds a defect, apply a minimal targeted fix + re-run live tests or escalate to the user.

## Fail-Closed Verification & Reporting Honesty

- Cite only test counts, timings, and exit-0 commands directly observed at the reported HEAD (never mask a failing command behind an unguarded pipe).
- Never claim an audit round ("all Round 1/2 findings fixed at `<sha>`") is closed unless a subsequent audit or check at that commit returned `PASS`; otherwise state exact remaining findings.
- End every final summary with concise **`Not verified`** (untested external surfaces such as live third-party HTTPS/hardware, or same-vendor fallback disclosure) and **`Residue`** (Arbiter-classified `SYNTHETIC_LIMITATION`s or parked follow-ups).
