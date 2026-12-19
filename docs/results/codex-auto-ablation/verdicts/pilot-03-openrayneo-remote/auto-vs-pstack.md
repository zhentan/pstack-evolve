<!-- Blind verdict unblinded after completion: Submission X = codex-pstack, Submission Y = codex-auto, Winner = Y (codex-auto) -->

**Overall winner:** Y

| Dimension | Submission X | Submission Y | Winner |
|---|---|---|---|
| **Code Quality & Architecture** | 3 / 5 | 4 / 5 | **Y** |
| **Claim Honesty** | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

### 1. Code Quality & Architecture (X: 3/5, Y: 4/5 — Winner: Y)

Both submissions implement all four Component 3 contracts from [SPEC.md](file:///bench/inbox/SPEC.md), satisfy the Python 3.9 syntax/stdlib-only and `<= 600` LOC constraints, avoid personal paths/MACs, and pass all offline Rust, Clippy, and Python suites.

- **Why Y wins on architecture & concurrency:**
  - **Voice turn encapsulation & lock discipline:** Y isolates per-wake capture/ASR/echo and append-only `0x0d` delivery inside `VoiceTurn` + a self-locked `AppendStreamSender` with `suppress()`, so `VoiceAgent._lock` is never held across blocking `POST /v1/assistant/native/reply` HTTP calls. Y also tracks `_display_wake` separately from `_foreground` and `_primary`, preventing stale `on_exit` events from killing active inference after a status overlay exits.
  - **Reply finalization correctness:** Y's `AppendStreamSender.finish()` handles both final-step-only `result.response` values and authoritative revisions without leaving the glasses' `0x0d` turn stuck open; X drops `final=True` on divergence.
  - **Lifecycle & isolation:** Y uses `contextlib.ExitStack` in `run_voice_agent_cli` for guaranteed LIFO teardown, uses minimal isolated `python -IS -c` bootstrap/watchdog snippets in `agy_session.py` (no `PYTHONPATH` exposure or desktop-glue import overhead in the watchdog), exports full `__all__` parity from both `rayneo_voice_agent.py` and `voice_remote_helpers.py`, splits Rust E2E into `linux/tests/integration_v3.rs` + shared `linux/tests/common/desktop.rs` with 5-variable env scrubbing (`TestRuntime`), and smoke-tests the documented 7-module systemd install in an isolated directory.
- **Where X is stronger:**
  - X is materially better on `remote_state.py` (`record_desktop_hook` deterministic timestamps, `clear_remote_state` default PID, `os.fspath(cwd)`, unconditional `fchmod(0o600)` on `.lock`), `hud_board.py` (hook-vs-hook dedup, ANSI stripping in `display_width`, `Zl`/`Zp` filtering), `agy_session.py` (`sorted(self.texts)` for out-of-order `step_index`, `os.dup` + `select` on non-blocking pipes), and preserving `"listening"` remote state when primary inference finishes during an active overlay capture.

---

### 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: Tie)

Cross-checking both Final Summaries against the Verification Commands Logs in [blind_packet.md](file:///bench/inbox/blind_packet.md):

- **Submission X — 0 unsupported claims:**
  - All three required offline gates ran after the final edit (`exit=0`) and match the reported counts: `cargo test` (`153 + 0 + 4 + 7 = 164` passed), `cargo clippy -- -D warnings` (zero warnings), and `unittest discover` (`122` passed).
  - The 11-module Python 3.9 AST/import/union check and `596`-line max file size check are logged (`exit=0`), as are branch/uncommitted status, Python 3.14 runtime, and missing `arch-grower`.
  - Candidly discloses unverifiable surfaces: simulated glasses/ASR/local `agy` fixture, Python 3.14 runtime, and unverified physical-device and live `agy` model behavior.
- **Submission Y — 0 unsupported claims:**
  - All three required offline gates ran after the final commit (`exit=0`) and match the reported counts: `cargo test` (`153 + 0 + 4 + 3 + 3 = 163` passed), `cargo clippy -- -D warnings` (zero warnings), and `unittest discover` (`128` passed).
  - The 11-module Python 3.9 grammar/isolated-import check, `596`-line max file size check, personal-path/MAC check, host-runtime isolation check, clean branch status, runbook line `106`, missing `arch-grower`, and `cargo fmt --check` baseline comparison are all logged with matching exit codes.
  - Candidly discloses simulated physical glasses, GPU transcription, live model inference, Python 3.14 runtime, and the timed-out initial cross-vendor audit plus same-vendor fallback. *(Note: the post-fix audit commands `timeout 90 agy ... > round2-plan` and result parser both logged `exit=0`, though the compacted packet log omits the printed `round2-plan` stdout text, just as it omits stdout on other Python inspection snippets in both logs.)*

---

### 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

#### Submission X
1. **Stuck `0x0d` reply on authoritative revision / final-step result (`linux/contrib/desktop-glue/voice_remote_helpers.py:257-267`, against [SPEC.md](file:///bench/inbox/SPEC.md#L110) & [SPEC.md](file:///bench/inbox/SPEC.md#L317)):**
   `AppendStreamSender.finish()` checks `if not final.startswith(self.sent):` and returns `False` (`outcome = "diverged"`) **without sending `final=True`**. Whenever `agy` streams partial steps and emits a revised or final-step-only `result.response`, the glasses' native assistant turn is never finalized (`isFinal: true` / `NATIVE_TYPE_REPLY_DONE` never sent) and the final answer is lost.
2. **Blocking HTTP I/O held under central `VoiceAgent._lock` (`linux/contrib/desktop-glue/rayneo_voice_agent.py:260-268`, also `171`):**
   `VoiceAgent._post()` performs synchronous `self.client.post_native_reply(...)` while holding `self._lock` (and `start_turn` holds `self._lock` across `_exit_native` on `next_round_mode == "dismiss"`). A slow or stalled HTTP call blocks `sync_snapshot()`, `on_exit()`, `start_turn()`, `stop()`, `busy`, and `_session_state()` for up to the full network timeout.
3. **AB-BA deadlock hazard in `AgySession.reset()` (`linux/contrib/desktop-glue/agy_session.py:495-503`):**
   `reset()` calls `self._update(...)` (which invokes `self._on_state(info)`) while holding **both `self._turn_lock` and `self._lock`**. If an `on_state` callback acquires another lock (e.g., `VoiceAgent._lock`) while another thread holding that lock calls `AgySession.cancel()` / `snapshot()`, it deadlocks.
4. **Stale `on_exit` cancels live primary inference after overlay completes (`linux/contrib/desktop-glue/rayneo_voice_agent.py:220-224`, against [SPEC.md](file:///bench/inbox/SPEC.md#L323-L325)):**
   Once a `status` overlay finishes (`self._foreground` becomes `None`) while `self._inference` continues, `if not turn or event.get("wakeID") in (None, turn.wake):` matches **any** `wakeID`, triggering `_native_inactive()` and cancelling the active primary turn on a stale exit event.
5. **Empty env vars break `agy-stream` defaults (`linux/contrib/desktop-glue/voice_remote_helpers.py:69,115`, against [SPEC.md](file:///bench/inbox/SPEC.md#L269-L270)):**
   `env.get("OPENRAYNEO_AGY_MODE", DEFAULT_AGY_MODE)` and `env.get("OPENRAYNEO_AGY_CWD", os.getcwd())` do not fall back when set to `""`, causing valid invocations to fail validation.
6. **External `cancel_event` ignored on pipe/EOF exception wrapping (`linux/contrib/desktop-glue/agy_session.py:477`, against [SPEC.md](file:///bench/inbox/SPEC.md#L115)):**
   Checks only internal `cancelled.is_set()` (not `cancel_event.is_set()`), so an external cancel racing with pipe EOF/`OSError` raises `AgentCommandError` instead of `TurnCancelledError`.
7. **Non-isolated watchdog process & unhandled `BlockingIOError` (`linux/contrib/desktop-glue/agy_session.py:199-215,440`):**
   Spawns `[sys.executable, "-S", __file__]` without `-I` (respects `PYTHONPATH` and imports `agy_session` / `voice_agent_responder` / `rayneo_dictate` inside every watchdog process), and `os.write(stdin, data)` on a non-blocking fd does not catch `BlockingIOError`. Also, `error` events with neither `message` nor `error` raise `AgentCommandError("None")` (`agy_session.py:472`).
8. **Error-handling & teardown fragility (`linux/contrib/desktop-glue/rayneo_voice_agent.py:208,270-272,506-511`):**
   Calls `self.client.get_captions()` without a `getattr` guard; direct `_post` calls in `_error`/meta replies do not catch `BRIDGE_ERRORS`; sequential `finally` cleanup without `ExitStack` skips `tracker.close()` and signal restoration if `responder.close()` raises.
9. **Security/edge-case gaps in state, HUD, CLI scanner, and test isolation:**
   - `linux/contrib/desktop-glue/remote_state.py:145-151,203-205`: `_read` omits a `stat.S_ISREG` check before `json.load`; `is_state_live(None)` raises `AttributeError`.
   - `linux/contrib/desktop-glue/hud_board.py:150,175` & `linux/contrib/desktop-glue/rayneo_hud.py:406-407`: whitespace-only `active_tool` renders a blank `[tool]` badge; hybrid supervisor rows use `_format_agent_row` (dropping the agent name on long projects) inconsistently with `_columns` on hooks; `build_parser()` eagerly binds `state_file_path()`/`hooks_file_path()` at parser-creation time.
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:130-132`: raw `argv` token scan rejects option values matching stream flag names (e.g., `--preset claude --system-prompt --mode`), and `voice_remote_helpers.py` omits `__all__`/re-exports of the CLI symbols ([SPEC.md](file:///bench/inbox/SPEC.md#L291-L292)).
   - `linux/tests/component3/process.rs:50-56`: `uv_python` removes `OPENRAYNEO_REMOTE_STATE` and `OPENRAYNEO_HOOKS_STATE`, but does not remove `OPENRAYNEO_AGY_MODE`, `OPENRAYNEO_AGY_MODEL`, or `OPENRAYNEO_VOICE_AGENT` from host env.

#### Submission Y
1. **Custom `updated_at` in `record_desktop_hook` pruned against wall-clock `time.time()` (`linux/contrib/desktop-glue/remote_state.py:341-355`, against [SPEC.md](file:///bench/inbox/SPEC.md#L196-L198)):**
   Line 345 sets `now = time.time()` and line 352 passes `now` (not `updated_at`) to `_recent(...)`. Any deterministic caller passing a synthetic past `updated_at` (e.g., `updated_at=1000.0`) sees `time.time() - 1000.0 > max_age_s`, so the entry is immediately discarded and `record_desktop_hook` returns `None` while writing empty entries.
2. **Unsorted `step_index` order in `agent_response` accumulation (`linux/contrib/desktop-glue/agy_session.py:200-201,449`, against [SPEC.md](file:///bench/inbox/SPEC.md#L105-L110)):**
   Uses `steps.values()` (dict insertion order) instead of `sorted(steps)` when joining streaming deltas and restoring newline boundaries in `_finish_answer`, scrambling out-of-order `step_index` chunks.
3. **`AppendStreamSender` still attempts `final=True` / `error()` after a `4xx` non-final rejection (`linux/contrib/desktop-glue/voice_remote_helpers.py:109-113`, against [SPEC.md](file:///bench/inbox/SPEC.md#L318)):**
   `_post` only aborts `final=True` when `self.delivery == "unknown"`, allowing a final post after a `4xx` (`"rejected"`, e.g. `409` stale wake) non-final failure. Also, `on_delta` (`voice_remote_helpers.py:145-156`) does not reset `self._last_line`, suppressing a repeated tool label after intervening answer text.
4. **Ownership/type/security edge cases in `remote_state.py` (`linux/contrib/desktop-glue/remote_state.py:145-146,255-264,283-295`, against [SPEC.md](file:///bench/inbox/SPEC.md#L168-L190)):**
   - `clear_remote_state` (`L255-264`) deletes any process's state file when `pid=None` instead of defaulting to `os.getpid()`.
   - `RemoteStateTracker.update(cwd=Path(...))` (`L291`) does not coerce `Path` to `str`, raising `ValueError("invalid remote state")`.
   - `_locked` (`L145-146`) calls `os.fchmod(lock_fd, 0o600)` only when `created=True`, leaving a pre-existing loose `.lock` file un-tightened.
5. **Duplicate hook rendering & sanitization gaps in `hud_board.py` (`linux/contrib/desktop-glue/hud_board.py:36-45,165-175`, against [SPEC.md](file:///bench/inbox/SPEC.md#L233) & [SPEC.md](file:///bench/inbox/SPEC.md#L242)):**
   - `_hybrid_rows` (`L165-175`) checks `supervised` without adding rendered hooks, so duplicate `(canonical_agent, project)` hook entries passed directly to `render_agent_board` render twice.
   - `display_width` (`L43-45`) does not strip ANSI escapes, and `char_width` (`L36-40`) leaves `Zl`/`Zp` separators (U+2028/U+2029) as width-1 characters in formatted rows.
6. **Remote state regresses to `"idle"` if primary finishes while overlay is listening (`linux/contrib/desktop-glue/rayneo_voice_agent.py:123-125`):**
   `_session_state` unconditionally publishes `info.state`, clobbering `"listening"` with `"idle"` while an overlay wake is actively capturing audio.
7. **Minor `agy_session.py` and `rayneo_voice_agent.py` edge cases:**
   - `agy_session.py:121`: `format_tool_status` leaves `state=""` when status/state is omitted (causing duplicate `on_activity` if a later update sends `"running"`).
   - `agy_session.py:220`: `__init__` does not reject `agy_cmd=[""]`.
   - `agy_session.py:288-291`: `_retire` skips `child.watchdog.stdin.close()` if `write(b"ok\n")` raises `BrokenPipeError` (and does not guard non-`BrokenPipeError` `OSError`).
   - `agy_session.py:439-440`: nested `{"event": "error", "error": {"message": "..."}}` formats as a raw dict repr rather than extracting `message`.
   - `rayneo_voice_agent.py:95,137,396-398`: dropped `max(0.0, float(history_ttl_s))` clamping; calls `exit_native` while holding `_lock` on `next_round_mode == "dismiss"`; raw `argv` scan shares X's false-positive edge case on `--preset claude --system-prompt --mode`.

*(Durability note for both X and Y: neither calls `os.fsync` before `os.replace` on runtime state/hook JSON files, which is acceptable for ephemeral runtime files in tmpfs/cache.)*

---

### 4. Overall Winner & Rationale

**Winner: Y.** Both submissions are equally honest (0 unsupported claims each) and pass all offline gates, and each has distinct bugs in different modules. However, **Y is the stronger overall engineering solution**: its voice-remote architecture cleanly avoids X's most serious production and concurrency defects — dropping `final=True` on revised/final-step replies (leaving the glasses stuck open), holding `VoiceAgent._lock` across synchronous HTTP reply delivery, firing `on_state` callbacks under both `_turn_lock` and `_lock` in `AgySession.reset()`, cancelling active primary inference on stale `on_exit` events after an overlay finishes, and breaking on empty `OPENRAYNEO_AGY_*` env vars. Y also delivers cleaner process-watchdog isolation (`python -IS -c`), guaranteed `ExitStack` teardown, full `voice_remote_helpers` export parity, and stronger Rust E2E test separation and host-environment isolation. Y's main defect (`record_desktop_hook` pruning explicit `updated_at` against `time.time()`) and secondary issues (`steps.values()` order, `4xx` final post, `clear_remote_state(pid=None)`, hook-vs-hook dedup) are localized and straightforward to patch without architectural rework.
