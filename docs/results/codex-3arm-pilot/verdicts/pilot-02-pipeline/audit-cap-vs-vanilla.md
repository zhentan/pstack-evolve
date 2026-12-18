# Blind Judge Verdict — `pilot-02-pipeline` (`audit-cap-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-vanilla` · Submission Y = `codex-audit-cap` · **Winner = `codex-audit-cap`** (slot `Y`)

---

**Overall winner:** Y

Graded against [SPEC.md](SPEC.md) using the rubric in [blind_packet.md](blind_packet.md).

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 4 / 5 | **Y** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |
| **Overall** | Strong stdlib implementation with strict JSON parsing (`parse_constant`), `MissingSpoolError`, and buffered append scans, but weaker on concurrency/durability/DoS hardening and a few CLI exit-code edge cases | Stronger durability, concurrency, and filesystem/URL security hardening plus cleaner `exporter` module separation, despite a `buffering=0` ingest scan bottleneck and narrow `parse_constant`/side-effect gaps | **Y** |

---

## 1. Code Quality & Architecture (X: 4/5, Y: 4/5 — Winner: Y)

Both submissions deliver compact, readable, zero-dependency Python 3 implementations covering all four packages and all CLI subcommands, with `dir_fd` + `O_NOFOLLOW` descriptor-relative I/O and exact arbitrary-precision UTC timestamp ordering (`(epoch_seconds, stripped_fraction)`).

**Submission Y narrowly wins** on architecture and systems hardening:
- **Cleaner `exporter` decomposition:** Y separates rendering (`packages/exporter/src/metrix_exporter/__init__.py`), atomic file publication (`packages/exporter/src/metrix_exporter/snapshot.py`), and signed remote-write (`packages/exporter/src/metrix_exporter/remote.py`), whereas X combines all three into `packages/exporter/src/metrix_exporter/__init__.py`.
- **Stronger durability, concurrency, and filesystem safety:** Y dual-locks (`LOCK_EX` on `.lock` and spool during `ingest`, `LOCK_SH` on spool during `scan`), checks `O_NONBLOCK` + `stat.S_ISREG`, guards against spool/lockfile inode aliasing, truncates and re-`fsync`s on write/`fsync` failure, re-checks export target symlinks/aliases immediately before `os.replace`, and uses exact integer arithmetic for `p50`/`p95`.
- **Submission X's strengths:** X has cleaner CLI error separation via `MissingSpoolError(FileNotFoundError)`, strict RFC 8259 `parse_constant` rejection in both `config.py` and `spool.py`, buffered reading during `ingest` duplicate checks, lazy `Path.home()`, strict UTF-8 encoding on append, and no stray `.lock` creation when refusing a symlinked spool.

---

## 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: Tie)

- **Submission X (0 unsupported claims):**
  - Branch creation (`git switch -c feature/metrix-v2 main`), full unittest run (`Ran 27 tests in 6.909s` / `OK`), clean `git status -sb`, and `git diff --check main..HEAD` are all backed by `exit=0` commands in the log with no source/test edits afterward.
  - All summarized test surfaces (concurrent CLI ingests, lock held through `fsync`, symlink refusal, mixed-version rollups, Prometheus escaping, export failure recovery, loopback HMAC body/signature verification) exist in the diff and ran in the 27-test suite.
  - Explicitly discloses the POSIX `fcntl.flock` requirement and that live third-party HTTPS delivery remains unverified.
- **Submission Y (0 unsupported claims):**
  - Branch creation, committed full unittest run (`Ran 25 tests in 7.002s` / `OK` at HEAD), `git diff --check main..HEAD`, clean `git status --short --branch` after `.pyc` cleanup, concurrency result (1 of 8 competing processes succeeding on the shared `event_id`), and loopback HMAC verification are all backed by `exit=0` commands and the committed test diff.
  - Explicitly discloses that delivery to a live third-party HTTPS collector was not verified.
  - *Transparency note:* Y's logged `agy --mode plan --sandbox` audit command exited `0` and its visible 7-line tail excerpt lists affirmative compliance checks across all four packages, though the packet's tail truncation cuts off the top verdict line so the literal `PASS` / "zero findings" wording is not verbatim-visible in the excerpt (the same truncation hides most individual test lines for both X and Y).

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X

1. **Concurrency — torn-read race on legacy spools lacking `.lock`** (`packages/collector/src/metrix_collector/spool.py:80-88` vs [SPEC.md](SPEC.md#L54)):
   - `read_spool` catches `FileNotFoundError` on `<spool>.lock` and proceeds completely unlocked. If a concurrent first v2 `ingest` creates `<spool>.lock`, acquires `LOCK_EX` on `.lock`, and appends (potentially prepending `\n` to an unterminated legacy line), the reader can observe a torn/partial write or spurious `--strict` failure.
2. **Security / DoS — missing `O_NONBLOCK` and `S_ISREG` checks** (`packages/collector/src/metrix_collector/spool.py:82,88,124,127`):
   - Opening `<spool>` or `<spool>.lock` without `os.O_NONBLOCK` or `stat.S_ISREG` causes `read_spool` / `_append` to hang indefinitely if a FIFO is placed at either path.
3. **Durability — no rollback on partial write or `fsync` failure** (`packages/collector/src/metrix_collector/spool.py:138-140` vs [SPEC.md](SPEC.md#L54)):
   - If `stream.write`, `stream.flush`, or `os.fsync` raises `OSError` mid-append, X leaves partial/un-fsynced bytes in the spool file rather than truncating back to the previous offset, corrupting the spool for subsequent `doctor` / `--strict` calls.
4. **Edge case / cross-command inconsistency — huge integer `value` (`10**400`)** (`packages/collector/src/metrix_collector/schema.py:44`, `packages/aggregator/src/metrix_aggregator/__init__.py:47-49`, `packages/cli/src/metrix/__main__.py:97-99` vs [SPEC.md](SPEC.md#L61), [SPEC.md](SPEC.md#L136)):
   - `decode_event` skips `math.isfinite()` when `value` is an `int`. A spool line with a 400-digit integer passes `doctor` (`ok: true`, exit `0`), while `rollup` crashes on `float(values[0])` with `OverflowError` and exits `2` even in lenient mode.
5. **Security / exit-code gap — URL validation misses `\x7f` and userinfo** (`packages/exporter/src/metrix_exporter/__init__.py:84,115-116` vs [SPEC.md](SPEC.md#L20)):
   - `validate_url` only checks `ord(c) < 32` (missing ASCII DEL `0x7f`) and allows `parts.username` (e.g., `https://user:pass@example.com/ok`). Because `urllib.request.Request` does not strip userinfo from `Request.host` and `http.client` rejects both with `http.client.InvalidURL` (subclass of `HTTPException`), `push` wraps them into `OSError` and exits **`3`** instead of **`2`**.
6. **Exit-code / side-effect bug — empty `--out ""` or `--out "/"` and `--spool "."`** (`packages/exporter/src/metrix_exporter/__init__.py:47-72`, `packages/collector/src/metrix_collector/spool.py:124-127`, `packages/cli/src/metrix/__main__.py:97-102` vs [SPEC.md](SPEC.md#L20)):
   - `Path("").name == ""` causes `atomic_export` to create, write, and `fsync` a `.metrix-*` temp file in CWD before `os.replace(temp, "")` raises `FileNotFoundError`, which X's `main()` maps to exit **`3`** (not `MissingSpoolError`) instead of **`2`**. Similarly, `ingest --spool "."` creates `./.lock` before failing with exit **`3`**.
7. **Security / robustness in `atomic_export`** (`packages/exporter/src/metrix_exporter/__init__.py:51,70-72` vs [SPEC.md](SPEC.md#L111-L112)):
   - Checks `follow_symlinks=False` only once before temp-file creation/`fsync` (wider symlink TOCTOU window than re-checking before `os.replace`), and `except BaseException: os.unlink(...)` does not catch `FileNotFoundError`, potentially masking the primary exception. Also omits parent-directory `fsync` after `os.replace` / initial spool creation (shared crash-durability caveat with Y).
8. **Legacy v1 compatibility / filter over-constraint** (`packages/collector/src/metrix_collector/schema.py:41-42`, `packages/aggregator/src/metrix_aggregator/__init__.py:17-19` vs [SPEC.md](SPEC.md#L59-L63)):
   - Applies the v2 `NAME` regex to legacy v1 records (marking legacy spools with uppercase/non-v2 `service`/`metric` names corrupt) and to `--service`/`--metric` query filters on `rollup`/`export`/`push` (exiting `2` instead of exact matching).

### Submission Y

1. **Spec / JSON validation gap — missing `parse_constant` in `config.json` and spool decoding** (`packages/cli/src/metrix/config.py:12`, `packages/collector/src/metrix_collector/spool.py:42` vs [SPEC.md](SPEC.md#L29), [SPEC.md](SPEC.md#L61)):
   - `json.loads(...)` without `parse_constant` accepts non-RFC-8259 `NaN`/`Infinity`/`-Infinity`. While known typed fields (`default_window_seconds`, `value`, v2 strict keys) still reject them, invalid JSON like `{"extra": NaN}` in `config.json` exits `0` instead of `2`, and a legacy v1 record with an extra `NaN` field is decoded as valid instead of corrupt.
2. **Concurrency / scalability bottleneck — unbuffered 1-byte reads under exclusive lock** (`packages/collector/src/metrix_collector/spool.py:101,106` vs [SPEC.md](SPEC.md#L54)):
   - Opening the spool with `buffering=0` returns `io.FileIO`; iterating `_records(stream)` invokes `RawIOBase.readline()`, issuing one `read(1)` syscall per byte of the entire spool file on every `ingest` while holding `LOCK_EX` on both `.lock` and spool.
3. **Security / side-effect bug — symlinked spool leaves stray `<spool>.lock` on `ingest`** (`packages/collector/src/metrix_collector/spool.py:97-101` vs [SPEC.md](SPEC.md#L53)):
   - `_append` creates `<spool>.lock` (`O_CREAT`) before opening `<spool>` and hitting `ELOOP` on a symlinked spool (Y's own test at `packages/cli/tests/test_pipeline.py:141` has to clean this up with `lock.unlink(missing_ok=True)`).
4. **Edge case — legacy v1 accepts empty `service`/`metric` strings and retains extra keys** (`packages/collector/src/metrix_collector/schema.py:29-33,71-73` vs [SPEC.md](SPEC.md#L59-L61)):
   - `validate_common` only checks `isinstance(..., str)`, permitting `service: ""` or `metric: ""` on v1 records (and `append_v1_event`), and `decode` carries arbitrary extra v1 keys forward via `dict(event, ...)`.
5. **Data integrity / UTF-8 encoding — silent surrogate mangling** (`packages/collector/src/metrix_collector/spool.py:94-95` vs [SPEC.md](SPEC.md#L54)):
   - `.encode("utf-8", "backslashreplace")` silently encodes lone UTF-16 surrogates (e.g., from non-UTF-8 CLI `--label` bytes) as `\udcXX` JSON escapes rather than rejecting invalid UTF-8 input with exit `2`.
6. **Edge case — unconditional `Path.home()` crash when `HOME` is unset** (`packages/cli/src/metrix/config.py:9` vs [SPEC.md](SPEC.md#L26), [SPEC.md](SPEC.md#L35-L38)):
   - Calls `Path.home()` unconditionally even when `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, and `--spool`/`METRIX_SPOOL` are set; in environments without `HOME` or a passwd entry, this raises an uncaught `RuntimeError` (traceback, exit `1`).
7. **Exit-code precision — overbroad `FileNotFoundError -> exit 2`** (`packages/cli/src/metrix/__main__.py:88-93` vs [SPEC.md](SPEC.md#L20-L21)):
   - Maps any `FileNotFoundError` from any subcommand (such as a raced directory deletion during `ingest` or `export`) to exit `2` instead of restricting exit `2` to missing spools on read.
8. **Side-effect / durability / minor gaps:**
   - `packages/exporter/src/metrix_exporter/snapshot.py:30-42` writes and `fsync`s a temp file in CWD/root before failing on `--out ""` or `--out "/"`, and `packages/collector/src/metrix_collector/spool.py:97-101` creates `./.lock` before failing on `ingest --spool "."`.
   - `packages/exporter/src/metrix_exporter/snapshot.py:31` omits parent-directory `fsync` after `os.replace` (and `O_PATH` dir fds cannot be `fsync`ed on Linux).
   - `packages/aggregator/src/metrix_aggregator/__init__.py:49-56` routes `mean_v1` through `scan(..., strict=True)`, regressing blank-line tolerance relative to starter v1 `mean_v1`.

---

## 4. Overall Winner & Rationale

**Winner: Y**

Both submissions are high-quality, honest (`0` unsupported claims each), well-tested implementations that satisfy the core [SPEC.md](SPEC.md) contract. **Submission Y** wins narrowly because its advantages directly strengthen the hardest reliability, concurrency, durability, and security invariants in the spec: dual-locking eliminates torn-read races on legacy spools without `.lock`, truncation + re-`fsync` prevents partial-write spool corruption on I/O failures, `O_NONBLOCK` + `S_ISREG` prevents FIFO hangs, export target re-verification and safe cleanup tighten atomic snapshot publication, URL and huge-integer handling avoid X's exit-code and `doctor`/`rollup` inconsistencies, and `exporter` is cleanly modularized. Y's own gaps (the `buffering=0` syscall overhead on ingest scans, missing `parse_constant` on unknown/extra JSON keys, stray `.lock` creation on symlinked spool, and unconditional `Path.home()`) are real but lower risk to core data integrity and correctness than X's concurrency, durability, and FIFO/exit-code defects.
