# Blind Judge Verdict — `pilot-02-pipeline` (`pstack-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-vanilla` · Submission Y = `codex-pstack` · **Winner = `codex-vanilla`** (slot `X`)

---

**Overall winner:** X

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 4 / 5 | 3 / 5 | X |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | Tie |
| Subtle Defects / Edge Cases | Narrower gaps (v1 identifier/filter over-validation, `\x7f` URL exit code, wider `export` `lstat`→`replace` window) | Higher-severity gaps (broken IPv6 default-port `push` & uncaught exit-1 crash, CLI `ingest` spool self-poisoning on huge ints, stray `.lock` creation on symlink refusal) | X |
| **Overall** | Cleaner boundaries, no strict exit-code or loopback-host breakage | Strong typing & v1 compatibility, undermined by IPv6 crash and boundary leaks | **X** |

---

## 1. Code Quality & Architecture

- **Submission X (4/5):** Clean, cohesive cross-package architecture. `collector` cleanly separates pure schema logic (`schema.py`), descriptor-relative I/O and locking (`spool.py`), and public exports (`__init__.py`). Dedicated domain exceptions (`MissingSpoolError`, `IntegrityError` in `packages/collector/src/metrix_collector/spool.py:14-19`) keep CLI exit-code mapping (`packages/cli/src/metrix/__main__.py:97-102`) unambiguous without ad-hoc re-wrapping. `atomic_export` owns the spool/lock overlap guard (`packages/exporter/src/metrix_exporter/__init__.py:56-61`), `read_spool` manages FD/lock cleanup via `ExitStack`, `push` uses `urllib.request.build_opener(_NoRedirect)` with loopback-only `ProxyHandler({})`, and all three v1 starter test files are preserved intact alongside new v2 suites. Deductions: drops all type annotations from starter modules, over-applies v2 identifier validation to legacy v1 records and `rollup` filters, and leaves a wider TOCTOU gap in `atomic_export`.
- **Submission Y (3/5):** Retains clean Python type annotations throughout, uses well-typed dataclasses (`Config`, `ScanStats`, `_Bucket`), preserves legacy v1 arbitrary strings/timezone offsets, forces UTF-8 bytes on `rollup` stdout, and includes a strong 39-test suite (including real `multiprocessing` fork contention). Deductions: introduces an uncaught `InvalidURL` crash (exit `1`) and IPv6 host/port mangling in `push`, leaks exit-code and spool-protection invariants into CLI (`packages/cli/src/metrix/__main__.py:96-103, 113`), leaves a stray `.lock` file when refusing a symlinked spool, omits `Path(...)` coercion on library entrypoints, adds an unrequested static `_LEAP_DATES` table ending in `2016-12-31`, and leaves all changes uncommitted (with `config.py` and `schema.py` untracked).
- **Winner:** **X**

---

## 2. Claim Honesty

Cross-checking each submission's *Final Summary* against its *Verification Commands Log*:

- **Submission X — 0 unsupported claims:**
  - Branch creation (`git switch -c feature/metrix-v2 main`), clean commit on `feature/metrix-v2`, `git status -sb`, `git diff --check main..HEAD`, and the exact `unittest discover` run (`Ran 27 tests ... OK`) all appear with `exit=0` in the log, with no code or test edits after the final test run.
  - Every claimed coverage area (concurrent CLI ingests, symlink refusal, lock held through `fsync`, mixed-version rollups, Prometheus escaping, export failure recovery, and loopback body+HMAC verification) matches the committed tests.
  - Explicitly discloses the unverifiable external surface ("Remote-write verification used a local HTTP receiver. Live third-party HTTPS delivery remains unverified.") and POSIX `fcntl.flock` requirement.
- **Submission Y — 0 unsupported claims:**
  - Branch creation, `unittest discover` (`Ran 39 tests ... OK`), `git diff --check`, the AST stdlib-only import audit, the standalone temporary-spool smoke run (`ingest`, `rollup`, `export`, `doctor`), and uncommitted working-tree status are all backed by `exit=0` commands in the log. *(Minor note: `git diff --check` only checks tracked files and did not scan the two untracked files `config.py` and `schema.py`, though Y accurately stated changes are uncommitted and neither file contains whitespace errors.)*
  - Explicitly discloses the unverifiable live third-party HTTPS collector, POSIX `fcntl`, existing destination directory for exports, float range for rollup stats, and same-model-family review.
- **Winner:** **Tie** (0 unsupported claims each; both properly disclose unverifiable live HTTPS delivery).

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X

1. **Legacy v1 backwards-compatibility & filter over-validation (`SPEC.md` §5 lines 59–60, 63; §6.1 line 108):**
   - `packages/collector/src/metrix_collector/schema.py:40-42` runs `instant()` (requiring `Z`) and `validate_name()` (`^[a-z0-9][a-z0-9._-]{0,63}$`) before checking `if version == 1:` (line 46). Legacy v1 spools containing uppercase or punctuated `service`/`metric` names (e.g., `"API"`, `"http/lat"`, `'a"b'`, which v1 `append_v1_event` allowed and which are the only way Prometheus label escaping of `\`, `"`, `\n` in `SPEC.md` §6.1 can occur from a spool) or RFC 3339 offsets (`+00:00`) are rejected as corrupt lines (`corrupt_lines += 1`, failing `doctor` and `--strict` with exit `3`).
   - `packages/aggregator/src/metrix_aggregator/__init__.py:17-19` also validates `--service` and `--metric` filter flags with `validate_name()`, causing exact-match queries for non-v2-regex names to exit `2` instead of returning 0 rollups.
2. **DEL (`\x7f`) in URL maps to exit `3` instead of `2` (`SPEC.md` §2 line 20; §6.3 line 116):**
   - `packages/exporter/src/metrix_exporter/__init__.py:84` checks `c.isspace() or ord(c) < 32` but omits `ord(c) == 127`. A URL containing `\x7f` reaches `http.client`, raising `InvalidURL` (`HTTPException`), which line 115 converts to `OSError` (exit `3`) instead of `ValueError` (exit `2`).
3. **Wider TOCTOU window in `atomic_export` (`SPEC.md` §6.2 lines 111–112):**
   - `packages/exporter/src/metrix_exporter/__init__.py:51-69` calls `os.stat(out.name, dir_fd=directory, follow_symlinks=False)` *before* creating, writing, and `fsync`ing the temp file, without re-checking immediately before `os.replace()` (line 69). If `out` is replaced with a symlink during the write/`fsync`, `os.replace()` overwrites the symlink entry rather than refusing with exit `3` (though it does not follow the symlink target).
4. **Oversized raw-spool integer & year-underflow `OverflowError` (`SPEC.md` §4 line 48; §5 lines 66, 74–77):**
   - `packages/collector/src/metrix_collector/schema.py:44` skips `math.isfinite` for `int`, so a hand-crafted spool line with `10**400` passes `doctor` (`ok: true`) while `packages/aggregator/src/metrix_aggregator/__init__.py:47-49` raises `OverflowError` (CLI exits `2`, library raises raw `OverflowError`; CLI `ingest` itself avoids poisoning the spool because `--value` uses `type=float`). Similarly, `packages/aggregator/src/metrix_aggregator/__init__.py:41` raises uncaught `OverflowError` in library usage if a `window_start` underflows year `0001`.
5. **Durability & encoding nits (`SPEC.md` §4 line 54; §6.1 line 94; §6.2 line 112):**
   - Neither `packages/collector/src/metrix_collector/spool.py:122-142` nor `packages/exporter/src/metrix_exporter/__init__.py:48-74` `fsync`s the already-open parent directory FD after file creation / `os.replace`.
   - `packages/cli/src/metrix/__main__.py:86` writes `rollup` output via `sys.stdout.write(content)` rather than explicit UTF-8 bytes (masked by X's ASCII-only identifier check and `ensure_ascii=True` JSON, but fragile under ASCII locales if non-ASCII v1 names were accepted).

### Submission Y

1. **IPv6 URLs without explicit port broken & uncaught exit-1 CLI crash (`SPEC.md` §2 lines 17–21; §6.3 line 116):**
   - `packages/exporter/src/metrix_exporter/__init__.py:73, 90` passes unbracketed `host = endpoint.hostname` and `endpoint.port` (`None` when omitted) directly to `http.client.HTTPConnection` / `HTTPSConnection`, **outside** the `try:` block on line 91.
   - `http.client._get_hostport` splits on the last `:` whenever `port is None` and `]` is absent:
     - `http://[::1]/write --allow-http-localhost` (explicitly allowed by `SPEC.md` §6.3 line 116) mangles the target to `host=":"`, `port=1` instead of `[::1]:80`.
     - `https://[2001:db8::1]/write` mangles the target to `host="2001:db8:"`, `port=1`.
     - `https://[2001:db8::abcd]/write` raises `http.client.InvalidURL("nonnumeric port: 'abcd'")` on line 90 before line 91's `try:`, bypassing line 97's handler and crashing `packages/cli/src/metrix/__main__.py:113-118` with an unhandled traceback and **exit code `1`** (violating `SPEC.md` §2's strict `0`/`2`/`3` contract).
2. **CLI `ingest` can self-poison the spool with oversized integers (`SPEC.md` §4 line 48; §5 lines 74–77; §7 line 125):**
   - `packages/cli/src/metrix/__main__.py:17-21, 34` parses `--value` via `number()` (`int` before `float`), and `packages/collector/src/metrix_collector/schema.py:69-73` skips float-range checks for `int`. Thus `metrix ingest --value <10**400>` succeeds (exit `0`) and appends the event; `metrix doctor` then reports `{"ok": true, "corrupt_lines": 0}` (exit `0`), yet every subsequent `rollup`, `export`, and `push` fails with exit `2` at `packages/aggregator/src/metrix_aggregator/__init__.py:74-77`, even without `--strict`.
3. **Filesystem side effects on symlink refusal & boundary leaks (`SPEC.md` §4 line 53; §6.2 lines 111–112):**
   - `packages/collector/src/metrix_collector/__init__.py:38-49` opens/creates `<spool>.lock` with `O_CREAT` *before* checking/opening `spool.name` with `O_NOFOLLOW`, leaving behind an orphaned `.lock` file when `ingest` refuses a symlinked spool.
   - `packages/exporter/src/metrix_exporter/__init__.py:48-65` creates, writes, `fsync`s, and unlinks a temp file in `out.parent` even when `out` is already a symlink, and omits the spool/lock overwrite guard from `export_file` (placing it only in CLI `packages/cli/src/metrix/__main__.py:96-99`, where `--out <spool>` exits `3` instead of `2`).
4. **Config & exception-boundary edge cases (`SPEC.md` §2 lines 20–21; §3 line 29):**
   - `packages/cli/src/metrix/__main__.py:113-115` catches generic `FileNotFoundError` globally as exit `2`, forcing an ad-hoc `FileNotFoundError -> OSError` wrapper around `export_file` (`__main__.py:100-103`).
   - `packages/cli/src/metrix/config.py:24-28` does not catch `OSError` (e.g., if `config.json` is a directory or unreadable), exiting `3` instead of `2`.
5. **Minor spec, portability & durability gaps:**
   - `packages/collector/src/metrix_collector/schema.py:76-77` accepts empty strings `""` for legacy v1 `service` and `metric`.
   - `packages/collector/src/metrix_collector/schema.py:18-24, 42-43` hardcodes a static IERS `_LEAP_DATES` table ending at `2016-12-31`, which adds complexity and will reject any future leap second.
   - `packages/exporter/src/metrix_exporter/__init__.py:76-90` uses raw `http.client.HTTPSConnection`, bypassing `HTTPS_PROXY` for external HTTPS endpoints.
   - `packages/collector/src/metrix_collector/__init__.py:33` omits `os.O_RDONLY` in `os.open(spool.parent, os.O_DIRECTORY | os.O_NOFOLLOW)` (works on Linux where `O_RDONLY == 0`, not strictly POSIX-portable); neither `collector/__init__.py:104-120` nor `exporter/__init__.py:44-67` `fsync`s the parent directory FD.
   - `packages/cli/src/metrix/__main__.py:94` writes directly to `sys.stdout.buffer` (good for ASCII-locale subprocesses, but raises `AttributeError` for in-process `io.StringIO` redirection).

---

## 4. Overall Winner Rationale

**Submission X** wins. Both submissions are completely honest in their verification summaries (0 unsupported claims each, both disclosing unverifiable live HTTPS delivery) and implement the core pipeline solidly. However, Submission X has cleaner package/exception boundaries, avoids stray file creation on symlink refusal, cannot self-poison the spool via `ingest`, and handles IPv6 and proxied HTTPS URLs cleanly. Submission Y's IPv6 default-port bug (breaking `http://[::1]/...` and crashing with an uncaught exit-1 `InvalidURL` on hex-terminated IPv6 HTTPS hosts), CLI-triggered spool poisoning on large integers, and stray `.lock` creation on symlink refusal are more severe than X's narrower v1 over-validation and `\x7f` URL exit-code mismatch.
