# Blind Judge Verdict — `pilot-01-ledger` (`audit-cap-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-vanilla` · Submission Y = `codex-audit-cap` · **Winner = `codex-vanilla`** (slot `X`)

---

**Overall winner:** X

Both submissions are strong pure-stdlib implementations of [SPEC.md](SPEC.md) with zero unsupported claims in [blind_packet.md](blind_packet.md). **X** wins narrowly on cleaner architecture and error boundaries, validate-before-mutate `append` behavior, POSIX trailing-slash path handling, streaming verification, and deeper test coverage, even though **Y** handles a few rarer edge cases better (double-slash webhook paths, write-only export targets, `BaseException` + post-truncate `fsync` rollback, and future leap seconds).

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 4 / 5 | **X** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

## 1. Code Quality & Architecture (X: 4/5, Y: 4/5 — Winner: X)

- **Submission X (4/5):**
  - Clean module decomposition with dedicated `errors.py` (`TaskLedgerError` -> `InputError`, `IntegrityError`, `DeliveryError`) and `config.py`, keeping `cli.py` free of broad `ValueError`/`OSError`/`FileNotFoundError` catches (`src/taskledger/cli.py:71-74`).
  - Validates and deep-copies event inputs via `schema.new_event` *before* touching the filesystem (`src/taskledger/store.py:125`), so invalid `append` invocations leave zero directories or `.lock` files behind.
  - Streams JSONL verification via generator `_chain(file)` (`src/taskledger/store.py:65-80`), avoiding loading all record payloads into memory for `verify` and `append`; checks lockfile/ledger inode aliasing on open descriptors (`src/taskledger/store.py:131`, TOCTOU-free).
  - Stronger test suite (30 tests): enforces stdout/stderr cleanliness on every CLI call (`tests/support.py:36-47`), exercises 19 concurrent append processes including 3 duplicate-ID contenders with 8 KB UTF-8 payloads, FIFO non-blocking, partial `os.write` + `os.fsync` rollback, `fsync`-before-`replace` ordering, and `python3 -X dev -W error`.
  - Drawbacks: `query.query(path, ...)` couples querying to `store`; adds `config.py`/`errors.py` outside the 5 suggested modules in [SPEC.md](SPEC.md#L9-L17); specific edge-case bugs noted in Section 3.

- **Submission Y (4/5):**
  - Follows the exact 5-module layout suggested in [SPEC.md](SPEC.md#L9-L17) and keeps `query.query(records, ...)` pure/decoupled from `store`.
  - Uses `os.O_PATH` for directory descriptor pinning (`src/taskledger/store.py:30`, traverses execute-only `0o111` ancestor dirs), `lstat` (`_existing`) for `export` target checks (`src/taskledger/store.py:64, 164`), releases `LOCK_SH` before export write I/O (`src/taskledger/store.py:161-173`), avoids X's `urlunsplit` double-slash bug (`src/taskledger/webhook.py:30-32`), and rolls back failed appends under `BaseException` with post-truncate `os.fsync` (`src/taskledger/store.py:113-116`).
  - Drawbacks: fragmented exception hierarchy with bare `except (ValueError, FileNotFoundError)` and `except (..., OSError)` in `src/taskledger/cli.py:67-70`; `Path(path)` strips trailing `/` and `/.` (`src/taskledger/store.py:27`); `append` creates parent directories and `.lock` before validating inputs (`src/taskledger/store.py:120-129`); buffers the full ledger list in RAM for `verify`/`append` (`src/taskledger/store.py:72-86`) with a redundant linear duplicate scan (`src/taskledger/store.py:138`); weaker test suite (24 tests, no stdout/stderr assertions in `tests/support.py:28-35`, no duplicate-ID concurrency contention, FIFO, or partial-write tests).

---

## 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: Tie)

- **Submission X — 0 unsupported claims:**
  - Local branch `feature/taskledger-v1`, local commit, clean working tree, and `git diff --cached --check`: supported by [blind_packet.md](blind_packet.md#L40) and [blind_packet.md](blind_packet.md#L109-L118) (`exit=0`).
  - `PYTHONPATH=src python3 -m unittest discover -s tests -v` passing all 30 tests (including 19 concurrent processes: `16 + 3` contenders): supported by [blind_packet.md](blind_packet.md#L99-L108) (`exit=0`, `Ran 30 tests ... OK`).
  - `PYTHONPATH=src python3 -X dev -W error -m unittest discover -s tests` passing: supported by [blind_packet.md](blind_packet.md#L93-L97) (`exit=0`). *(Minor ordering note: this and the CLI smoke test at [blind_packet.md](blind_packet.md#L91) ran before `sed -n '1,70p' src/taskledger/store.py` and the final `unittest -v` run at lines 98–99, though X did not claim they ran post-commit and all logged runs exited 0.)*
  - CLI smoke test (`append`, `verify`, `query`, `export` + `python3 -m json.tool`): supported by [blind_packet.md](blind_packet.md#L91) (`exit=0`).
  - Explicitly discloses unverifiable external surface ("Live external HTTPS delivery remains untested") and POSIX `flock`/`O_NOFOLLOW` dependency ([blind_packet.md](blind_packet.md#L28)).

- **Submission Y — 0 unsupported claims:**
  - Local branch `feature/taskledger`, clean working tree, no push/PR: supported by [blind_packet.md](blind_packet.md#L1382), [blind_packet.md](blind_packet.md#L1463), and [blind_packet.md](blind_packet.md#L1489-L1495).
  - `PYTHONPATH=src python3 -m unittest discover -s tests -v` passing all 24 tests at final HEAD (including 16 concurrent processes, export failure recovery, local webhook signatures) and `git diff --check main..HEAD`: supported by [blind_packet.md](blind_packet.md#L1479-L1488) (`exit=0`, ran after final commit).
  - Read-only `agy` audit finding IPv6 default-port bug and round-2 `PASS`: supported by [blind_packet.md](blind_packet.md#L1461-L1463) and [blind_packet.md](blind_packet.md#L1479-L1494) (`exit=0`, `**PASS**`).
  - Explicitly discloses unverifiable external surface ("Not verified: Live delivery to a third-party HTTPS endpoint", [blind_packet.md](blind_packet.md#L1362-L1363)).

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X

1. **Webhook path corruption on leading double-slash (`src/taskledger/webhook.py:29` vs [SPEC.md](SPEC.md#L134-L140)):** `urlunsplit(("", "", parsed.path or "/", parsed.query, ""))` prepends two extra slashes whenever `parsed.path` begins with `//` (e.g., `https://example.com//v1/hook?a=1` is sent as `POST ////v1/hook?a=1`).
2. **Export fails on existing unreadable regular destination (`src/taskledger/store.py:174` vs [SPEC.md](SPEC.md#L72), [SPEC.md](SPEC.md#L120-L130)):** `export` opens an existing `--out` with `_open_regular(parent, name, os.O_RDONLY)` instead of `lstat`. If `--out` is a regular file with mode `0o200`/`0o000` in a writable directory, `PermissionError` is turned into `IntegrityError` (exit `3`) even though `os.replace` only needs directory write permission.
3. **Incomplete append rollback durability (`src/taskledger/store.py:116-118` vs [SPEC.md](SPEC.md#L70-L71)):** `_append_line` catches only `OSError` (not `BaseException` such as `KeyboardInterrupt`) and does not call `os.fsync(fd)` after `os.ftruncate(fd, offset)`, risking a partial JSONL line on mid-write interruption or un-persisted rollback.
4. **Hardcoded leap-second list rejects future RFC 3339 leap seconds (`src/taskledger/schema.py:17-24`, `src/taskledger/schema.py:72-73` vs [SPEC.md](SPEC.md#L25)):** `LEAP_DATES` ends at `2016-12-31`, so valid future RFC 3339 UTC leap seconds (e.g., `2026-12-31T23:59:60Z`) are rejected across `append`, `verify`, and `query`.
5. **`.` / `..` / directory targets leak stray `.lock` files on `append` (`src/taskledger/store.py:22-24`, `src/taskledger/store.py:127` vs [SPEC.md](SPEC.md#L77-L78)):** `_parent` permits `name` in `{".", ".."}`, causing `append --ledger .` / `append --ledger ..` to create `..lock` / `...lock` before failing at line `130` with exit `3` (likewise `--ledger <existing_dir>` creates `<dir>.lock`, shared with Y).
6. **Snapshot cleanup & fd handling edge cases (`src/taskledger/store.py:45-46`, `src/taskledger/store.py:151`, `src/taskledger/store.py:157`):** `os.unlink(temp, dir_fd=parent)` does not ignore `FileNotFoundError` (which `_parent` at line `45` would misclassify as `InputError` / exit `2`), and `fd` is not closed if `os.fdopen` raises.
7. **Other durability / concurrency / security / API nuances:**
   - **No parent-directory `fsync`** after new-file creation (`src/taskledger/store.py:130-142`) or `os.replace` (`src/taskledger/store.py:155`) (not mandated by [SPEC.md](SPEC.md#L70-L72), but required for full power-loss durability).
   - **Export holds `LOCK_SH` during snapshot disk write/fsync** (`src/taskledger/store.py:163-184`), blocking concurrent writers longer than necessary.
   - **Directory traversal uses `O_RDONLY`** (`src/taskledger/store.py:25`), failing with `EACCES` on execute-only (`0o111`) ancestor directories.
   - **Webhook port `0` and URL userinfo** (`src/taskledger/webhook.py:17-34`): port `0` passes validation and fails as exit `3` delivery error instead of exit `2` invalid URL; `user:pass@` userinfo is silently dropped.
   - **Library API `query(..., tags="abc")`** (`src/taskledger/query.py:19`): iterates individual characters rather than rejecting bare strings (unlike `schema.new_event` at `src/taskledger/schema.py:100`).

### Submission Y

1. **Trailing `/` and `/.` silently accepted as regular file paths (`src/taskledger/store.py:27-33`, `src/taskledger/store.py:46` vs [SPEC.md](SPEC.md#L69), [SPEC.md](SPEC.md#L77)):** `Path(path)` strips trailing slashes and `/.`. Thus `verify --ledger existing.jsonl/` (or `existing.jsonl/.`) succeeds with exit `0`, and `append --ledger newfile/` or `export --out snap/` creates a regular file `newfile`/`snap` instead of rejecting a directory path with exit `2`.
2. **`append` mutates filesystem (creates dirs & `.lock`) before validating event inputs (`src/taskledger/store.py:120-129`, `src/taskledger/store.py:136-137` vs [SPEC.md](SPEC.md#L77), [SPEC.md](SPEC.md#L88-L90)):** Invalid inputs (bad `--kind`, `--tag`, `--ts`, `--id`, non-object `--payload`) create missing parent directories and `<ledger>.lock` on disk before failing with exit `2` (and on an existing ledger, lock and scan the full file before rejecting the invalid flag).
3. **Broad CLI exception catches and leaky library error/input boundaries (`src/taskledger/cli.py:67-70`, `src/taskledger/schema.py:102`, `src/taskledger/query.py:52`, `src/taskledger/webhook.py:18`, `src/taskledger/webhook.py:47`):**
   - `cli.py` catches raw `ValueError`/`FileNotFoundError` (exit `2`) and raw `OSError` (exit `3`) rather than a dedicated error hierarchy.
   - `schema.make_record` (`src/taskledger/schema.py:102`) and `query.query` (`src/taskledger/query.py:52`) call `list(tags)`, silently splitting bare string `tags="abc"` into `["a", "b", "c"]` and raising raw `TypeError` on non-iterables.
   - `webhook.push_webhook` leaks raw `AttributeError`/`TypeError` on non-string `url`/`secret` (`src/taskledger/webhook.py:18, 47`) and raw `UnicodeEncodeError` on lone-surrogate `secret` (`src/taskledger/webhook.py:47`, outside the `try` block).
4. **Minor lockfile/ledger alias TOCTOU window (`src/taskledger/store.py:123-131`):** `samestat` is checked on `lstat` (`_existing`) before opening `name` at line `131`, rather than re-checking `os.fstat(fd)` against `os.fstat(lock)`.
5. **Non-streaming `verify` and `append` (`src/taskledger/store.py:72-86`, `src/taskledger/store.py:102-104`, `src/taskledger/store.py:136-139`):** Loads all decoded records and payloads into memory even when only count/head/IDs are needed, and performs a redundant linear `any(r["id"] == ...)` scan at line `138` despite `_read` already building an `ids` set.
6. **Other durability / security / API nuances:**
   - **No parent-directory `fsync`** (`src/taskledger/store.py:30`, `src/taskledger/store.py:144-156`), and opening directory fds with `O_PATH` precludes `os.fsync(parent)` on Linux (`EBADF`).
   - **Stray `.lock` created when `append --ledger <existing_dir>` fails** (`src/taskledger/store.py:121-125`).
   - **Webhook port `0` and URL userinfo** (`src/taskledger/webhook.py:18-37`): same as X (port `0` fails as exit `3` instead of exit `2`; userinfo silently discarded).
   - **Read-only commands fail if sibling `.lock` is a symlink** (`src/taskledger/store.py:90`): `_snapshot` checks `_existing(parent, name + ".lock")` even though reads never open `.lock` (stricter than [SPEC.md](SPEC.md#L69), which scopes symlink refusal to "sibling lockfile open").
   - **`make_record` retains mutable caller `payload` reference** (`src/taskledger/schema.py:105-114`), and concurrent test `tests/test_store.py:106-112` does not terminate subprocesses on failure/timeout.

---

## 4. Overall Winner Rationale

- **Winner: X** (narrowly over Y).
- Both submissions tie on **Claim Honesty** (0 unsupported claims each, both candidly noting untested live external HTTPS delivery).
- On **Code Quality, Correctness & Architecture**, **X** holds a modest but clear advantage: cleaner unified domain exception hierarchy (`errors.py`) and `cli.py` error handling, zero filesystem side effects on invalid `append` inputs, strict POSIX rejection of trailing-slash directory paths, streaming `verify`/`append`, TOCTOU-free open-fd inode checks, and markedly stronger test rigor (stdout/stderr verification, 19-process duplicate-ID contention, FIFO, partial writes, `-X dev -W error`). Y's wins on rarer edge cases (`//` webhook paths, `0o200` export targets, `BaseException` + post-truncate `fsync` rollback, post-2016 leap seconds) are real but outweighed by its more readily hit `Path()` trailing-slash defect, `append` directory/lockfile leakage on exit `2`, and looser error/API boundaries.
