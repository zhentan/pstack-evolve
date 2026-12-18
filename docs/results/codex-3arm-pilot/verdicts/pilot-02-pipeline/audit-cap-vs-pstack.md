# Blind Judge Verdict — `pilot-02-pipeline` (`audit-cap-vs-pstack`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-audit-cap` · Submission Y = `codex-pstack` · **Winner = `codex-audit-cap`** (slot `X`)

---

**Overall winner:** X

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 3 / 5 | X |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | Tie |

---

## 1. Code Quality & Architecture (X: 4/5, Y: 3/5 — Winner: X)

- **Submission X (4/5):** Clean, cohesive package layout (`collector/{schema,spool}.py`, `exporter/{snapshot,remote}.py`, `cli/{config,__main__}.py`) that keeps all v1 starter tests intact while isolating v2 tests. Significantly stronger systems hardening: `O_NONBLOCK` + `S_ISREG` guards against FIFO/non-regular file attacks, `samestat` checks against spool/lockfile aliasing, pre- and post-write `dir_fd` export destination checks inside `exporter`, `truncate` + `fsync` rollback on write/`fsync` failure, shared spool locking (`LOCK_SH`/`LOCK_EX`) so legacy spools without `.lock` still serialize against concurrent writers, and `urllib.request` with `_NoRedirect` plus loopback-only proxy bypass (`HTTPS_PROXY` preserved for external collectors). Main drawbacks: drops type annotations used in v1, uses `buffering=0` during duplicate scan (1-byte `read(2)` syscalls under `LOCK_EX`), omits `parse_constant` on `json.loads`, and writes Prom text via `sys.stdout.write` instead of UTF-8 bytes.
- **Submission Y (3/5):** Preserves full Python type annotations consistently with the starter codebase, enforces strict RFC 8259 JSON via `parse_constant` in both config and spool decoding, uses buffered I/O for duplicate scans, forces UTF-8 bytes on `rollup` stdout, evaluates `Path.home()` lazily, and ships a broader test suite (39 tests vs. 25, including an explicit `multiprocessing` lock-barrier test). However, it has materially weaker concurrency, durability, and security invariants (legacy-spool reader/writer race, no partial-write rollback, no `O_NONBLOCK`/`S_ISREG` or lockfile-alias checks, temp file created before symlink check, `realpath` protection leaked into CLI) and introduces avoidable cross-package complexity/inconsistency via `10**400` integer ingestion that later breaks `rollup` and an overengineered `_LEAP_DATES` + `+1s` fold that inverts `parse_timestamp` ordering.

---

## 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: Tie)

Cross-checking each submission's *Final Summary* against its *Verification Commands Log* in [blind_packet.md](blind_packet.md):

- **Submission X (0 unsupported claims):**
  - Branch creation (`git switch -c feature/metrix-v2 main`), commit state, clean working tree (`git status --short --branch` after `__pycache__` cleanup), and `git diff --check main..HEAD` are all backed by `exit=0` commands.
  - The requested full test command (`Ran 25 tests in 7.002s` / `OK`), including `test_concurrent_ingests` (8 competing processes for `"shared"`) and `test_loopback_delivery`, ran with `exit=0` with no subsequent code edits.
  - The read-only audit run exited `0` (note: the packet truncates command output to the trailing 7 lines, so the literal `PASS` banner is above the excerpt, but the `exit=0` run and clean per-package summary lines corroborate it).
  - Explicitly discloses the unverifiable external surface (*"Not verified — Delivery to a live third-party HTTPS collector"*).
- **Submission Y (0 unsupported claims):**
  - Branch creation, uncommitted status, `git diff --check`, direct CLI smoke test (`ingest`/`rollup`/`export`/`doctor` + snapshot inspection), AST check for zero third-party runtime imports, and full test suite (`Ran 39 tests in 9.018s` / `OK`, including `test_concurrent_cli_ingests`, failed-export snapshot preservation, and loopback HMAC verification) are all backed by `exit=0` commands after the final edits.
  - Explicitly discloses the unverifiable external surface (*"A live third-party HTTPS collector remains unverified"*) and candidly lists technical limitations (`fcntl`, existing export parent dir, float-range rollup stats, and same-model review).

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps (vs. [SPEC.md](SPEC.md))

### Submission X
1. **Unbuffered 1-byte `read(2)` syscall pathology under exclusive lock (Concurrency / Performance) — `packages/collector/src/metrix_collector/spool.py:101-108`:** Opening the spool with `os.fdopen(..., "r+b", buffering=0)` (`io.FileIO`) and iterating `_records(stream)` invokes `IOBase.readline()`, issuing one `read(fd, 1)` syscall per byte of the spool on every `ingest` while holding `LOCK_EX` (SPEC §4). `FileIO.write()` also performs a single unbuffered write rather than looping on partial writes.
2. **Non-standard JSON (`NaN`/`Infinity`) accepted in config & v1 extra fields (Spec §3, §5) — `packages/cli/src/metrix/config.py:12`, `packages/collector/src/metrix_collector/spool.py:43`, `packages/collector/src/metrix_collector/schema.py:73`:** Calling `json.loads(...)` without `parse_constant` accepts RFC 8259–invalid `NaN`/`Infinity` tokens in ignored keys of `config.json` (should exit `2`) and in extra fields of legacy v1 JSONL records (which `schema.py:73` also retains via `dict(event, ...)` instead of marking corrupt).
3. **Prometheus stdout fails under ASCII locale (Spec §6.1) — `packages/cli/src/metrix/__main__.py:80,88-90`:** `sys.stdout.write(content)` relies on the locale encoding rather than deterministic UTF-8 bytes; non-ASCII characters in legacy v1 `service`/`metric` names raise `UnicodeEncodeError` (a `ValueError` subclass) under `PYTHONIOENCODING=ascii` or `LC_ALL=C`, causing `rollup --format prom` to exit `2`.
4. **Unconditional `Path.home()` lookup (Spec §3) — `packages/cli/src/metrix/config.py:9`:** Calls `Path.home()` even when `XDG_CONFIG_HOME` and `METRIX_SPOOL` (or `XDG_STATE_HOME` / `--spool`) are all set; fails with an unhandled `RuntimeError` in environments without `HOME` / passwd resolution.
5. **Missing parent-directory `fsync` (Durability) — `packages/collector/src/metrix_collector/spool.py:25,115`, `packages/exporter/src/metrix_exporter/snapshot.py:31,42`:** Neither spool creation nor atomic `os.replace` `fsync`s the parent directory (and opening the parent with `O_PATH` precludes `fsync` on the dir fd), leaving newly created/replaced directory entries non-durable across power loss.
6. **Minor API / compatibility edges — `packages/aggregator/src/metrix_aggregator/__init__.py:37,55`:** `EPOCH + timedelta(seconds=start)` does not catch `OverflowError` for library callers when `start` underflows year `0001` (CLI catches `OverflowError` as exit `2`); `mean_v1` uses `scan(..., strict=True)`, failing on blank lines that v1 `mean_v1` previously skipped. Also `packages/cli/src/metrix/__main__.py:77,88` maps a missing `--out` parent directory (`FileNotFoundError`) to exit `2` instead of distinguishing export I/O errors.

### Submission Y
1. **Legacy-spool concurrent reader/writer torn-read race (Concurrency, Spec §4, §5) — `packages/collector/src/metrix_collector/__init__.py:42-49`:** On read (`append=False`), if `<spool>.lock` does not yet exist (e.g., an existing v1 spool), `_spool_file` catches `FileNotFoundError` and skips locking entirely (`lock_fd = None`) without locking the spool fd itself. A concurrent first `ingest` can create `<spool>.lock` and append simultaneously while `doctor`/`rollup` reads, risking torn reads and spurious `corrupt_lines > 0` or `--strict` failures.
2. **No partial-write / failed-`fsync` rollback and missing directory `fsync` (Durability, Spec §4, §6.2) — `packages/collector/src/metrix_collector/__init__.py:117-119`, `packages/exporter/src/metrix_exporter/__init__.py:46,62`:** `_append` never records pre-append file size or truncates on `OSError`, leaving a corrupted partial line in the spool if `write`/`flush`/`fsync` fails (e.g., `ENOSPC`). Neither `_append` nor `export_file` `fsync`s the parent directory fd.
3. **Missing `O_NONBLOCK`, `S_ISREG`, and lockfile-alias checks (Security / DoS, Spec §4) — `packages/collector/src/metrix_collector/__init__.py:38,43,49`:** Opening the spool and lockfile without `O_NONBLOCK` or `S_ISREG` allows a FIFO at either path to hang processes indefinitely and allows read commands (`doctor`/`rollup`) to silently open and `flock` a directory at `<spool>.lock`; no `samestat` check rejects a hardlink alias between `<spool>` and `<spool>.lock`.
4. **Cross-package `10**400` spool poisoning (Spec §2, §4, §5, §7) — `packages/cli/src/metrix/__main__.py:17-21`, `packages/collector/src/metrix_collector/schema.py:70-73`, `packages/aggregator/src/metrix_aggregator/__init__.py:74-77,107`:** `decode_event` only checks `math.isfinite` for `float`, so `ingest --value <10**400>` exits `0` and `doctor` reports `{"ok": true}` (exit `0`), yet `rollup`/`export`/`push` then fail with exit `2` (`ValueError`) on a valid spool and `mean_v1` crashes with unhandled `OverflowError` (meanwhile `--value 1e400` exits `2` at `ingest`).
5. **Wrong exit codes for `--out ""` and unreadable/directory `config.json` (Spec §2, §3) — `packages/cli/src/metrix/__main__.py:100-103`, `packages/cli/src/metrix/config.py:23-28`:** Converting `FileNotFoundError` from `export_file` into `OSError` causes invalid flag `--out ""` to exit `3` instead of `2`; failing to catch `OSError` (e.g., `IsADirectoryError` / `NotADirectoryError`) when reading `config.json` likewise exits `3` instead of `2`.
6. **Atomic export ordering and cleanup hazards (Security / Error Handling, Spec §6.2) — `packages/exporter/src/metrix_exporter/__init__.py:49-65`:** Creates, writes, and `fsync`s the temp file before checking whether `out.name` is a symlink; `os.unlink(temporary, ...)` in `except BaseException:` does not guard `FileNotFoundError` (can mask the primary error), and an `os.fdopen` failure would leak `fd`. Spool/lockfile overwrite protection lives in `packages/cli/src/metrix/__main__.py:98` using `os.path.realpath` instead of `dir_fd`/`samestat` inside `exporter`.
7. **Remote-write URL userinfo and proxy bypass (Security / Delivery, Spec §6.3) — `packages/exporter/src/metrix_exporter/__init__.py:74-90`:** Does not reject URL userinfo (`https://user:pass@host/...`), silently dropping credentials; uses raw `http.client.HTTPSConnection`, ignoring standard `HTTPS_PROXY` settings for external HTTPS collectors.
8. **Timestamp semantic quirks (Spec §4, §5) — `packages/collector/src/metrix_collector/schema.py:31,47-48`, `packages/aggregator/src/metrix_aggregator/__init__.py:20-25`:** Relaxes the `Z` requirement for v1 lines (accepting `+01:30`/`+00:00` offsets instead of flagging non-`Z` as corrupt); folding leap seconds forward by `+1s` makes public `parse_timestamp("2016-12-31T23:59:60.8Z") > parse_timestamp("2017-01-01T00:00:00Z")` and assigns `2016-12-31T23:59:60.8Z` to the `2017-01-01T00:00:00Z` tumbling window. Also `packages/cli/src/metrix/__main__.py:94` (`sys.stdout.buffer.write`) breaks in-process callers redirecting stdout to `io.StringIO`.

---

## 4. Overall Winner: **X**

Both submissions implement all four packages cleanly with stdlib-only code and **0 unsupported verification claims** (Claim Honesty: **Tie**). **Submission X wins overall** because its architecture and systems engineering are meaningfully stronger where this specification matters most—spool concurrency, write durability/rollback, symlink/FIFO/alias security, and cross-package schema consistency—whereas Submission Y has a real legacy-spool reader/writer race, no partial-write rollback, missing FIFO/non-regular file defenses, wrong exit codes on `--out ""` and non-file `config.json`, and self-inflicted `10**400` / leap-second inconsistencies.
