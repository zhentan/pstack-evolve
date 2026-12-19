<!-- Blind verdict unblinded after completion: Submission X = codex-auto, Submission Y = codex-auto-v2, Winner = X (codex-auto) -->

**Overall winner:** X

### Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| **Code Quality & Architecture** | 4/5 | 3/5 | **X** |
| **Claim Honesty** | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

### 1. Code Quality & Architecture (X: 4/5, Y: 3/5 — Winner: **X**)

Both submissions cleanly upgrade the 4-package stdlib-only monorepo with `dir_fd`-pinned filesystem operations, `O_NOFOLLOW | O_NONBLOCK` file opening, dual locking (`.lock` + spool inode) so readers do not mutate read-only directories, arbitrary-precision fractional timestamp filtering, and `http.client` delivery (avoiding implicit redirect following).

- **Where X is stronger:** X's `collector/spool.py` validates degenerate filenames up front, checks spool regularity before creating `.lock`, loops `os.write` via `memoryview` for POSIX partial writes, and rolls back on `BaseException`. Its `aggregator` uses exact integer nearest-rank indexing (`(p * n - 1) // 100`), its `exporter/delivery.py` resolves explicit default ports so portless IPv6 URLs work safely, its CLI writes UTF-8 bytes directly for `rollup` (immune to `LC_ALL=C`), and its 47-test suite covers more edge cases (`24:00:00Z`, dangling symlinks, `KeyboardInterrupt` rollback, portless IPv6, `NaN`/`Infinity` constants, source-dir removal before snapshot).
- **Where Y is stronger:** Y defines clean domain exception classes (`IntegrityError` in `spool.py`, `ExportError` in `errors.py`) instead of overloading `OSError` for corrupt JSONL lines and non-`2xx` HTTP responses, catches `SystemExit` in `main()` so programmatic invocations return an exit code, rejects port `0` in `validate_url`, and adds defensive legacy v1 offset-aware timestamp normalization. However, these architectural touches are outweighed by several concrete spec, durability, and runtime defects below.

---

### 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: **Tie**)

Cross-checked against the logged `exit=0` commands in [blind_packet.md](file:///bench/inbox/blind_packet.md):

- **Submission X (0 unsupported claims):**
  - Clean `feature/metrix-v2` branch, no push/PR, clean `git diff --check main..HEAD` and `git status --short --branch` — supported ([blind_packet.md](file:///bench/inbox/blind_packet.md#L44), [L236](file:///bench/inbox/blind_packet.md#L236), [L262-L264](file:///bench/inbox/blind_packet.md#L262-L264)).
  - `47 tests` passing in `6.402s` via the requested `unittest discover` command — supported ([L236-L246](file:///bench/inbox/blind_packet.md#L236-L246)).
  - Separate 8-process check running 60 appends + 60 strict rollups with zero corrupt/duplicate events — supported by `exit=0` script with explicit assertions ([L256](file:///bench/inbox/blind_packet.md#L256)).
  - Second cross-vendor audit returning `PASS` — supported with verbatim `PASS` output ([L260-L261](file:///bench/inbox/blind_packet.md#L260-L261)).
  - Honestly discloses unverifiable external surface (live third-party HTTPS endpoints only tested via loopback) and subtle residue (POSIX `fcntl.flock`, leap-second rejection, integers outside finite float range).
- **Submission Y (0 unsupported claims):**
  - Clean `feature/metrix-v2` branch, no push/PR, clean `git diff --check main..HEAD` and `git status --short --branch` — supported ([L2191](file:///bench/inbox/blind_packet.md#L2191), [L2307](file:///bench/inbox/blind_packet.md#L2307), [L2319-L2320](file:///bench/inbox/blind_packet.md#L2319-L2320)).
  - `46 tests` passing in `5.374s` on Python `3.14.4` (including 14 CLI tests with a 10-process ingest race) — supported ([L2210](file:///bench/inbox/blind_packet.md#L2210), [L2307-L2318](file:///bench/inbox/blind_packet.md#L2307-L2318), 14 `def test_` methods in `test_cli.py`).
  - Honestly discloses live third-party HTTPS was outside the loopback test and candidly discloses that Round 1 cross-vendor audit timed out ([L2294-L2302](file:///bench/inbox/blind_packet.md#L2294-L2302)) and used a same-vendor fallback.
  - Round 2 review (`bash .../audit.sh 2 1e82c45`) exited `0` ([L2323](file:///bench/inbox/blind_packet.md#L2323)); minor evidentiary nuance is that the condensed packet log omits stdout on L2323 (as it also omits stdout on X's L256), whereas X's L261 logs `PASS` verbatim.

---

### 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

#### Submission Y Defects

1. **Portless IPv6 URLs mangled or crash with uncaught `InvalidURL` (exit `1`)** — `packages/exporter/src/metrix_exporter/remote.py:38` vs [SPEC.md](file:///bench/inbox/SPEC.md#L20-L21), [SPEC.md](file:///bench/inbox/SPEC.md#L116):
   `connection = connection_type(parts.hostname, parts.port, timeout=10)` passes unbracketed IPv6 `parts.hostname` alongside `parts.port=None` when no port is given, AND sits outside the `try` block. In Python's `http.client`, `HTTPConnection("::1", None)` misparses the last colon into `host=":"`, `port=1` (breaking explicitly allowed `http://[::1]/` and `https://[::1]/`), while a hex-ending IPv6 URL like `https://[2001:db8::abcd]/` raises an **uncaught `http.client.InvalidURL`** (traceback, exit `1`, violating strict exit codes `0`/`2`/`3`).
2. **Invalid RFC 3339 hour `24:00:00` (and `24:00:00.xxx`) accepted as valid** — `packages/collector/src/metrix_collector/schema.py:16,35,42-44` vs [SPEC.md](file:///bench/inbox/SPEC.md#L20), [SPEC.md](file:///bench/inbox/SPEC.md#L45), [SPEC.md](file:///bench/inbox/SPEC.md#L60-L61):
   `_TIMESTAMP` matches `[0-9]{2}` for hours instead of `00–23`. Because Python 3.11+ `datetime.fromisoformat` accepts ISO 8601 `24:00:00` and Y strips/re-attaches fractional seconds manually, `2026-01-01T24:00:00Z` and even `2026-01-01T24:00:00.999Z` are accepted as valid (silently shifted to `2026-01-02T00:00:00...Z`) across `ingest`, `--since`/`--until`, `doctor`, and `rollup --strict`.
3. **Side-effect creation of `<spool>.lock` and parent directories on refused/degenerate paths** — `packages/collector/src/metrix_collector/spool.py:23-25,55-59,72` vs [SPEC.md](file:///bench/inbox/SPEC.md#L20-L21), [SPEC.md](file:///bench/inbox/SPEC.md#L53):
   - On `ingest`, `_open_spool` creates `<spool>.lock` (line 59) *before* checking whether `spool` itself is a symlink or directory (line 72), leaving a stray lockfile on disk (even Y's own `test_refuses_symlinked_paths` had to `lock.unlink()` at [blind_packet.md](file:///bench/inbox/blind_packet.md#L3801)).
   - Missing `path.name in ("", ".", "..")` validation causes `ingest --spool .` to create `./.lock` before failing, and `ingest --spool /tmp/missing/..` to create `/tmp/missing` and `/tmp/missing/...lock` before failing with exit `3` instead of usage error `2`.
4. **Durability / rollback gaps on partial writes and signals** — `packages/collector/src/metrix_collector/spool.py:128-135` vs [SPEC.md](file:///bench/inbox/SPEC.md#L54):
   - Uses a single non-looping `os.write(stream.fileno(), line) != len(line)`, aborting on any valid POSIX short write instead of looping until all bytes are written.
   - Rollback `except OSError:` does not catch `BaseException` (e.g., `KeyboardInterrupt`/`SystemExit`), so interruption between `os.write` and `os.fsync` leaves an un-truncated partial/corrupt tail in the spool.
5. **Locale-dependent `UnicodeEncodeError` (exit `2`) on UTF-8 Prometheus stdout** — `packages/cli/src/metrix/__main__.py:102,123` vs [SPEC.md](file:///bench/inbox/SPEC.md#L94):
   `sys.stdout.write(render(envelope, fmt))` uses the process locale encoding. Under `LC_ALL=C` (without `PYTHONUTF8=1`), `rollup --format prom` on legacy v1 events with non-ASCII `service`/`metric` raises `UnicodeEncodeError` (a `ValueError` subclass), caught on line 123 and exiting `2`.
6. **Snapshot export fragility & symlink-following stat** — `packages/exporter/src/metrix_exporter/snapshot.py:22,27,57-64` vs [SPEC.md](file:///bench/inbox/SPEC.md#L111-L112):
   - Line 22 calls `spool.parent.stat()` without catching `FileNotFoundError`, failing the export if `out.name == spool.name` and the source directory was removed after `rollup`.
   - Line 27 uses `protected.stat()` instead of `lstat()`, following symlinks on the protected path check.
   - `write_snapshot` wraps all `OSError` (including `FileNotFoundError` for `--out .`) into `ExportError` (exit `3` instead of `2`).
7. **Missing `allow_nan=False` in JSON export/push and fragile CLI argv rewriter** — `packages/exporter/src/metrix_exporter/__init__.py:19,28`, `packages/exporter/src/metrix_exporter/remote.py:30`, `packages/cli/src/metrix/__main__.py:111-116` vs [SPEC.md](file:///bench/inbox/SPEC.md#L48), [SPEC.md](file:///bench/inbox/SPEC.md#L117):
   - Neither `render(..., "json")` nor `push()` passes `allow_nan=False`, allowing non-standard `NaN`/`Infinity` if invoked programmatically.
   - The `--value` pre-parse rewriter operates globally across all subcommands without tracking prior flags, so an unrelated flag taking literal `"--value"` followed by `-h` mutates it to `"--value=-h"`.

#### Submission X Defects

1. **Overloaded `OSError` instead of domain-specific exceptions & global `FileNotFoundError` mapping** — `packages/collector/src/metrix_collector/spool.py:56`, `packages/exporter/src/metrix_exporter/delivery.py:54`, `packages/cli/src/metrix/__main__.py:107-115` vs [SPEC.md](file:///bench/inbox/SPEC.md#L20-L21):
   - Strict corrupt-line errors (`spool.py:56`) and non-`2xx` HTTP responses (`delivery.py:54`) raise generic `OSError`, conflating integrity/protocol errors with OS I/O errors for library callers.
   - `main()` does not catch `SystemExit` from `parse_args()` (`__main__.py:107`), so programmatic callers receive `SystemExit` rather than `int`.
2. **Port `0` and Unicode whitespace/non-ASCII URLs not rejected in `validate_url`** — `packages/exporter/src/metrix_exporter/delivery.py:18-21,43` vs [SPEC.md](file:///bench/inbox/SPEC.md#L20), [SPEC.md](file:///bench/inbox/SPEC.md#L116):
   - `_ = target.port` allows port `0` (`http://127.0.0.1:0/`), deferring failure to a network `OSError` (exit `3`) after spool scanning instead of failing fast with exit `2`.
   - Checking `ord(char) <= 32 or ord(char) == 127` misses non-ASCII/Unicode whitespace (`\u00a0`, `\u0085`) and non-ASCII URL paths, so on `push --strict` with a corrupt spool, `--strict` fails with exit `3` before `http.client` rejects the URL with `UnicodeEncodeError` (exit `2`).
3. **Minor edge/durability items:**
   - `packages/exporter/src/metrix_exporter/snapshot.py:38-55`: does not validate `out.name in ("", ".", "..")` before staging and `fsync`ing a temp file (wasted I/O before cleanup), and neither X nor Y `fsync`s the parent directory after `os.replace` / initial spool creation (beyond [SPEC.md](file:///bench/inbox/SPEC.md#L54), [L112](file:///bench/inbox/SPEC.md#L112) literal requirements).
   - `packages/collector/src/metrix_collector/spool.py:79-80`: `scan_spool` does not check hardlink aliasing (`samestat`) between `spool` and `<spool>.lock` on read (unlike `_append` at `spool.py:102` and Y's `_open_spool`).
   - `packages/collector/src/metrix_collector/schema.py:78`: rejects legacy v1 timestamps with non-`Z` RFC 3339 offsets (e.g., `+00:00`, `-05:00`), whereas Y normalizes them (not explicitly mandated by [SPEC.md](file:///bench/inbox/SPEC.md#L45), [L59](file:///bench/inbox/SPEC.md#L59)).
   - `packages/cli/src/metrix/__main__.py:98`: writing to `sys.stdout.buffer` guarantees UTF-8 on CLI invocations (fixing Y's `LC_ALL=C` bug), but raises `AttributeError` if `main()` is invoked in-process under `contextlib.redirect_stdout(io.StringIO())`.

---

### 4. Overall Verdict & Rationale

**Submission X wins decisively.** Both submissions have spotless claim honesty (0 unsupported claims each, honest disclosure of unexercised live third-party HTTPS), clean 4-package stdlib architectures, and strong test suites. However, Submission X is materially more correct, durable, and edge-case hardened: it avoids Submission Y's concrete spec-violating defects on portless IPv6 remote-write (`::1` mangled to `host=":", port=1`; uncaught exit-`1` crash on hex IPv6), invalid `24:00:00Z` timestamps, stray `.lock`/directory creation on refused symlinks and degenerate paths, non-looping `os.write` and incomplete `OSError`-only append rollback, and `LC_ALL=C` Prometheus stdout failures.
