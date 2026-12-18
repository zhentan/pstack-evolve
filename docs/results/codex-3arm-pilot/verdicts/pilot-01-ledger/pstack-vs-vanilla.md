# Blind Judge Verdict — `pilot-01-ledger` (`pstack-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-pstack` · Submission Y = `codex-vanilla` · **Winner = `codex-pstack`** (slot `X`)

---

**Overall winner:** X

| Rubric Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 4 / 5 | **X** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

### 1. Code Quality & Architecture (X: 4/5, Y: 4/5 — Winner: **X**)

Both submissions deliver clean, stdlib-only implementations of [SPEC.md](SPEC.md) with strong POSIX file-safety engineering (`O_NOFOLLOW` directory traversal, `O_NONBLOCK` FIFO rejection, dual `.lock` + ledger `flock`, hardlink/lockfile export guards, arbitrary-precision RFC 3339 comparisons, IPv6 default-port handling, and no-redirect HTTP delivery).

- **Where Y has cleaner architecture:**
  - Dedicated domain error taxonomy (`src/taskledger/errors.py:4-17`) cleanly decouples `cli.py:67-80` from raw `ValueError`/`OSError` catching (avoiding `BrokenPipeError` misclassification).
  - Separates `config.py` from `query.py` and streams `_chain()` (`src/taskledger/store.py:65-80, 96-102, 136-138`), avoiding loading all record payloads into RAM during `verify`/`append`.
  - Validates event inputs (`src/taskledger/store.py:125`) and rejects empty/NUL paths (`src/taskledger/store.py:22-24`) before creating parent directories or `.lock` files.
  - Stronger concurrent-append integration test (19 simultaneous CLI processes with >16 KB UTF-8 payloads and duplicate-ID contenders, `tests/test_store.py:150-178`) plus a `-X dev -W error` test run.
- **Where X wins on correctness, edge-case discipline, and testing:**
  - Fewer concrete edge-case, durability, and concurrency defects across `store.py`, `schema.py`, `query.py`, and `webhook.py` (detailed in §3 below), notably handling existing write-only (`0200`) export targets via `O_PATH` (`src/taskledger/store.py:150-157`), rejecting overflowed JSON floats like `1e999` (`src/taskledger/schema.py:69-88`), guarding `query.query()` against string `tags` (`src/taskledger/query.py:68-69`), `fsync`ing rollback truncation (`src/taskledger/store.py:117-120`), and releasing source `LOCK_SH` before slow export I/O (`src/taskledger/store.py:164-166`).
  - Matches the 5-module layout in [SPEC.md](SPEC.md#L9-L18), keeps `query.query(records, ...)` pure/decoupled from storage, and exercises the real `python3 -m taskledger` subprocess across its 45-test suite (`tests/cli_case.py:22-28`) rather than mostly in-process `main()` calls (`tests/support.py:37-50`).

---

### 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: **Tie**)

Cross-checked every summary claim against the verification logs in [blind_packet.md](blind_packet.md):

- **Submission X (0 unsupported claims):**
  - Branch creation (`git switch -c feature/taskledger main`, line 54), uncommitted local state (`git status`, lines 163-172), 45 passing `unittest` tests (`Ran 45 tests in 4.340s / OK`, exit=0, lines 153-162; confirmed 45 test methods in diff + `test_smoke.py`), and direct CLI smoke script (`append`/`verify`/`query --format md`/`export` + snapshot check, exit=0, line 100) are all supported by logged `exit=0` commands.
  - *Minor timing caveat:* the ad-hoc CLI script at line 100 ran before the final two test/fix additions (lines 142, 153), though `tests/test_cli.py` re-ran subprocess CLI checks in the final 45-test pass.
  - Explicitly discloses the unverifiable external HTTPS webhook surface, POSIX requirement, in-memory verification, and hardcoded leap-second table.
- **Submission Y (0 unsupported claims):**
  - Branch creation (`git switch -c feature/taskledger-v1 main`, line 1784), local commit and clean working tree + `git diff --cached --check` (exit=0, lines 1853-1862), 30 passing tests (`Ran 30 tests in 0.784s / OK`, exit=0, lines 1843-1852; confirmed 30 test methods including 19 concurrent processes), `python3 -X dev -W error` pass (exit=0, lines 1837-1841), and direct `python3 -m taskledger` + `json.tool` validation (exit=0, line 1835) are all supported by logged `exit=0` commands.
  - *Minor caveats:* `-X dev -W error` (line 1837) and the manual CLI script (line 1835) preceded `sed -n '1,70p' src/taskledger/store.py` (line 1842) and the final `unittest -v` (line 1843), so if `store.py` changed in between, `-X dev -W error` was not re-run after that edit; Limitations discloses POSIX `flock`/`O_NOFOLLOW` and untested live external HTTPS delivery, but omits its identical hardcoded leap-second table (`src/taskledger/schema.py:18-24`).

---

### 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

#### Submission X
1. **Filesystem side effects on rejected `append` & stray `.lock` leak (`src/taskledger/store.py:126-135`, `src/taskledger/query.py:35-41` vs [SPEC.md](SPEC.md#L88-L90)):** `append()` calls `_parent(path, create=True)` and creates `<ledger>.lock` *before* validating `kind`, `tags`, `ts`, `id`, or non-dict `payload` via `schema.make_record()`. Passing invalid inputs against a nonexistent ledger creates the parent directory and `.lock` file on disk before exiting `2`. Worse, `ledger_path()` turns `--ledger ""` or `{"ledger_path": ""}` into `Path(".")` (`path.name == ""`), causing `append` to create a stray `.lock` file in the current working directory before failing. Passing `..` similarly creates `...lock` before failing (`store.py:128`).
2. **Overbroad top-level `OSError`/`ValueError` catching (`src/taskledger/cli.py:69-79`, `src/taskledger/store.py:18-24` vs [SPEC.md](SPEC.md#L76-L78)):** Wrapping `print(json.dumps(result))` inside `except (..., OSError)` misclassifies stdout `BrokenPipeError` as exit `3` (and for `verify`, re-prints JSON to the broken stdout, raising an uncaught `BrokenPipeError`). Bare `except ValueError` conflates unexpected bugs with exit `2`, and `_open()` only converts `ELOOP`/`ENOTDIR` to `IntegrityError` (leaving `IsADirectoryError` as raw `OSError` for library callers).
3. **Full in-memory buffering during `verify`/`append` (`src/taskledger/store.py:63-81, 102-104, 142`):** Materializes all records and payloads into a list on every `verify` and `append` (disclosed in summary, unlike Y's streaming `_chain()`).
4. **Durability / TOCTOU / URL parsing gaps (shared with Y):**
   - `export()` (`src/taskledger/store.py:175-190`) checks destination symlinks/inodes *before* writing the temp file, leaving a TOCTOU window before `os.replace`, and neither `export()` nor `append()` calls `os.fsync()` on the parent directory fd after `os.replace` / file creation ([SPEC.md](SPEC.md#L70-L72)).
   - `webhook._endpoint()` (`src/taskledger/webhook.py:19-35`) accepts URLs with embedded userinfo (silently discarded) and malformed IPv6 netlocs with trailing characters after `]` (e.g., `http://[::1]extra/`).
   - Hardcoded leap-second table through 2016-12-31 (`src/taskledger/schema.py:22-29, 40-42`; disclosed in X's summary).

#### Submission Y
1. **`export` fails on existing write-only (`0200`) / unreadable (`0000`) destinations (`src/taskledger/store.py:174` vs [SPEC.md](SPEC.md#L72,L125-L126)):** Opens an existing `--out` file with `_open_regular(parent, name, os.O_RDONLY)` to check `samestat`. On POSIX, `os.replace` only requires write permission on the parent directory, so replacing a regular `0200`/`0000` snapshot erroneously fails with `PermissionError` -> `IntegrityError` (exit `3`). (X solved this with `os.O_PATH`.)
2. **Overbroad `_parent()` exception trap across `yield` (`src/taskledger/store.py:44-48, 151-158` vs [SPEC.md](SPEC.md#L77-L78)):** Wrapping `yield fd, name` in `except FileNotFoundError -> InputError` / `except OSError -> IntegrityError` means a `FileNotFoundError` raised inside the body (e.g., `os.unlink(temp, dir_fd=parent)` during `_write_snapshot` cleanup at `store.py:157`) is misclassified as `InputError` (exit `2`) instead of exit `3`. Also, if `os.fdopen(fd, "wb")` fails at `store.py:151`, `fd` leaks.
3. **Overflowed JSON floats (`1e999`) accepted by `parse_json` / `config.py` (`src/taskledger/schema.py:36-44`, `src/taskledger/config.py:18` vs [SPEC.md](SPEC.md#L56)):** `json.loads` only supplies `parse_constant`, omitting `parse_float`, so `1e999` decodes to `inf` in `parse_json()` and `load_config()` (caught later by `allow_nan=False` in `canonical()` for records, but leaked in config and direct `parse_json()` calls).
4. **Silent character splitting on string `tags` in `query.query()` (`src/taskledger/query.py:18-21`):** Unlike `schema.new_event()`, `query.query()` omits `isinstance(tags, (str, bytes))`, so `query.query(path, tags="abc")` silently filters for records containing tags `'a'`, `'b'`, and `'c'` instead of raising `InputError`.
5. **Rollback durability gap (`src/taskledger/store.py:116-118` vs [SPEC.md](SPEC.md#L70)):** `_append_line()` calls `os.ftruncate(fd, offset)` on `OSError` without calling `os.fsync(fd)` to persist the truncation.
6. **Reduced concurrency during `export` (`src/taskledger/store.py:163-184`):** Holds `LOCK_SH` on the source ledger across snapshot JSON serialization, disk write, `fsync`, and `os.replace`, blocking concurrent `append` writers for the entire export I/O duration.
7. **Path & timestamp edge cases (`src/taskledger/store.py:22-24`, `src/taskledger/schema.py:66-69`, `src/taskledger/webhook.py:29`):**
   - Trailing slash on a symlinked directory (e.g., `--ledger /tmp/symlink_dir/` or `--out /tmp/symlink_dir/`) triggers `not name` -> `InputError` (exit `2`) before symlink detection (exit `3`, [SPEC.md](SPEC.md#L69)). Passing `.` or `..` to `append` still creates `..lock`/`...lock` before failing with `EISDIR`.
   - `date(year, month, day)` (`schema.py:67`) rejects valid RFC 3339 year `0000` (`0000-01-01T00:00:00Z`).
   - `_endpoint()` (`webhook.py:29`) omits upfront `target.isascii()` validation, deferring rejection to `conn.request` (`webhook.py:55-61`).
8. **Shared durability / TOCTOU / URL / leap-second gaps:** Same missing parent-directory `fsync` after `os.replace` (`store.py:155`) and file/dir creation, same pre-write destination check TOCTOU window (`store.py:174` -> `155`), same userinfo / `http://[::1]extra/` URL acceptance (`webhook.py:17-34`), and same hardcoded leap-second table (`schema.py:18-24, 72-73`, undisclosed in summary).

---

### 4. Overall Winner: **X**

Both submissions are high quality and equally honest (0 unsupported claims each, both disclosing untested live external HTTPS delivery). **X** edges out **Y** overall because while Y has cleaner exception classes (`errors.py`), streaming `verify`/`append`, and cleaner pre-mutation validation in `append`, Y carries more concrete functional, durability, and concurrency edge-case bugs—most notably failing `export` on existing write-only (`0200`) files (`store.py:174`), accepting `1e999` floats in `parse_json`/`config.py`, silently splitting string `tags` in `query.query()`, omitting rollback `fsync`, holding `LOCK_SH` across export I/O, and trapping `FileNotFoundError` across `_parent`'s `yield`. X avoids all of those, verifies the CLI end-to-end via real subprocesses across 45 tests, and documents its limitations even more transparently.
