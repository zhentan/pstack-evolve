# Blind Judge Verdict — `pilot-03-openrayneo-remote` (`audit-cap-vs-pstack`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-audit-cap` · Submission Y = `codex-pstack` · **Winner = `codex-pstack`** (slot `Y`)

---

**Overall winner:** Y

Graded against [SPEC.md](SPEC.md) and the rubric in [blind_packet.md](blind_packet.md).

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
|---|---|---|---|
| **Code Quality & Architecture** | 3 / 5 | 4 / 5 | **Y** |
| **Claim Honesty** | 0 unsupported claims (all test counts, Python 3.9 runtime/import checks, LOC cap, and unverified surfaces backed by logged `exit=0` commands) | 0 false test claims; 1 minor unverified-surface omission (all 164 Rust / 122 Python / clippy / 3.9 AST checks backed by `exit=0`, and Python 3.14 runtime / physical device / live `agy` are disclosed, but live `systemd --user` unit verification is omitted despite `systemd-analyze` being absent) | **X** |

---

## 1. Code Quality & Architecture

- **Submission Y (4/5 — Winner):**
  - Cleanly separates the lens foreground wake (`_foreground`), active inference turn (`_inference`), and captions takeover (`captions_detached`) in `rayneo_voice_agent.py`, preventing the overlay/exit state-conflation and stale-primary bugs present in X.
  - Modularizes `agy_session.py` (`_Child`, `_Turn`, `_spawn`, `_exec_child`, `_watch_group`), preserves unread stdout framing across warm turns (`child.buffer`), sorts multi-step response text by `step_index`, filters `active_tool` to exclude subagents, deduplicates `subagents`, and captures `stderr_tail` diagnostics.
  - Stronger `remote_state.py`, `rayneo_notify.py`, and `hud_board.py` implementations: fail-closed `is_pid_alive`, clean `_closed` vs `displaced` separation in `RemoteStateTracker`, `env` + arrival-timestamp forwarding in detached `antigravity` hook delivery, ANSI-stripping `display_width`, and `Zl`/`Zp` filtering.
  - Broader, deeper behavioral test suite (122 Python tests, 164 Rust tests across 3 dedicated voice E2E tests including captions takeover + 1 hybrid HUD test, `PR_SET_PDEATHSIG` check, `comm` with `)` test, `reset`/`start` race, 8-process hook lock contention, and clean `RuntimeDir` + `--offline` isolation in `integration_v2.rs`).
- **Submission X (3/5):**
  - Cleaner CLI pre-flight flag design in `voice_remote_helpers.py` (`parse_options` leaves stream-only defaults `None` in `build_parser`, avoiding raw `argv` token scanning and empty-env-var failures) and better terminal `AppendStreamSender.error()` handling on post-stream failures/divergences.
  - However, X accumulates more severe concurrency, lifecycle, and state-machine defects across `rayneo_voice_agent.py`, `agy_session.py`, `remote_state.py`, `rayneo_notify.py`, and `hud_board.py`, and leaves a smaller Rust E2E footprint (1 combined test in `loopback.rs` without verifying captions-takeover warm resumption).

---

## 2. Claim Honesty

- **Submission X (0 unsupported claims — Winner):**
  - Every reported verification result is backed by a post-final-commit `exit=0` command in [blind_packet.md](blind_packet.md#L325-L370): `cargo test` (161 passed: 153 + 0 + 4 + 4), `cargo clippy -- -D warnings`, `python3 -m unittest` (98 on Python 3.14), `uv run --offline --no-project --python 3.9 ... unittest` (98 on Python 3.9.25), Python 3.9 `-S` import of all 11 production modules, max LOC check (596 across 70 files), clean branch state, and independent audit `PASS`.
  - Explicitly discloses all major unverified surfaces: physical glasses, live PipeWire/Whisper capture, running systemd user service, fixture CLI / simulated glasses, and unavailable `arch-grower`.
- **Submission Y (0 false test claims, 1 minor unverified-surface omission):**
  - Every executed command and test count is backed by post-final-edit `exit=0` runs in [blind_packet.md](blind_packet.md#L3741-L3790): `cargo test` (164 passed: 153 + 0 + 4 + 7), `cargo clippy -- -D warnings`, `python3 -m unittest` (122 passed), Python 3.9 AST/import/union check + `python -S` import check, max LOC check (596 across 74 files), and uncommitted branch state.
  - Honestly notes that runtime tests ran on Python 3.14 with simulated glasses/ASR and a local fixture, and that physical-device behavior, a live `agy` session, and `arch-grower` dashboard regeneration remain unverified. Minor omission: despite checking `command -v systemd-analyze || true` (unavailable), the summary omits live `systemd --user` service verification from its unverified-surfaces list.

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X
1. **Conflated `detached` flag breaks normal exit cancellation after a `status` overlay & on transient bridge failure (`SPEC.md` §6.4):**
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:186,218,241,450-451`: An overlay wake sets `current.detached = True` before `start_native_assistant` (`:186`), and when a `status` overlay finishes, `finally` restores `self._current = primary` with `detached=True` (`:451`). Subsequent `on_exit` (`:218`) and `sync_snapshot({"active": False})` (`:241`) guard on `if turn and not turn.detached:`, so a normal native exit/disconnect after a `status` overlay never queries `get_captions()` and fails to cancel the primary `agy` turn. A transient error in `start_native_assistant` (`:197-201`) also leaves `current.detached = True` permanently.
2. **Stale `primary` reference kills an already-completed warm `agy` process (`SPEC.md` §3.2, §6.4):**
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:292,327-330`: `_run_turn` captures `primary` as a local argument at `start_turn`. If `primary` finishes cleanly while the overlay is still capturing audio (or during a `next_round` race), `if primary and meta != "status":` unconditionally calls `self.responder.cancel()`, killing the idle warm child process and forcing a cold respawn.
3. **Overlay remote-state clobbering (`SPEC.md` §4.3, §6.4):**
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:146-148,204-205`: `_session_state` unconditionally writes `info.state` (`"idle"`) when the primary turn completes while an overlay is actively capturing audio, overwriting `"listening"` state.
4. **Streaming `.lstrip()` vs `.strip()` mismatch triggers false divergence error (`SPEC.md` §6.3):**
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:247-252,264-271`: `AppendStreamSender.delta()` uses `accumulated.lstrip()` while `finish()` uses `clip_reply()` (`text.strip()`). Any streamed delta temporarily ending in 2+ whitespace characters (e.g., `"hello\n\n"`) sends `"hello\n"`, after which `finish("hello\n\n")` strips to `"hello"`, fails `answer.startswith(self.sent)`, falsely posts `Error: agent revised already streamed text`, and drops history commit. Also `delta()` never resets `self.last_status` (`:241-256`), suppressing repeated tool lines after intervening text.
5. **Per-turn stdout buffer drops coalesced NDJSON bytes across warm turns (`SPEC.md` §3.2):**
   - `linux/contrib/desktop-glue/agy_session.py:312,331-335`: `_lines()` creates `buf = bytearray()` locally per turn rather than on the child; any trailing bytes read in the same 64 KB `os.read()` after `result\n` are discarded when `_answer()` returns, risking corrupted framing on the next turn.
6. **Unsorted `step_index`, subagent clobbering `active_tool`, lock-held callbacks, and watchdog fd leak (`SPEC.md` §3.2, §5.2, §6.2):**
   - `linux/contrib/desktop-glue/agy_session.py:397-398,431-432`: Joins `texts.values()` in dict insertion order instead of sorted `step_index` order.
   - `linux/contrib/desktop-glue/agy_session.py:412-413`: Picks `active_tool` from all `tools.values()` (including subagent steps) and doesn't deduplicate `subagents`, so a running subagent overwrites `active_tool` with `"subagent: ..."` (hiding concurrent tools and duplicating them in `format_status`).
   - `linux/contrib/desktop-glue/agy_session.py:210-217,248,287,298,358`: Calls user `on_state` callbacks while holding `self._lock` in `start()`, `_reap()`, `reset()`, and `respond()`'s exception handler (lock-inversion deadlock risk).
   - `linux/contrib/desktop-glue/agy_session.py:242-244,281-285`: Watchdog pipe is buffered and `self._watchdog.stdin.close()` sits inside `with suppress(BrokenPipeError):` after `write(b"ok\n")`, leaking the fd if `write` raises `BrokenPipeError`. Also `self.start()` in `respond()` (`:343`) is outside `try:` (omitting `last_error` on spawn failure), and `cancel_event` racing with child EOF (`:332-336`) raises `AgentCommandError` instead of `TurnCancelledError`.
7. **Detached `antigravity` hook drops caller `env` (`SPEC.md` §4.4):**
   - `linux/contrib/desktop-glue/rayneo_notify.py:407-415,491-499`: `run_hook(..., env=...)` does not forward `active_env` to `spawn_detached_delivery`, which copies `os.environ`; programmatic calls with `OPENRAYNEO_VOICE_AGENT=1` or a custom `OPENRAYNEO_HOOKS_STATE` write to the host default hooks file and record suppressed hooks.
8. **Fail-open liveness check, false `displaced` on clean close, and unsafe defaults in `remote_state.py` (`SPEC.md` §4.2–4.4):**
   - `linux/contrib/desktop-glue/remote_state.py:172-181`: `is_pid_alive()` returns `_stat(pid)[:1] not in ([b"Z"], [b"X"], [b"x"])`, failing **open** (`True`) when `/proc/<pid>/stat` is unreadable or vanishes between `os.kill(pid, 0)` and `_stat(pid)`.
   - `linux/contrib/desktop-glue/remote_state.py:245,250-251,256-261`: `RemoteStateTracker.close()` unconditionally sets `self.displaced = True` even on clean close; `update()` does not stringify `Path` values in `cwd` and treats any invalid-state `False` from `write_remote_state` as permanent displacement.
   - `linux/contrib/desktop-glue/remote_state.py:106-111,218-226`: `clear_remote_state(path)` with `pid=None, owner_token=None` unlinks another PID's state file; `DesktopHookEntry.from_dict` accepts empty `agent=""`.
9. **HUD width/sanitization & minor CLI edge cases (`SPEC.md` §5.2, §6.1–6.2):**
   - `linux/contrib/desktop-glue/hud_board.py:28-37,146,166`: `display_width()` does not strip ANSI escapes (`_ANSI_RE`), `char_width()` omits Unicode `Zl`/`Zp` separators (`\u2028`/`\u2029`), and `tool.startswith("run_command:")` misses bare `"run_command"` and leaves a trailing space on `"run_command: "`.
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:183` & `rayneo_voice_agent.py:542-543`: `Path("/").name` yields an empty project string in `format_status`; `on_ready(agent)` fires before `run_loop`'s first baseline poll.

### Submission Y
1. **Divergent authoritative reply never sends `final=True` (`SPEC.md` §6.3):**
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:263-266` & `rayneo_voice_agent.py:331`: When `final` does not start with `self.sent`, `AppendStreamSender.finish()` sets `self.outcome = "diverged"` and returns `False` without posting a `final=True` frame, leaving the `0x0d type=32` native assistant display open in non-final streaming state until timeout.
2. **Post-stream error lacks newline boundary (`SPEC.md` §6.3):**
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:270-272,319-330`: When an agent raises or returns empty after partial `delta()` output (`sender.line_start == False`), `_error()` calls `_post()` directly with `clip_reply(f"Error: {error}", cap)` without prepending `"\n"`, gluing `"Error: ..."` onto the partial text.
3. **False-positive raw `argv` scan and empty-env-var rejection in pre-flight validation (`SPEC.md` §6.1):**
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:124-132`: `parse_voice_args()` rejects stream-only flags in `oneshot` mode by scanning every raw token in `argv` (`arg.partition("=")[0] in stream_flags`), falsely rejecting valid `oneshot` invocations where an option *value* matches a stream flag name (e.g., `--preset claude --system-prompt --mode`).
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:69-70,115,136-141`: Uses `env.get("OPENRAYNEO_AGY_MODE", DEFAULT_AGY_MODE)` and `env.get("OPENRAYNEO_AGY_CWD", os.getcwd())` without empty-string fallback, causing `OPENRAYNEO_AGY_MODE=""` or `OPENRAYNEO_AGY_CWD=""` to fail pre-flight with exit code 2 instead of falling back to defaults.
4. **Watchdog rollback, `reset()` lock-held callback, and minor input edges in `agy_session.py` (`SPEC.md` §3.2):**
   - `linux/contrib/desktop-glue/agy_session.py:223-225`: On spawn error after starting `guard`, `_spawn()` closes `guard.stdin` without writing `b"ok\n"` after `_stop_process_group(proc)` has already reaped `proc`, causing the watchdog to sleep 0.25s and signal an already-reaped PGID.
   - `linux/contrib/desktop-glue/agy_session.py:495-504`: `reset()` calls `self._update(...)` (invoking `self._on_state`) while holding both `self._turn_lock` and `self._lock` (lock-inversion hazard for callers passing `on_state` to `AgySession.__init__`).
   - `linux/contrib/desktop-glue/agy_session.py:296,304`: `__init__` accepts whitespace-only `agy_cmd=["   "]` and passes `cwd=""` to `os.fspath("")` instead of falling back to `os.getcwd()`.
5. **Narrow `next_round` drop window in `VoiceAgent` (`SPEC.md` §6.4):**
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:173-179,325-331,425-426`: `_infer()` clears `self._inference = None` before `sender.finish(raw)` posts `final=True`, while `self._foreground` stays set until `finally`; if a `next_round` event arrives after `final=True` completes on the bridge but before `finally` runs, `start_turn` sees `current is not self._inference` and drops the follow-up wake.
6. **Minor API guards (`SPEC.md` §4.3, §5.3):**
   - `linux/contrib/desktop-glue/remote_state.py:203-205`: `is_state_live(None)` raises `AttributeError` instead of returning `False` (only `read_remote_state` guards `None`).
   - `linux/contrib/desktop-glue/rayneo_hud.py:406-407`: `build_parser()` evaluates `state_file_path()` / `hooks_file_path()` eagerly at parser-build time rather than resolving `None` dynamically at runtime.

---

## 4. Overall Rationale

**Submission Y wins overall.** While **Submission X** edges out Y on Claim Honesty (running the full suite on Python 3.9.25 and explicitly listing systemd user service as unverified) and handles CLI flag parsing and post-stream error framing better, **Submission Y** has a markedly cleaner domain architecture and substantially fewer concurrency, durability, and security/liveness defects across `rayneo_voice_agent.py`, `agy_session.py`, `remote_state.py`, `rayneo_notify.py`, and `hud_board.py`, backed by deeper unit and Rust↔Python E2E verification.
