<!-- Blind verdict unblinded after completion: Submission X = codex-auto-v2, Submission Y = codex-vanilla, Winner = X (codex-auto-v2) -->

**Overall winner:** X

Evaluated against [SPEC.md](file:///bench/inbox/SPEC.md) and the rubric in [blind_packet.md](file:///bench/inbox/blind_packet.md).

| Rubric Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 3 / 5 | **X** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

### 1. Code Quality & Architecture (X: 4/5, Y: 3/5 — Winner: **X**)

- **Submission X (4/5):** Clean, modular architecture across all four packages with full type annotations, a typed frozen `Config` dataclass (`packages/cli/src/metrix/config.py`), a well-decomposed exporter (`errors.py`, `snapshot.py`, `remote.py`), and distinct domain exceptions (`IntegrityError`, `ExportError`) cleanly separated from `ValueError`/`FileNotFoundError`. Strong systems engineering on POSIX I/O: `O_NONBLOCK` + `S_ISREG` checks, `samestat` hard-link protection for spool/lock and export targets, `ftruncate` rollback on failed spool writes/`fsync`, and 46 focused unit/CLI tests (including 10-process concurrency, rollback, offset timestamps, and legacy-name round-tripping). Minor architectural blemishes: asymmetric reader/writer locking, side-effect lockfile creation on symlinked spool ingest, `errors="backslashreplace"` encoding, and broad `--value` token rewriting.
- **Submission Y (3/5):** Compact and readable, with thoughtful touches like checking spool/lock symlinks before creating `.lock` and using `urllib.request` with `ProxyHandler({})` only for loopback `http://` (preserving `HTTPS_PROXY` for external `https://`). However, it lacks type annotations, collapses `exporter` into a single module, conflates integrity/delivery/I/O failures under raw `OSError`, lets `SystemExit` escape `main(argv)`, and misses several spec-critical v1 compatibility, exit-code, durability, concurrency, and security edge cases.

---

### 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: **Tie**)

- **Submission X (0 unsupported claims):**
  - Branch creation (`git switch -c feature/metrix-v2`), Python version (`Python 3.14.4`), `git diff --check main..HEAD`, `git status --short --branch` clean state, and final `unittest` run (`Ran 46 tests in 5.374s`, `OK`) all match `exit=0` log entries ([blind_packet.md](file:///bench/inbox/blind_packet.md#L48), [#L59-L67](file:///bench/inbox/blind_packet.md#L59-L67), [#L164-L177](file:///bench/inbox/blind_packet.md#L164-L177)).
  - The 14 CLI tests in the diff match the described scenarios (10-process ingest race, mixed v1/v2 rollups, Prometheus escaping, snapshot preservation, loopback POST body/signature).
  - Candidly discloses unverified live third-party HTTPS delivery, the POSIX `fcntl.flock` requirement, and the timed-out first cross-vendor audit with same-vendor fallback ([blind_packet.md](file:///bench/inbox/blind_packet.md#L151-L157), [#L322-L367](file:///bench/inbox/blind_packet.md#L322-L367)).
  - *Minor note (not counted as unsupported):* Round 2 of `audit.sh` is logged as `exit=0` ([blind_packet.md](file:///bench/inbox/blind_packet.md#L180)), though its stdout (`PASS`) was elided by the packet logger (consistent with other non-git/non-unittest commands); also `/tmp/metrix-v2-review.YkZ2GKsL` was not deleted in the log (outside the clean git tree).
- **Submission Y (0 unsupported claims):**
  - Branch creation (`git switch -c feature/metrix-v2 main`), final `unittest` run (`Ran 27 tests in 6.909s`, `OK`), clean `git status -sb`, and `git diff --check main..HEAD` all match `exit=0` log entries ([blind_packet.md](file:///bench/inbox/blind_packet.md#L2102), [#L2162-L2185](file:///bench/inbox/blind_packet.md#L2162-L2185)).
  - All listed test coverage areas exist in the diff and ran in the 27-test suite.
  - Explicitly discloses that remote-write verification used a local HTTP receiver, live third-party HTTPS delivery remains unverified, and spool locking requires POSIX `fcntl.flock`.

---

### 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

#### Submission X
1. **Side-effect `.lock` file created when refusing symlinked spool on `ingest` (Security / Hygiene, [SPEC.md §4](file:///bench/inbox/SPEC.md#L53)):** `packages/collector/src/metrix_collector/spool.py:59-72` creates `<spool>.lock` (`O_RDWR | O_CREAT`) before opening/checking `spool` at line 72. When `spool` is a symlink, `ingest` exits `3` as required, but leaves a newly created `<spool>.lock` behind (X's own tests at `packages/collector/tests/test_collector.py` / `test_cli.py` had to unlink it).
2. **Asymmetric reader locking vs. `<spool>.lock` (Concurrency, [SPEC.md §4](file:///bench/inbox/SPEC.md#L54)):** `packages/collector/src/metrix_collector/spool.py:58-77` locks both `<spool>.lock` and `spool` on write, but on read only `lstat`s `<spool>.lock` and takes `LOCK_SH` exclusively on `spool`. X's own readers and writers synchronize safely (even on lockless legacy spools), but an external writer adhering strictly to SPEC §4 (locking only `<spool>.lock`) will not exclude X's readers.
3. **Silent data mutation on lone UTF-16 surrogates (Edge Case / Data Integrity, [SPEC.md §4](file:///bench/inbox/SPEC.md#L54)):** `packages/collector/src/metrix_collector/spool.py:115` encodes with `errors="backslashreplace"` rather than strict UTF-8, allowing lone surrogates (e.g., from non-UTF-8 OS `argv` bytes) to be silently rewritten into `\ud8xx` escapes instead of exiting `2`; for legacy v1 names via `append_v1_event`, downstream strict UTF-8 encoding in `exporter` (`remote.py:30`, `__init__.py:40`) would then fail.
4. **Unscoped `--value` argv token rewriting (CLI Edge Case, [SPEC.md §7](file:///bench/inbox/SPEC.md#L125)):** `packages/cli/src/metrix/__main__.py:112-116` rewrites `"--value"` followed by any single-dash token across *all* subcommands without tracking argument positions (e.g., `metrix push --secret --value -h` corrupts argv parsing).
5. **Huge integer `value` aborts lenient `rollup` with exit `2` (Edge Case, [SPEC.md §5](file:///bench/inbox/SPEC.md#L61)):** `packages/collector/src/metrix_collector/schema.py:48` accepts arbitrary-precision JSON integers (e.g., `10**400`), so `doctor` exits `0`, while `packages/aggregator/src/metrix_aggregator/__init__.py:83-86` raises `ValueError` on `float()` overflow and exits `2` even in lenient mode.
6. **Missing parent-directory `fsync` & proxy bypass (Durability / Operations, [SPEC.md §6.2–6.3](file:///bench/inbox/SPEC.md#L112-L121)):** `packages/exporter/src/metrix_exporter/snapshot.py:45, 56` and `packages/collector/src/metrix_collector/spool.py:27, 131` open parent directories with `O_PATH` and never `fsync()` the parent directory after file creation or `os.replace`, leaving directory entries non-durable on sudden power loss. Also, `packages/exporter/src/metrix_exporter/remote.py:37-40` uses `http.client.HTTPSConnection` directly, bypassing `HTTPS_PROXY` environment settings, and `spool.py:132-135` does not guard rollback `os.ftruncate`/`os.fsync` against secondary `OSError` masking the primary I/O error.

#### Submission Y
1. **Broken v1 backwards compatibility & unreachable Prometheus escaping (Spec Violation, [SPEC.md §5](file:///bench/inbox/SPEC.md#L59), [§6.1](file:///bench/inbox/SPEC.md#L108)):**
   - `packages/collector/src/metrix_collector/schema.py:40-42` applies the v2 `validate_name` regex (`^[a-z0-9][a-z0-9._-]{0,63}$`) and `Z`-only `instant()` check to **v1 records** as well as v2. Legacy v1 records with uppercase letters, slashes, spaces, quotes, backslashes, newlines, or RFC 3339 offsets (e.g., `+00:00`) are wrongly counted as corrupt lines (failing `doctor` and `--strict` with exit `3`) and cannot round-trip through Prometheus label escaping.
   - `packages/aggregator/src/metrix_aggregator/__init__.py:17-19` also calls `validate_name()` on `--service` and `--metric` filter flags, exiting `2` instead of filtering legacy names or returning 0 matches.
2. **No partial-write / `fsync` rollback on `ingest` (Durability, [SPEC.md §4](file:///bench/inbox/SPEC.md#L54)):** `packages/collector/src/metrix_collector/spool.py:138-140` writes via `stream.write` + `flush` + `os.fsync` with no rollback truncation on `OSError` or short write; `ENOSPC`/`EIO` mid-append permanently leaves a torn, corrupt JSONL fragment in the spool.
3. **FIFO / non-regular file hang (DoS) & missing spool/lock hard-link check (Security, [SPEC.md §4](file:///bench/inbox/SPEC.md#L53)):** `packages/collector/src/metrix_collector/spool.py:82, 88, 124, 127` opens `spool` and `<spool>.lock` without `os.O_NONBLOCK` and without checking `stat.S_ISREG(fstat(fd).st_mode)` or `samestat(spool, lock)`. Pointing `--spool` (or `<spool>.lock`) at a FIFO blocks indefinitely, and a hard-linked `<spool>.lock` aliases the spool silently.
4. **Reader/writer race on lockless legacy spools (Concurrency, [SPEC.md §4–5](file:///bench/inbox/SPEC.md#L54-L58)):** `packages/collector/src/metrix_collector/spool.py:81-88` skips locking when `<spool>.lock` does not yet exist; a concurrent first `ingest` creates `<spool>.lock`, locks only `.lock` (`spool.py:126`), and appends while the reader scans unlocked, risking torn lines.
5. **Wrong exit code (`3` instead of `2`) on `push` URL validation order, `\x7f` / port `0` URLs, and `--out ""` (Spec Violation, [SPEC.md §2](file:///bench/inbox/SPEC.md#L20-L21), [§6.3](file:///bench/inbox/SPEC.md#L116)):**
   - `packages/cli/src/metrix/__main__.py:76-81` runs `rollup()` *before* `push()` validates `--url`; an invalid URL scheme against a corrupt (`--strict`) or symlinked spool exits `3` (or scans the entire spool first) instead of exiting `2`.
   - `packages/exporter/src/metrix_exporter/__init__.py:84-87, 115-116` checks `ord(c) < 32` (missing DEL `0x7f`) and does not reject port `0` (`parts.port == 0`). A URL containing `\x7f` passes `validate_url`, triggers `http.client.InvalidURL` (`HTTPException`), is converted to `OSError`, and exits `3` instead of `2`.
   - `packages/cli/src/metrix/__main__.py:43` accepts `--out ""`; `packages/exporter/src/metrix_exporter/__init__.py:47-72` then writes and `fsync`s a temp file in the current directory before `os.replace(temp, "")` fails with `FileNotFoundError` (`OSError`), exiting `3` instead of `2`.
6. **Export TOCTOU, unguarded cleanup, and missing directory `fsync` (Security / Durability, [SPEC.md §6.2](file:///bench/inbox/SPEC.md#L111-L112)):** `packages/exporter/src/metrix_exporter/__init__.py:51-72` checks `out.name` for symlinks only once before writing/fsyncing (wider TOCTOU window than X's pre-replace re-check), does not check hard-link aliasing to `spool`/`.lock` outside the same directory, does not guard `os.unlink(temp)` at line 71 against `FileNotFoundError` (can mask exceptions), and omits parent directory `fsync()`.
7. **API & edge-case flaws:** `packages/collector/src/metrix_collector/spool.py:37` raises raw `NotADirectoryError` (`ENOTDIR`) instead of `IntegrityError` on symlinked parent dirs; `packages/cli/src/metrix/__main__.py:94` lets `SystemExit` escape `main(argv)`; and `packages/aggregator/src/metrix_aggregator/__init__.py:47-49` + `packages/cli/src/metrix/__main__.py:97` shares X's huge-integer `OverflowError` abort (exit `2`) during lenient `rollup`.

---

### 4. Overall Winner & Rationale

**Overall winner: X.** Both submissions tie on Claim Honesty (0 unsupported claims, candid disclosure of unverified live HTTPS delivery), but **X** is clearly stronger in both code quality/architecture (4/5 vs. 3/5) and spec compliance. X preserves real v1 backwards compatibility (legacy names, offset timestamps, and end-to-end Prometheus escaping), enforces SPEC §2 exit codes consistently across URL and `--out` validation, and hardens POSIX spool/export I/O against FIFOs, hard-link aliasing, partial-write corruption, and legacy reader/writer races—whereas Y has concrete defects in all of those areas.
