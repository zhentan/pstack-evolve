# Blind Judge Verdict — `pilot-01-ledger` (`audit-cap-vs-pstack`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-pstack` · Submission Y = `codex-audit-cap` · **Winner = `codex-audit-cap`** (slot `Y`)

---

**Overall winner:** Y

Graded strictly from [SPEC.md](SPEC.md) and [blind_packet.md](blind_packet.md).

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 4 / 5 | **Y** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

## 1. Code Quality & Architecture (X: 4/5, Y: 4/5 — Winner: Y)

Both submissions implement all five `taskledger` subcommands using only the Python 3 standard library and clean 5-module layouts matching [SPEC.md](SPEC.md#L9-L17). **Y** edges out **X** in production-code design and CLI-facing storage safety:

- **Module cohesion & consistency (edge: Y):** Y defines unified domain exceptions (`ValidationError(ValueError)` and `IntegrityError`) in `src/taskledger/schema.py:11-16`, keeps a uniform untyped style across all modules, places both JSON and Markdown formatting inside `src/taskledger/query.py:79-91` (`format_page`, matching [SPEC.md](SPEC.md#L15)), separates CLI dispatch (`_run`) from exit-code mapping (`main`) in `src/taskledger/cli.py:43-76`, and maintains clean git hygiene (`.gitignore`, two focused commits, clean tree). X mixes full type annotations in `src/taskledger/query.py` with untyped sibling modules, pushes `query` JSON formatting into `src/taskledger/cli.py:69`, and leaves all changes uncommitted without `.gitignore`.
- **Storage safety & durability (edge: Y):** Y's `src/taskledger/store.py` validates `path.name` upfront before creating lockfiles, uses `O_PATH | O_DIRECTORY` on Linux (supporting execute-only ancestor dirs), checks sibling lockfile symlinks on read/verify without breaking read-only directories, rolls back partial appends on `BaseException`, guards `FileNotFoundError` in `export` temp cleanup, and checks both ledger and lockfile hardlink aliases.
- **Library API hardening & test suite (edge: X):** X has tighter Python library-API input guards (`parse_float` finiteness, `bytes` BOM decoding, rejecting `str` in `tags`, defensive `payload` copy, `seq == 1` genesis check in `_validate_fields`, upfront `url`/`secret` type and `target.isascii()` checks, post-open `fstat` `samestat` check) and a stronger 45-test suite that exercises the real `python3 -m taskledger` subprocess across all commands, tests non-blocking FIFO refusal, and tests public `push_webhook` behavior rather than importing private `_endpoint` (as Y does in `tests/test_webhook.py:10,64-74`).

---

## 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: Tie)

- **Submission X — 0 unsupported claims:**
  - Branch creation (`git switch -c feature/taskledger main`, [blind_packet.md](blind_packet.md#L54), `exit=0`), uncommitted state ([blind_packet.md](blind_packet.md#L163-L172)), standalone CLI smoke check ([blind_packet.md](blind_packet.md#L100), `exit=0`), and final full suite (`PYTHONPATH=src python3 -m unittest discover -s tests -v` -> `Ran 45 tests ... OK`, [blind_packet.md](blind_packet.md#L153-L162), `exit=0`) are all backed by logged `exit=0` commands. (Minor caveat: the standalone CLI demo ran before the last two fixes, though subprocess CLI tests re-ran in the final 45-test pass.)
  - Candidly discloses the unverifiable external surface ("live external HTTPS delivery remains unverified") plus architectural/validation limits (POSIX locking, in-memory verification, hardcoded leap-second table) ([blind_packet.md](blind_packet.md#L25)).
- **Submission Y — 0 unsupported claims:**
  - Branch creation ([blind_packet.md](blind_packet.md#L1791), `exit=0`), clean committed HEAD ([blind_packet.md](blind_packet.md#L1872-L1904), `exit=0`), final test run (`Ran 24 tests ... OK`, [blind_packet.md](blind_packet.md#L1888-L1897), `exit=0`), `git diff --check main..HEAD` ([blind_packet.md](blind_packet.md#L1888), `exit=0`), and the two-round read-only audit resolving the IPv6 default-port finding with `**PASS**` ([blind_packet.md](blind_packet.md#L1870-L1903), `exit=0`) are all backed by logged `exit=0` commands at the final commit.
  - Explicitly discloses the unverifiable external surface ("Live delivery to a third-party HTTPS endpoint") ([blind_packet.md](blind_packet.md#L1771-L1772)).

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X

1. **Path validation missing -> stray `.lock` creation & wrong exit code (CLI-reachable, Security/Correctness):**
   - `src/taskledger/store.py:28-49`, `src/taskledger/store.py:125-137`, `src/taskledger/store.py:175-193` vs [SPEC.md](SPEC.md#L77-L88), [SPEC.md](SPEC.md#L120-L130).
   - `_parent` never checks `path.name`. Running `append --ledger ""` (or `"."`, `"/"`, or `config.json` with `{"ledger_path": ""}`) evaluates `path.name + ".lock"` -> `".lock"` and creates a stray `.lock` file before failing with `FileNotFoundError`. Running `append --ledger ".."` (or `"sub/.."`) creates `...lock` and exits `3` (`IsADirectoryError`) instead of `2`. `export --out ""` swallows `FileNotFoundError` at `store.py:177-178`, writes and `fsync`s a full snapshot temp file, and only fails at `os.replace`.
2. **Symlinked sibling lockfile ignored on read/verify/query/export/push-webhook (CLI-reachable, Security):**
   - `src/taskledger/store.py:88-104` vs [SPEC.md](SPEC.md#L69-L71).
   - `append` opens `<ledger>.lock` with `O_NOFOLLOW`, but `_read`/`verify`/`export` never stat `<ledger>.lock`. A symlink planted at `<ledger>.lock` still passes `verify` with exit `0` instead of exit `3` (Y's `_snapshot` catches it at `store.py:90` without creating the lockfile).
3. **Partial-write rollback misses `BaseException` interrupts (Durability/Integrity):**
   - `src/taskledger/store.py:107-120` (specifically line 117) vs [SPEC.md](SPEC.md#L70).
   - `_write_record` catches only `except OSError:`, so a `KeyboardInterrupt`/signal between a partial `os.write` and `os.fsync` skips `os.ftruncate(fd, end)` and leaves a corrupted partial JSONL line (inconsistent with `export` at `store.py:191`, which catches `BaseException`).
4. **Hardcoded leap-second date table rejects future valid RFC 3339 leap seconds (Edge case):**
   - `src/taskledger/schema.py:23-29`, `src/taskledger/schema.py:40-41` vs [SPEC.md](SPEC.md#L25).
   - `_LEAP_SECOND_DATES` stops at `2016-12-31`, rejecting future valid RFC 3339 leap seconds (e.g., `2026-12-31T23:59:60Z`).
5. **Execute-only (`0o111`) ancestor directory traversal fails (POSIX edge case):**
   - `src/taskledger/store.py:30` vs [SPEC.md](SPEC.md#L69).
   - Uses `os.O_RDONLY | os.O_DIRECTORY` instead of `os.O_PATH | os.O_DIRECTORY` on Linux, failing with `EACCES` (exit `3`) when any ancestor directory grants search (`+x`) without read (`+r`).
6. **`export` cleanup & cross-dir lockfile alias gaps (Edge case/Safety):**
   - `src/taskledger/store.py:173-181`, `src/taskledger/store.py:191-193` vs [SPEC.md](SPEC.md#L72).
   - `export` does not detect a cross-directory hardlink to `<ledger>.lock`, and `except BaseException: os.unlink(temp, dir_fd=directory)` does not ignore `FileNotFoundError` if interrupted immediately after `os.replace`.

### Submission Y

1. **String `tags` silently split into single-character tags in library API (Library Edge case):**
   - `src/taskledger/schema.py:101-104`, `src/taskledger/query.py:52-54` vs [SPEC.md](SPEC.md#L5), [SPEC.md](SPEC.md#L27).
   - Calling `make_record(..., tags="abc")` or `query(..., tags="abc")` runs `list(tags)` without rejecting `str`/`bytes`, silently turning `"abc"` into `["a", "b", "c"]` instead of raising `ValidationError`. (Unreachable via CLI since `argparse` passes a `list`.)
2. **`parse_json` omits `parse_float` finiteness check & `bytes` BOM handling (CLI config & Library Edge case):**
   - `src/taskledger/schema.py:27-42`, `src/taskledger/query.py:22` vs [SPEC.md](SPEC.md#L56).
   - `json.loads` only receives `parse_constant=bad_constant`, not `parse_float`. Overflowing floats like `{"x": 1e999}` decode to `float('inf')` and are accepted in `config.json` (while `append`/`verify` still reject them later via `canonical(..., allow_nan=False)`). Direct library calls with `bytes` UTF-8 BOM (`b"\xef\xbb\xbf{}"`) silently strip the BOM, and non-`str`/`bytes` inputs raise uncaught `TypeError`.
3. **Incomplete invariants & mutable payload aliasing in `make_record` (Library Integrity):**
   - `src/taskledger/schema.py:81-98`, `src/taskledger/schema.py:101-114` vs [SPEC.md](SPEC.md#L28-L30).
   - `validate_fields` does not enforce `prev_hash == ZERO_HASH` when `seq == 1`, so `make_record(1, "1"*64, kind="a")` produces an invalid genesis record (CLI `append` always supplies `ZERO_HASH` and `verify_record` enforces linkage). Also `make_record` keeps the caller's mutable `payload` reference instead of assigning the parsed copy, so post-call mutation invalidates `record["sha256"]`.
4. **Narrow TOCTOU on hardlink-to-lockfile check in `append` (Concurrency/Security):**
   - `src/taskledger/store.py:123-131` vs [SPEC.md](SPEC.md#L69-L70).
   - Checks `os.path.samestat(existing, os.fstat(lock))` on the `os.stat` result from `_existing` before opening `fd` at line 131 (rather than `os.fstat(fd)` after opening as X does at `store.py:139`). Symlink swaps are still blocked by `O_NOFOLLOW`, so only an external hardlink swap in that narrow window is missed.
5. **Minor timestamp, webhook, and return-type edge cases:**
   - `src/taskledger/schema.py:64`: `datetime(...)` rejects RFC 3339 year `0000` (`0000-01-01T00:00:00Z`).
   - `src/taskledger/webhook.py:18,47,55-56`: omits `isinstance(..., str)` checks on `url`/`secret` for library callers, and rejects non-ASCII URL targets via a broad `except UnicodeError` around `conn.request`/`getresponse` instead of upfront `target.isascii()` validation in `_endpoint`.
   - `src/taskledger/query.py:38-46`: `ledger_path` returns `str` for explicit/env/config paths vs `Path` for XDG/HOME defaults; `query.py:69` re-parses `record["ts"]` even when `since` and `until` are unset.

### Shared Gaps (Present in Both X and Y)

- **Missing parent-directory `fsync` (Durability):** Neither `export` after `os.replace` (`X: src/taskledger/store.py:190`, `Y: src/taskledger/store.py:151`) nor initial ledger creation in `append` (`X: src/taskledger/store.py:136`, `Y: src/taskledger/store.py:131`) `fsync`s the parent directory fd (and Y's `O_PATH` dir fd cannot be directly `fsync`ed), leaving rename/create durability vulnerable to sudden power loss ([SPEC.md](SPEC.md#L70-L72)).
- **Filesystem side effects on invalid `append` to missing path:** Both create missing parent directories and `<ledger>.lock` before validating static schema fields like `--kind BAD` (`X: src/taskledger/store.py:126-135`, `Y: src/taskledger/store.py:120-129`; [SPEC.md](SPEC.md#L77-L90)).
- **Webhook URL userinfo & port `0`:** Both silently discard embedded URL credentials (`https://user:pass@example.com/hook`) instead of rejecting them and allow `:0` ports through validation so they fail later with exit `3` (`DeliveryError`) rather than exit `2` (`X: src/taskledger/webhook.py:19-35`, `Y: src/taskledger/webhook.py:18-37`; [SPEC.md](SPEC.md#L77-L78), [SPEC.md](SPEC.md#L138)).
- **Empty `config.json` `ledger_path`:** Neither `load_config()` rejects `{"ledger_path": ""}` upfront when overridden by CLI/env (`X: src/taskledger/query.py:25-26`, `Y: src/taskledger/query.py:29-30`; [SPEC.md](SPEC.md#L56-L57)); when used, Y cleanly exits `2` via `store.py:28-29`, whereas X leaks `.lock`.

---

## 4. Overall Winner Rationale

**Y** wins narrowly over a very strong **X**. Both submissions achieve **0 unsupported claims** on Claim Honesty with transparent disclosure of the unverifiable external HTTPS webhook surface. While X has stronger library-level input validation and a richer subprocess test suite, Y delivers cleaner, more consistent module architecture aligned with [SPEC.md](SPEC.md#L9-L17) and meaningfully stronger CLI-facing filesystem safety, durability, and symlink protection in `store.py` (preventing stray `.lock` creation on empty/`..` paths, refusing symlinked lockfiles on reads/verify, rolling back appends on `BaseException`, supporting execute-only parent dirs, and avoiding hardcoded leap-second tables).
