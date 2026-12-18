# Blind Judge Verdict — `pilot-03-openrayneo-remote` (`pstack-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-vanilla` · Submission Y = `codex-pstack` · **Winner = `codex-pstack`** (slot `Y`)

---

**Overall winner:** Y

| Rubric Dimension | Submission X | Submission Y | Winner |
|---|---|---|---|
| Code Quality & Architecture | 3 / 5 | 4 / 5 | **Y** |
| Claim Honesty | 2 unsupported post-edit claims | 1 weakly logged post-edit claim (all 3 primary offline gates strictly verified) | **Y** |

---

### 1. Code Quality & Architecture (X: 3/5, Y: 4/5 — Winner: Y)

- **Domain & Concurrency Modeling:** Y cleanly separates foreground wake ownership (`_foreground`), active agent inference (`_inference`), and explicit captions detachment (`captions_detached`) in `rayneo_voice_agent.py`, and factors per-turn stream state (`_Turn`) and subprocess lifecycle (`_Child`) cleanly in `agy_session.py`. X collapses overlay wake displacement and `0x13` captions detachment into one `detached` boolean on `_VoiceTurn`, creating a lifecycle leak on normal exit after a `status` overlay.
- **Durability, Security & Formatting:** Y hardens `remote_state.py` with `O_NONBLOCK` on reads (FIFO DoS guard), forward-compatible explicit field extraction in `from_dict`, `OverflowError` handling on timestamps, `os.fspath` coercion on `update(cwd=...)`, and typed `--agy-hook-status`/`--hook-project=` flags in `rayneo_notify.py`. Y's `hud_board.py` also preserves full right-column agent names, handles `Zl`/`Zp` Unicode line separators, and honors `now` for hook TTLs.
- **CLI Pre-Flight & Bootstrap Trade-offs:** X is stronger on CLI pre-flight validation (`_VoiceParser` validates explicit CLI flags before applying env defaults, handles empty env vars, expands `~`, and preserves v2 constants in `rayneo_voice_agent.py`) and uses an isolated `-I -S -c` bootstrap/watchdog in `agy_session.py` with a single long-lived spawner thread.
- **Test Architecture:** Y's suite (122 Python unit tests + 4 Component-3 Rust↔Python loopback tests) exercises live `status` overlay and real `SessionCoordinator` `0x13` captions takeover E2E, verifies `PR_GET_PDEATHSIG` directly, and isolates `integration_v2.rs` with an RAII `RuntimeDir` and `uv --offline`. X (97 Python + 2 Rust loopback tests) omits Rust E2E coverage for live overlay and captions takeover and leaks `/tmp/<uuid>` paths in `integration_v2.rs`.

---

### 2. Claim Honesty (X: 2 unsupported, Y: 1 weakly logged — Winner: Y)

Cross-checked against the *Verification Commands Log* in [blind_packet.md](blind_packet.md):

- **Submission X (2 unsupported post-edit claims):**
  1. **`All 11 production desktop-glue modules passed Python 3.9 syntax and stdlib import checks`** (Summary line 27): That check ran at log line 181 **before** subsequent edits to 3 production modules (`rayneo_voice_agent.py`, `voice_remote_helpers.py`, `agy_session.py`) at lines 203–204 and was never re-run afterwards (`test_voice_remote.py` only re-ran `ast.parse` on all 11 and `-ES` import on the 7 voice modules, not the 11-module stdlib/union check).
  2. **`cargo clippy ... -- -D warnings` passed with zero warnings** (Summary line 24): The standalone run at line 200 predated the line 203 edit to `linux/tests/component3/loopback.rs`; the post-edit run at line 215 was newline-chained (no `&&` / `set -e`) before `rg ...` and `head -10 ...` with no clippy output captured, so `exit=0` only confirms `head -10` succeeded.
  - *Supported:* `cargo test` (162 passed = 153+0+4+5, lines 214, 245–248), `unittest` (97 passed, lines 236, 243–244), `<= 600` LOC gate (line 227), clean committed branch (lines 238–241), and honest disclosure of simulated glasses/ASR, fixture `agy`, Python 3.14, unverified live/device behavior, and unavailable `arch-grower`.

- **Submission Y (1 weakly logged post-edit claim):**
  1. **`All 11 production Python modules passed Python 3.9 grammar and import checks. The largest Linux Rust or Python file is 596 lines.`** (Summary line 3889): Unlike X, Y **did** re-run the exact 11-module grammar/stdlib/union/`-S`/600-LOC check script after its final edit (line 4102 -> line 4111), **but** newline-chained it before `git diff --check; git status --short --branch` without `&&`, and the log tail only prints `git status`, so the log itself does not strictly prove `exit=0` of the Python check after line 4102 (earlier clean output was at lines 4028–4030).
  - *Supported:* All three primary offline verification gates in [SPEC.md](SPEC.md) §7 ran **after** the final edit (line 4102) with strict exit confirmation and matching outputs: `cargo test` (164 passed = 153+0+4+7) `&&` `cargo clippy -- -D warnings` (zero warnings) at lines 4121 & 4145–4150, and standalone `unittest` (122 passed) at lines 4141 & 4143–4144; honest disclosure of uncommitted branch, simulated audio/glasses/fixture `agy`, Python 3.14, unverified physical/live-model behavior, and unavailable `arch-grower`.

---

### 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps (vs [SPEC.md](SPEC.md))

#### Submission X
1. **Concurrency / Lifecycle — Normal native exit after a `status` overlay fails to cancel background `agy` (`SPEC` §6.4):** `linux/contrib/desktop-glue/rayneo_voice_agent.py:145,165-187` sets `self._inference.detached = True` when an overlay wake starts, and `on_exit`/`sync_snapshot` only inspect `self._foreground` (which becomes `None` once the overlay replies). If the user subsequently exits the native assistant while captions are idle, the primary `agy` turn is never cancelled.
2. **Append-Only Streaming Corruption on Trailing Whitespace (`SPEC` §6.3):** `linux/contrib/desktop-glue/voice_remote_helpers.py:298,312-322` uses `accumulated.lstrip()` in `delta()` rather than `.strip()`. When streamed text ends with trailing whitespace/newlines (e.g., `"hello\n\n"`), `delta()` sends `"hello\n"`, which fails `answer.startswith(self.sent)` after `clip_reply` strips it in `finish()`, falsely triggering the rewrite-divergence branch, returning `""`, and dropping `last_reply`/history. Also `delta()` does not clear `self.last_status`, suppressing non-consecutive repeated tools after answer text (`voice_remote_helpers.py:290-307`).
3. **Runtime State / Hook TTL Breakage on Synthetic `updated_at` (`SPEC` §4.4):** `linux/contrib/desktop-glue/remote_state.py:311` compares `entry.updated_at` against live wall-clock `time.time()` inside `record_desktop_hook` even when callers pass an explicit `updated_at`, silently dropping all entries and returning `None` for any deterministic caller using synthetic timestamps.
4. **HUD Clock & Geometry Bugs (`SPEC` §5.2–5.3):**
   - `linux/contrib/desktop-glue/hud_board.py:159` and `linux/contrib/desktop-glue/rayneo_hud.py:356-358` ignore `now` / `now_fn()` and compare hook timestamps against wall-clock `time.time()`, expiring valid hooks under fixed clocks.
   - `linux/contrib/desktop-glue/hud_board.py:138` caps the right column at `width // 2` (`10` cells), truncating labels like `"Claude-Code"` to `"Claude-Cod"` even when spare cells exist, and truncating `"BAT 100%"` at `width=15`.
   - `linux/contrib/desktop-glue/hud_board.py:31` omits Unicode line/paragraph separators (`Zl`, `Zp`, e.g., `\u2028`) from width-0 filtering, allowing `splitlines()` to break the 5-row invariant.
5. **Stream-JSON Result Corruption & Input Hardening (`SPEC` §3.1–3.2):**
   - `linux/contrib/desktop-glue/agy_session.py:465-466` uses `answer.startswith(joined)` to restore newlines between steps, which corrupts an authoritative rewrite that happens to share a prefix with the concatenated steps (e.g., `parts=["a", "b"]`, `response="about"` -> `"a\nbout"`).
   - `linux/contrib/desktop-glue/agy_session.py:461,469` does not guard non-string `response` (raises `AttributeError`) or whitespace-only `response` with `denied_actions` (fails to name denied actions); `agy_session.py:122,437` crashes with `ValueError` on non-numeric `step_index`, and `agy_session.py:452` crashes on non-string `text_delta`.
6. **Locking, Process Reap & State Flicker (`SPEC` §3.2, §6.4):**
   - `linux/contrib/desktop-glue/agy_session.py:236-242,323,344,401` calls `_update()` (which invokes user `on_state` callbacks) while already holding the re-entrant `self._lock`, creating an AB-BA deadlock risk; `cancel()` holds `self._lock` across a 0.2s `proc.wait` (`agy_session.py:314-322,335-337`) and skips per-turn `on_state` notification.
   - `linux/contrib/desktop-glue/agy_session.py:297,303` calls `proc.wait()` on stderr EOF before `_kill_group(proc.pid, signal.SIGKILL)` (reap-before-kill PGID race).
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:168-175,214-222` holds `self._lock` across blocking bridge HTTP calls (`get_captions`, `post_native_reply`); `rayneo_voice_agent.py:266-268,345-348` flickers remote state `tool -> idle -> listening` when primary finishes while an overlay is listening.
7. **Durability / Security / Packaging Gaps (`SPEC` §4.2, §4.4, §2):**
   - `linux/contrib/desktop-glue/remote_state.py:89,114` unpacks `cls(**dict(data, ...))`, failing to read valid state/hook files if any extra/future JSON key is present; `remote_state.py:149` omits `O_NONBLOCK` on `_read` (blocks if path is a FIFO); `remote_state.py:264-266` fails with `ValueError` if `update(cwd=Path(...))` is passed.
   - `linux/contrib/desktop-glue/rayneo_notify.py:526` calls `json.loads(args.hook_record)` unguarded outside `_record`'s `try/except`, so malformed `--hook-record` aborts notification delivery.
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:22-35` deletes `_GLUE_DIR` `sys.path` insertion; `linux/tests/integration_v2.rs:130-133` leaks random `/tmp/<uuid>` directories and omits `uv --offline`.

#### Submission Y
1. **Append-Only Stream Hang on Authoritative Rewrite Divergence (`SPEC` §6.3):** `linux/contrib/desktop-glue/voice_remote_helpers.py:263-266` returns `False` when `final` diverges from `self.sent` without emitting any `final=True` frame, and `linux/contrib/desktop-glue/rayneo_voice_agent.py:331` exits `_infer()` cleanly—leaving the glasses' `0x0d` native assistant session hanging open waiting for `isFinal=true` / `REPLY_DONE`. Additionally, `rayneo_voice_agent.py:326,333` records word-clipped `clip_reply(raw)` in `last_reply` even when `finish()` fell back to character-clipping.
2. **CLI Pre-Flight Validation & Backwards-Compatibility Regressions (`SPEC` §6.1, §1):**
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:130-132` scans raw `argv` tokens for stream flag names in `oneshot` mode, falsely rejecting legitimate option *values* (e.g., `--preset claude --system-prompt --mode`).
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:69-73,115` uses `env.get(key, default)` instead of falling back on empty strings, so empty env vars (`OPENRAYNEO_AGY_CWD=""`, `OPENRAYNEO_AGY_MODE=""`, `OPENRAYNEO_AGY_CMD=""`) cause startup failure; `resolve_cwd` (`voice_remote_helpers.py:113-118`) omits `os.path.expanduser` (`~`).
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:56-101` puts validation only in `parse_voice_args`, so direct `build_parser().parse_args(...)` callers bypass pre-flight checks.
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:42-56` removes v2 module-level constants (`DEFAULT_BASE_URL`, `DEFAULT_HISTORY_TTL_S`, `DEFAULT_NO_SPEECH_S`, `DEFAULT_SILENCE_S`, `STREAM_UPDATE_INTERVAL_S`) without re-exporting them.
   - `linux/contrib/desktop-glue/voice_remote_helpers.py:172` uses `re.sub(r"[^\w\s]", "", ...)` which does not strip `_` (ASCII punctuation).
3. **Hook Persistence TTL on Stale/Delayed Timestamps (`SPEC` §4.4):** `linux/contrib/desktop-glue/remote_state.py:337-338` passes `now=timestamp` (the incoming entry's `updated_at`) to prune hooks; a backdated entry or a detached `--hook antigravity` child delayed past `max_age_s` will persist an already-expired hook until read or superseded. Also `remote_state.py:235` rejects `write_remote_state` when `owner == expected_owner` if `state` rotates `owner_token`.
4. **Concurrency, Locking & Process-Spawn Hardening (`SPEC` §3.2, §6.4):**
   - `linux/contrib/desktop-glue/agy_session.py:497-503` invokes `self._update(...)` (firing `on_state`) while holding both `self._turn_lock` and `self._lock`; `agy_session.py:194,361` calls `self.proc.wait()` on stderr EOF before `_stop_process_group`, and `cancel()` (`agy_session.py:489-493`) holds `self._lock` across a 0.25s reap wait.
   - `linux/contrib/desktop-glue/agy_session.py:200,517-521` launches `[sys.executable, "-S", __file__, ...]` without `-I` (isolated mode), making the bootstrap and watchdog susceptible to `PYTHONPATH` shadowing and re-importing `agy_session` + `voice_agent_responder` twice per spawn.
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:142-146,184,208,261-268` holds `self._lock` across blocking `fcntl.flock` disk writes and bridge HTTP calls (`start_native_assistant`, `get_captions`, `post_native_reply`).
   - `linux/contrib/desktop-glue/rayneo_voice_agent.py:456-458` runs `on_ready` inside `run_loop` after the first poll, silently skipping `on_ready` if a caller passes a pre-set `stop_event`.
5. **HUD Parser Eager Default (`SPEC` §5.3):** `linux/contrib/desktop-glue/rayneo_hud.py:406-407` evaluates `state_file_path()` and `hooks_file_path()` at `build_parser()` time rather than defaulting to `None`, freezing env resolution at parser construction.

---

### 4. Overall Winner & Rationale

**Winner: Y.** Both submissions implement all four Component 3 contracts cleanly under Python 3.9 syntax and the 600-LOC cap, with no personal data leaks. **Y** wins on both rubric axes: its `VoiceAgent` concurrency/domain model avoids X's background-inference leak after status overlays, its `AppendStreamSender` avoids breaking on common trailing-whitespace LLM outputs (though Y needs a `final=True` close on rewrite divergence), its `remote_state.py` and `hud_board.py` avoid X's synthetic-timestamp TTL failures, column truncation, and `from_dict` fragility, its Rust↔Python E2E suite covers live overlay and captions takeover end-to-end with clean RAII isolation, and all three primary offline verification gates are strictly backed by post-final-edit `exit=0` logs.
