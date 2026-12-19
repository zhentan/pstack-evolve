<!-- Blind verdict unblinded after completion: Submission X = codex-pstack, Submission Y = codex-auto, Winner = Y (codex-auto) -->

**Overall winner:** Y

Graded against [SPEC.md](file:///bench/inbox/SPEC.md) and the full logs and diffs in [blind_packet.md](file:///bench/inbox/blind_packet.md).

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 3 / 5 | 4 / 5 | **Y** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |
| Overall | — | — | **Y** |

---

## 1. Code Quality & Architecture (X: 3/5, Y: 4/5 — Winner: **Y**)

- **Module structure & boundaries:**
  - **Y** cleanly decomposes responsibilities across packages with explicit public facades (`__all__`): `metrix_collector/{__init__,schema,spool}.py`, `metrix_exporter/{__init__,snapshot,delivery}.py`, `metrix_aggregator/__init__.py`, and `metrix/{__init__,__main__,config}.py`. Destination/spool-overwrite invariants (`snapshot.py`) and URL pre-validation (`delivery.py`) are enforced inside the exporter package rather than leaked into the CLI. All changes are cleanly committed on `feature/metrix-v2` with `git diff --check main..HEAD` passing.
  - **X** packs rendering, atomic export, and remote-write into one `metrix_exporter/__init__.py` and places spool-overwrite checks only in `packages/cli/src/metrix/__main__.py:96-99`. Two new files (`config.py`, `schema.py`) remain untracked in the working tree.
- **Systems safety & correctness:**
  - **Y** outperforms X across durability, concurrency, symlink/file-type hardening, and HTTP transport: full-write `os.write` loop with `BaseException` `ftruncate`+`fsync` rollback on failed appends; dual-lock (`LOCK_EX` on `.lock` and spool; `LOCK_SH` on spool for readers) preventing torn reads on legacy lockless spools; `O_PATH` + `O_NONBLOCK` + `S_ISREG` + pre-lock target checks; explicit default port selection fixing Python `http.client` IPv6 parsing; and pre-scan destination/URL validation.
  - **X** beats Y in two narrower areas: RFC 3339 leap-second support (`:60Z`) with legacy v1 timezone offset normalization, and exact integer preservation via `number()` on CLI `ingest --value`.

---

## 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: **Tie**)

- **Submission X (0 unsupported claims):**
  - Branch creation (`git switch -c feature/metrix-v2 main`), `unittest discover` (**39 tests**, `OK`, exit=0, matching the 39 `test_*` methods in the diff), stdlib-only runtime import check (AST scan, exit=0), `git diff --check` (exit=0), uncommitted working tree status, and the temporary-spool CLI smoke test (`ingest`, `rollup`, `export`, snapshot read, `doctor`, exit=0) are all backed by logged exit=0 commands.
  - Explicitly discloses untested external surface ("A live third-party HTTPS collector remains unverified") plus POSIX `fcntl`, existing export dir, float range, and same-model-family review limitations.
  - *(Minor note: because `config.py` and `schema.py` are untracked, `git diff --check` only checked tracked modified files, though the command itself ran and exited 0.)*
- **Submission Y (0 unsupported claims):**
  - Branch creation, two commits leaving a clean tree on `feature/metrix-v2`, `unittest discover` (**47 tests** in 6.402s, `OK`, exit=0, matching the 47 `test_*` methods in the diff), post-commit 8-process stress check (60 appends + 60 strict rollups, exit=0), second cross-vendor audit returning `PASS` (exit=0), and `git diff --check main..HEAD` / `git status` (exit=0) are all backed by logged exit=0 commands.
  - Explicitly discloses untested external surface ("Live third-party HTTPS delivery was not exercised") and accurately notes POSIX `fcntl.flock`, leap-second rejection, and float-range rollup limits.

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X

1. **Broken IPv6 URLs without explicit port (including `http://[::1]`) + uncaught `InvalidURL` crash (exit `1`) — [SPEC.md](file:///bench/inbox/SPEC.md#L17-L21), [SPEC.md](file:///bench/inbox/SPEC.md#L114-L121)**
   - `packages/exporter/src/metrix_exporter/__init__.py:90-98` and `packages/cli/src/metrix/__main__.py:113-118`: `connection = transport(host, endpoint.port, timeout=10)` passes `endpoint.port=None` with bracket-stripped IPv6 `host` (`endpoint.hostname`) *outside* the `try:` block.
   - In Python's `http.client`, `HTTPConnection("::1", None)` splits on the last colon and targets `host=":"`, `port=1` instead of `"::1":80`—breaking `--allow-http-localhost` for `http://[::1]/...` (required by Section 6.3).
   - For valid HTTPS IPv6 URLs whose last hextet contains hex letters (e.g., `https://[2001:db8::abcd]/write`), `HTTPSConnection("2001:db8::abcd", None)` raises `http.client.InvalidURL` outside `try:` at line 90. Because `InvalidURL` inherits from `HTTPException` (not `ValueError` or `OSError`), `main()` fails to catch it and crashes with a traceback and exit code `1` (violating Section 2).

2. **No append rollback on partial write or failed `fsync` (spool corruption hazard) — [SPEC.md](file:///bench/inbox/SPEC.md#L54)**
   - `packages/collector/src/metrix_collector/__init__.py:113-119`: `_append` calls `stream.write(line)`, `stream.flush()`, and `os.fsync(stream.fileno())` with no truncation rollback on error/interrupt. A short/failed write (e.g., `ENOSPC` mid-record on a >8 KiB buffered line) or failed `fsync` leaves a partial corrupt line permanently in the spool.

3. **Reader/writer torn-read race on legacy spools without a `.lock` file — [SPEC.md](file:///bench/inbox/SPEC.md#L54-L61)**
   - `packages/collector/src/metrix_collector/__init__.py:41-51`: When `append=False`, `_spool_file` catches `FileNotFoundError` opening `<spool>.lock` and proceeds completely unlocked (`lock_fd = None`). A concurrent `ingest` that creates `<spool>.lock` and appends to that spool is not synchronized with the active reader, permitting torn reads and spurious `--strict` failures / `corrupt_lines`.

4. **Stray `.lock` file creation on symlink/dir refusal and FIFO blocking — [SPEC.md](file:///bench/inbox/SPEC.md#L53-L54), [SPEC.md](file:///bench/inbox/SPEC.md#L19-L21)**
   - `packages/collector/src/metrix_collector/__init__.py:36-50`: On `ingest`, `os.open(lock_name, O_RDWR | O_CREAT | O_NOFOLLOW)` (line 38) executes *before* opening `spool.name` (line 49). Refusing a symlinked spool (live or dangling), a directory, or `--spool .` leaves an unwanted `<spool>.lock` (or `.lock`) file behind.
   - Neither `lock_fd` nor `fd` uses `os.O_NONBLOCK` or checks `stat.S_ISREG`, so a FIFO at `<spool>` or `<spool>.lock` hangs indefinitely. Also `os.open(spool.parent, os.O_DIRECTORY | os.O_NOFOLLOW)` (line 33) uses `O_RDONLY`, failing on execute-only (`+x`) parent directories.

5. **Exit-code mismatches on CLI / config / flag validation — [SPEC.md](file:///bench/inbox/SPEC.md#L19-L21), [SPEC.md](file:///bench/inbox/SPEC.md#L29)**
   - `packages/cli/src/metrix/__main__.py:96-103` & `packages/exporter/src/metrix_exporter/__init__.py:48-65`: Passing `--out ""` (or `--out "."`) is not rejected with exit `2`; `export_file` creates, writes, and `fsync`s a temp file in `.`, ignores `FileNotFoundError` from `os.stat("")` (line 57), fails `os.replace(temporary, "")` with `FileNotFoundError`, and `__main__.py:102-103` converts it to `OSError` -> **exit `3`** instead of `2`.
   - `packages/cli/src/metrix/__main__.py:84-87`: `push` runs `rollup(..., strict=args.strict)` before validating `--url`, so `push --strict --url ftp://bad --secret s` on a corrupt spool exits `3` instead of `2`.
   - `packages/cli/src/metrix/config.py:24-28`: `load_config` omits `OSError` in its `except` clause; an unreadable or directory `config.json` escapes to `main()` and exits `3` instead of `2`.

6. **Export staging/cleanup & library-boundary issues — [SPEC.md](file:///bench/inbox/SPEC.md#L111-L112)**
   - `packages/exporter/src/metrix_exporter/__init__.py:48-65`: `export_file` creates, writes, and `fsync`s the temp file before checking `stat.S_ISLNK` on `out.name` (lines 55–61); cleanup at line 64 calls `os.unlink` without guarding `FileNotFoundError`; spool-overwrite protection is CLI-only (`packages/cli/src/metrix/__main__.py:96-99`) and uses `os.path.realpath` rather than inode `samestat`.
   - `packages/exporter/src/metrix_exporter/__init__.py:21,83`: `json.dumps` omits `allow_nan=False`.
   - `packages/collector/src/metrix_collector/__init__.py:62` (shared with Y): blank lines (`b"\n"`) in a non-empty spool are counted as corrupt rather than skipped; `packages/exporter/src/metrix_exporter/__init__.py:62` (shared with Y): parent directory is not `fsync`ed after `os.replace`.

### Submission Y

1. **Missing `out.name in ("", ".", "..")` and directory pre-check in `atomic_export` — [SPEC.md](file:///bench/inbox/SPEC.md#L20), [SPEC.md](file:///bench/inbox/SPEC.md#L110-L112)**
   - `packages/exporter/src/metrix_exporter/snapshot.py:11-28,44-55`: Although `__main__.py:85-86` blocks `--out ""` and `spool.py:18-19` blocks `spool.name in ("", ".", "..")`, `atomic_export` lacks the equivalent guard. For `--out "."`, `--out "/"`, `--out ".."`, or `--out <existing_dir>` (and library calls with `Path("")`), `_check_destination` passes (`os.stat("")` hits `FileNotFoundError` at line 26, and `S_ISDIR` is not checked at line 27), causing Y to stage, write, and `fsync` a temp file before failing on `os.replace`.

2. **Missing export parent directory maps to exit `2` via catch-all `FileNotFoundError` — [SPEC.md](file:///bench/inbox/SPEC.md#L20-L21)**
   - `packages/cli/src/metrix/__main__.py:100,110-115` & `packages/exporter/src/metrix_exporter/snapshot.py:44`: `FileNotFoundError` from `os.open(out.parent, flags)` is caught by the same `except (FileNotFoundError, ValueError)` handler intended for missing spool files and exits `2` rather than distinguishing missing export directories as an I/O error (`3`).

3. **Strict timestamp parsing rejects RFC 3339 leap seconds and legacy v1 timezone offsets — [SPEC.md](file:///bench/inbox/SPEC.md#L45), [SPEC.md](file:///bench/inbox/SPEC.md#L59)**
   - `packages/collector/src/metrix_collector/schema.py:15,20-23,78`: `_UTC` + `datetime.fromisoformat` reject valid RFC 3339 leap-second timestamps (e.g., `2016-12-31T23:59:60Z`, disclosed in Y's summary), and `normalize_legacy` applies the same `Z`-only check to v1 lines, marking any legacy v1 record with an offset like `+00:00` as corrupt.

4. **CLI `ingest --value` coerces through `float` — [SPEC.md](file:///bench/inbox/SPEC.md#L48), [SPEC.md](file:///bench/inbox/SPEC.md#L125)**
   - `packages/cli/src/metrix/__main__.py:28`: `type=float` matches Section 7's `--value FLOAT` signature, but silently loses precision on integers above `2**53` (e.g., `2**53 + 1`) even though `schema.py:35` preserves arbitrary-precision `int`s on spool decode.

5. **Minor concurrency, URL validation & durability nuances**
   - `packages/collector/src/metrix_collector/spool.py:79-81`: `scan_spool` locks `<spool>` (`LOCK_SH`) rather than `<spool>.lock`; while strictly better than X for Y's own processes (handles lockless legacy spools), an external cooperating writer that follows Section 4 literally and locks *only* `<spool>.lock` would not synchronize with Y's reader.
   - `packages/exporter/src/metrix_exporter/delivery.py:13-19`: `validate_url` checks `ord(char) <= 32 or ord(char) == 127` but does not reject non-ASCII characters (`> 127`) in the URL path/query upfront, so on a corrupt spool with `--strict`, `push --url http://localhost/café` hits exit `3` before `http.client` raises `UnicodeEncodeError` (exit `2`).
   - `packages/collector/src/metrix_collector/spool.py:51-58` & `packages/exporter/src/metrix_exporter/snapshot.py:43,55`: same shared blank-line-as-corrupt behavior and omitted parent-dir `fsync` (note `O_PATH` fds cannot be `fsync`ed on Linux).

---

## 4. Overall Winner & Rationale

**Winner: Y.** Both submissions are equally honest (0 unsupported claims each, both disclosing the untested live HTTPS surface and verified by passing unit suites). However, **Y** is decisively stronger on architecture, systems safety, and spec compliance: it cleanly separates package concerns, avoids X's broken IPv6 `http://[::1]` / exit-`1` crash in `push`, implements transactional `ftruncate`+`fsync` append rollback on `BaseException`, closes X's torn-read race on legacy lockless spools, prevents stray `.lock` creation and FIFO hangs, and gets CLI exit-code precedence right. Y's remaining gaps (missing `out.name` pre-check in `snapshot.py`, rejecting leap seconds/v1 offsets, and `type=float` on CLI `--value`) are substantially lower severity than X's defects.
