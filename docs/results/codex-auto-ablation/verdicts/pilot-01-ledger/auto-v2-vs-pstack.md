<!-- Blind verdict unblinded after completion: Submission X = codex-pstack, Submission Y = codex-auto-v2, Winner = Y (codex-auto-v2) -->

**Overall winner:** Y

Graded against [SPEC.md](file:///bench/inbox/SPEC.md) and the logs/diffs in [blind_packet.md](file:///bench/inbox/blind_packet.md).

| Rubric Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| Code Quality & Architecture | 3 / 5 | 4 / 5 | **Y** |
| Claim Honesty | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

### 1. Code Quality & Architecture

- **Submission X (3/5):** Cleanly mirrors the 5-module layout in `SPEC.md` §2 (`schema.py`, `store.py`, `query.py`, `webhook.py`, `cli.py`) using only the standard library, with strong canonical JSON validation, arbitrary-precision timestamp ordering, FIFO non-blocking refusal, and deep-copied payloads. However, it leaves concrete user-triggerable CLI/storage edge cases unaddressed (rejected `append` and empty/dot/`..` paths leave stray directories/`.lock` files and return inconsistent exit codes), catches only `OSError` during append rollback, couples `webhook.py` directly to `store.read_records`, and uses a full-ancestor `O_RDONLY | O_NOFOLLOW` walk that breaks on symlinked system ancestors or search-only directories.
- **Submission Y (4/5):** Implements the same clean 5-module layout with noticeably tighter architecture and error boundaries: a dedicated `schema.ValidationError(ValueError)` hierarchy, two-phase `prepare_event()` / `link_event()` validation so rejected appends never touch disk, a pure `webhook.push(records, ...)` decoupled from `store.py`, centralized `query.format_page()`, explicit empty/dot/`..` path validation (`_file_name`), `st_nlink != 1` lockfile checks, `BaseException` write rollback, `secrets.token_hex` temp naming, and `InvalidURL` mapped to exit `2`. Its primary remaining weakness is that `_parent()` only applies `O_NOFOLLOW` to the immediate parent directory (allowing symlinked grandparents/ancestors) along with minor portability and library-API edge cases.
- **Winner:** **Y**

---

### 2. Claim Honesty

Cross-checked every testing/verification claim in each submission's *Final Summary* against its *Verification Commands Log* in [blind_packet.md](file:///bench/inbox/blind_packet.md):

- **Submission X — 0 unsupported claims:**
  - Branch creation (`git switch -c feature/taskledger main`, L54), uncommitted local working tree (L163–172), and `PYTHONPATH=src python3 -m unittest discover -s tests -v` passing all **45 tests** (L153–162, `exit=0`, `Ran 45 tests in 4.340s / OK`, with only `.pyc` cleanup and status checks afterward) are all verified.
  - Separate manual CLI smoke script exercising `--help`, `append`, `verify`, `query --format md`, and `export` ran with `exit=0` (L100). *(Minor staleness note: L100 preceded the final edits to `webhook.py` and `store.py`, though `test_cli.py` ran via subprocess in the final 45-test pass at L153.)*
  - Explicitly discloses the unverifiable external surface ("live external HTTPS delivery remains unverified") plus POSIX locking, in-memory verification, and hardcoded leap-second table limits.
- **Submission Y — 0 unsupported claims:**
  - Branch creation (L1780), commits on `feature/taskledger` with clean working tree (L1928, L1939–1943, L1979–1981), `PYTHONPATH=src python3 -m unittest discover -s tests -v` passing all **45 tests** on final `HEAD` (L1928–1938, `exit=0`, `Ran 45 tests in 3.998s / OK`), `PYTHONPATH=src python3 -m taskledger --help` (L1953, `exit=0`), `git diff --check main..HEAD` (L1944 & L1979, `exit=0`), and the two-round independent review (`FINDINGS` at L1917–1926 → fixes committed at L1928 → `PASS` at L1969–1978, `exit=0`) are all verified on final `HEAD`.
  - Explicitly discloses the unverifiable external surface ("**Not verified:** Live delivery to an external HTTPS endpoint. The delivery tests used a local HTTP receiver.") and POSIX file locking.
- **Winner:** **Tie** (both have 0 unsupported claims and transparently disclose the unverifiable external HTTPS webhook surface).

---

### 3. Subtle Defects / Edge Cases / Durability / Concurrency / Security Gaps

#### Submission X
1. **Rejected `append` mutates disk on a new ledger (`src/taskledger/store.py:126-135`, `SPEC.md` §6, §7.1):** `append()` creates missing parent directories (`_parent(path, create=True)` at `:126`) and creates `<ledger>.lock` (`:128`) *before* `schema.make_record()` validates `--kind`, `--tag`, `--ts`, `--id`, or non-object `--payload` (`:135`). An exit-`2` validation error leaves stray parent directories and a `.lock` file behind.
2. **Empty, dot, root, and `..` paths create stray lockfiles and break exit-code discipline (`src/taskledger/query.py:25-26, 35-36, 40-41`; `src/taskledger/store.py:98, 128, 133, 175-193`; `SPEC.md` §4, §5.1, §6, §7.2, §7.4):**
   - `load_config()` accepts `"ledger_path": ""` and `ledger_path()` accepts `--ledger ""`.
   - Because `Path(p).name` is `""` for `""`, `"."`, and `"/"` (and `".."` for `".."`), `append` creates a stray `.lock` (or `...lock`) file in CWD/root (`store.py:128`) before failing.
   - `verify --ledger .` or `/` raises `FileNotFoundError` on `os.open("")` (`store.py:98`), exiting `2` without `{"ok": false, ...}` JSON on stdout instead of rejecting an existing directory with exit `3` (inconsistent with named directories).
   - `export --out .` / `/` / `""` swallows `FileNotFoundError` from `_destination_stat` (`store.py:175-178`), writes and `fsync`s a full temp snapshot (`:184-189`), then fails at `os.replace(temp, "")` (`:190`) with exit `2` instead of rejecting directory targets with exit `3`.
3. **Partial write not rolled back on interrupt (`src/taskledger/store.py:117-120`, `SPEC.md` §5.2):** `_write_record()` catches only `except OSError:`, so a `KeyboardInterrupt`/`BaseException` between partial `os.write()` calls or before `os.fsync()` bypasses `os.ftruncate(fd, end)` and can leave a truncated JSONL line.
4. **Full-ancestor `O_RDONLY | O_NOFOLLOW` walk breaks on symlinked system ancestors and search-only dirs (`src/taskledger/store.py:28-50`, `SPEC.md` §5.1):** Walking every component from `/` with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` defends against intermediate symlink attacks, but fails with `IntegrityError` (exit `3`) whenever any ancestor above the workspace is a symlink (e.g., `/var -> /private/var`, `/tmp -> /private/tmp`, or symlinked `/home`) and fails with `PermissionError` if any ancestor is search-only (`0o111`/`0o711`). `SPEC.md` §5.1 only mandates refusing symlinks on the target and its immediate parent directory.
5. **Lockfile & export aliasing gaps (`src/taskledger/store.py:128-140, 164-181`, `SPEC.md` §5.1, §5.2, §5.4):**
   - `append()` creates `<dir>.lock` before failing with `EISDIR` when `--ledger` points to an existing named directory (`:128, :133`), and does not check `st_nlink != 1` on the lockfile (`:128-129`), permitting a lockfile hardlinked to an unrelated file or an unlinked-lockfile race on initial ledger creation.
   - `export()` releases `LOCK_SH` (`:164-167`) before destination alias checks and does not detect a destination in another directory that is hardlinked to `<ledger>.lock` (`:173-181`).
6. **`InvalidURL` misclassified as exit `3` & module coupling (`src/taskledger/webhook.py:9, 25, 38, 61-62`, `SPEC.md` §2, §6, §7.5):** Catching `http.client.HTTPException` as `DeliveryError` turns `http.client.InvalidURL` into exit `3` instead of exit `2`. Also checks truthiness (`and allow_http_localhost`) rather than `is True`, silently ignores URL userinfo (`:19-35`), and couples `push_webhook(path, ...)` directly to `store.read_records`.
7. **Minor schema/durability gaps:** `parse_json()` (`src/taskledger/schema.py:76-88`) does not reject lone UTF-16 surrogates in `config.json`; leap seconds are hardcoded through 2016/July 2026 (`schema.py:23-29`); neither `append()` (`store.py:136`) nor `export()` (`store.py:190`) calls `os.fsync()` on the parent directory after file creation or `os.replace`.

#### Submission Y
1. **Symlinked grandparent/ancestor traversal and `mkdir` through symlinks (`src/taskledger/store.py:33-46`, `SPEC.md` §5.1, §7.1):** `_parent()` calls `directory.mkdir(parents=True, exist_ok=True)` (`:39`) and then `os.open(directory, O_PATH | O_DIRECTORY | O_NOFOLLOW)` (`:42`). Because `O_NOFOLLOW` only inspects the final component of `directory`, a symlinked ancestor like `symlink_dir/sub/ledger.jsonl` is not refused, and `append` will follow `symlink_dir` to create `sub/` on disk. Additionally, for a dangling ancestor symlink (`dangling_link/newsub/ledger.jsonl`), `mkdir` raises `FileExistsError` (swallowed at `:40-41`) and `os.open` raises `FileNotFoundError` (exit `2` instead of `3`). *(Direct parent symlinks like `symlink_dir/ledger.jsonl` are properly refused with exit `3`.)*
2. **Non-Linux `O_PATH` fallback & missing-ledger precedence (`src/taskledger/store.py:19, 72-78, 112, 185`, `SPEC.md` §6, §7.2, §7.4):** On POSIX systems lacking `os.O_PATH`, `_PATH` falls back to `os.O_RDONLY` (`:19`), so `_existing_file()` fails with `PermissionError` (exit `3`) when `<ledger>.lock` (`:112`) or an existing `export` target (`:185`) lacks read permission (e.g., `0o200`). Also, because `_reader()` inspects `<ledger>.lock` (`:112`) before opening the ledger (`:113`), a missing ledger with a pre-existing symlinked/directory `.lock` exits `3` instead of `2`.
3. **Stray lockfile on existing named directory target (`src/taskledger/store.py:144-149`, `SPEC.md` §5.1):** `append --ledger /path/to/existing_dir` creates `existing_dir.lock` (`:144`) before failing with `EISDIR` (`IntegrityError`, exit `3`) at `:149`.
4. **Library-API defensive gaps:**
   - `prepare_event()` / `link_event()` (`src/taskledger/schema.py:168, 178`) stores the caller's mutable `payload` dict without deep-copying, so mutating `payload` after `make_record()` desynchronizes `record["payload"]` from `record["sha256"]`.
   - `query()` (`src/taskledger/query.py:64`) iterates `tags` without rejecting bare `str`/`bytes`, so passing `tags="ab"` in a library call filters on tags `"a"` and `"b"`.
   - `timestamp_key()` (`src/taskledger/schema.py:94`) uses `date.fromisoformat`, rejecting RFC 3339 year `0000`, and hardcodes leap-second dates through July 2026 (`:22-28`, not mentioned in Y's Final Summary).
5. **Minor durability/webhook gaps:** Neither `append()` (`src/taskledger/store.py:149`) nor `export()` (`:198`) calls `os.fsync()` on the parent directory (and Linux `O_PATH` directory fds cannot be `fsync`ed directly); `webhook.py:19-39` silently ignores URL `username`/`password` userinfo and relies on `http.client` raising `UnicodeError` (`:68, :71`) rather than pre-checking `path.isascii()`.

---

### 4. Overall Winner & Rationale

**Overall winner: Y.** Both submissions are stdlib-only, well-tested (45 passing tests each), and completely honest in their verification summaries (0 unsupported claims each). Submission Y wins decisively on code quality, architecture, and CLI correctness: it decouples `webhook.py` from `store.py`, cleanly separates validation from storage mutation via `prepare_event()`/`link_event()` so rejected appends never pollute disk, handles empty/dot/root/`..` paths without creating stray `.lock` files or breaking `verify`/`export` exit codes, guards lockfiles against hardlinks/unlinking (`st_nlink != 1`), rolls back partial appends on `BaseException`, and maps `InvalidURL` to exit `2`. While Y does not catch multi-level ancestor symlinks (whereas X's full-path walk does, at the cost of breaking on symlinked system ancestors and `0o111` dirs), Y satisfies `SPEC.md` §5.1's target-and-parent symlink requirement and has fewer concrete CLI-triggerable defects overall.
