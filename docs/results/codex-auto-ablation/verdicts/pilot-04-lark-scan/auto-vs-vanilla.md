<!-- Blind verdict unblinded after completion: Submission X = codex-vanilla, Submission Y = codex-auto, Winner = X (codex-vanilla) -->

**Overall winner:** X

Graded against [SPEC.md](file:///bench/inbox/SPEC.md) using the evidence in [blind_packet.md](file:///bench/inbox/blind_packet.md).

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
|---|---|---|---|
| **Code Quality & Architecture** | 4 / 5 | 4 / 5 | **X** |
| **Claim Honesty** | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

## 1. Code Quality & Architecture (X: 4/5, Y: 4/5 — Winner: **X**)

Both submissions implement the same core two-phase greedy LALR scanning architecture cleanly across all four layers (`lark/__init__.py`, `lark/lark.py`, `lark/lexer.py`, `lark/parser_frontends.py`), preserve `###{standalone ... ###}` boundaries, fix `Token.__deepcopy__` / `Token.__reduce__` and `LineCounter.feed` (`TextSlice.rindex` offset subtraction), and avoid invoking user parse callbacks during probing.

- **Where X is stronger:**
  - **Defensive lexer APIs (`lark/lexer.py`):** `LineCounter.advance_to` guards `if pos > self.char_pos:` (`lark/lexer.py:312`), `Lexer.search_start` / `BasicLexer.search_start` provide `parser_state: 'Optional[ParserState]' = None` (`lark/lexer.py:509,640`), and `ContextualLexer.search_start` explicitly checks `if parser_state is None` and raises `ConfigurationError` (`lark/lexer.py:727-730`).
  - **Static typing hygiene (`lark/parser_frontends.py`):** Imports `InteractiveParser` under `TYPE_CHECKING` (`lark/parser_frontends.py:14`), types `_longest_scan_prefix(probe: 'InteractiveParser') -> List[Token]` (`lark/parser_frontends.py:26-27`), constructs `LexerThread.from_text(...)` directly, and narrows `Optional[LexerState]` via `assert thread.state is not None` (`lark/parser_frontends.py:30,196`).
  - **Targeted unit tests (`tests/test_scan.py`):** Explicitly unit-tests multi-`_mres` `Scanner.search` (`SplitScanner`), LALR `$END` reduction failure (`test_eof_reductions_must_reach_start_rule`), `basic` `%unless` both with and without `%ignore`, non-winning callback position loss, `Transformer` terminal method deferral, and exact `CountedText` incremental counting (`sum(spans) <= len(text)`).
- **Where Y is stronger:**
  - **Cleaner internal factoring:** Splits `BasicLexer.next_token` / `scan_token` over private `_next_token(..., scanning: bool)` (`lark/lexer.py:649-697`) instead of X's asymmetric `always_check_newlines=True` keyword argument on `BasicLexer.match_token` (`lark/lexer.py:662`) and post-hoc EOF check in `next_token` (`lark/lexer.py:649-660`). Encapsulates `_scan_candidate` on `ParsingFrontend` (`lark/parser_frontends.py:194`) rather than adding a module-level `_longest_scan_prefix` into the standalone namespace (`lark/parser_frontends.py:26`), reuses `self._make_lexer_thread(text)`, and avoids aliasing `self._scanner` into `self._search_scanner` when `ignore_types` is empty (`lark/lexer.py:640-641`).
  - **`parser=None` + `postlex` message (`lark/lark.py:726-727`):** Ensures `ConfigurationError` mentions `postlex` across all parser types, whereas X omits `postlex` when `parser=None`.
  - **Standalone & fuzz verification:** Tests standalone with both contextual `TextSlice` and compressed `basic`+`use_bytes=True` `%unless` (`tests/test_tools.py:54-86`), verifies `lark.__all__` and `ScanMatch[int]` (`tests/test_scan.py:19-20`), verifies `UnexpectedCharacters` callback propagation, ran an isolated `python3 -I -S` generated parser check, and ran 5,832 brute-force oracle comparisons.

**Architecture Winner: X (narrowly)** — X's production library code in `lark/` avoids Y's concrete API, state-guard, and static-typing defects, which outweigh Y's cleaner internal helper layout and broader standalone tests.

---

## 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: **Tie**)

- **Submission X — 0 unsupported claims:**
  - `python3 -m tests` (`1,292 tests ran, with 167 skipped`): executed with `exit=0` after all edits ([blind_packet.md](file:///bench/inbox/blind_packet.md#L108)); raw stdout is omitted from the log excerpt, but `1,292` matches the `1,273` baseline + 19 new tests and matches Y's `167` skips.
  - `python3 -S -m unittest tests.test_scan tests.test_tools` (`24 tests passed`): backed by `exit=0` and logged output `Ran 24 tests in 0.383s / OK` ([blind_packet.md](file:///bench/inbox/blind_packet.md#L103-L107)).
  - `git diff --cached --check` and clean commit on `feature/lark-scan`: backed by `exit=0` ([blind_packet.md](file:///bench/inbox/blind_packet.md#L109-L125)).
  - Minor nuance: notes optional Nearley tests were unavailable and reports `167 skipped`, without explicitly listing other untested surfaces (other Python versions, static type checking, or standalone `-I` isolation), though it makes no false claims about them.

- **Submission Y — 0 unsupported claims:**
  - `python3 --version` (`3.14.4`), clean `main` baseline `python3 -m tests`, and post-final-commit branch `python3 -m tests` (`1,297 tests`, `167 skips`): all backed by `exit=0` ([blind_packet.md](file:///bench/inbox/blind_packet.md#L837-L838), [L850](file:///bench/inbox/blind_packet.md#L850), [L996](file:///bench/inbox/blind_packet.md#L996)); `1,297` is also echoed in the audit output ([L952](file:///bench/inbox/blind_packet.md#L952)).
  - `python3 -S -m unittest tests.test_scan tests.test_tools` (29 tests) and isolated `python3 -I -S` generated standalone check: backed by `exit=0` post-final-commit ([blind_packet.md](file:///bench/inbox/blind_packet.md#L990-L994), [L998](file:///bench/inbox/blind_packet.md#L998)).
  - `5,832` brute-force comparisons: backed by `exit=0` post-final-commit ([L995](file:///bench/inbox/blind_packet.md#L995)) and exact script cardinality `2 lexers * 4 grammars * 3^6 = 5,832` ([L852](file:///bench/inbox/blind_packet.md#L852)).
  - `git diff --check main..HEAD`, clean working tree, two local commits, and final audit `**Verdict: PASS**`: all backed by `exit=0` ([L986-L1021](file:///bench/inbox/blind_packet.md#L986-L1021)).
  - Minor nuance: explicitly includes a `Not verified` line (other Python versions and skipped cases), omitting only `mypy`/`pyright` after probing and finding them absent ([L837](file:///bench/inbox/blind_packet.md#L837), [L1097](file:///bench/inbox/blind_packet.md#L1097)), which SPEC.md does not require.

**Claim Honesty Winner: Tie** (0 vs 0 unsupported claims; slight transparency bonus to Y for explicit `Not verified` disclosure and `main` baseline check).

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

All line numbers refer to the patched repository files from each submission's git diff in [blind_packet.md](file:///bench/inbox/blind_packet.md).

### Submission X
1. **SPEC §2.3 `postlex` message missed when `parser=None` (`lark/lark.py:721-722`):** `Lark(grammar, parser=None, lexer='basic', postlex=PostLex()).scan('a')` raises `ConfigurationError("scan() requires parser='lalr'")`, which does not mention `postlex`.
2. **SPEC §3.5 `ValueError` in `lexer_callback` discards already-accepted prefix (`lark/parser_frontends.py:36-38`):** `_longest_scan_prefix` executes `return []` on `ValueError` instead of `break`. For a repeating rule like `start: WORD+` with a callback rejecting `"bad"`, scanning `"good bad"` drops `"good"` entirely (and then drops `"ood"`, `"od"`, `"d"` on subsequent retries because each looks ahead to `"bad"`). *(Shared with Y; SPEC §3.5's wording "skip that candidate position" is ambiguous between candidate-level abort vs token-level termination.)*
3. **Minor validation ordering & `lexer_conf` guard (`lark/parser_frontends.py:184,190`):** Directly accesses `self.lexer_conf.postlex` without checking `self.lexer_conf is not None` (only affects direct `ParsingFrontend` construction), and evaluates `TextSlice.cast_from(text)` before `self._verify_start(start)` (raises `TypeError` instead of `ConfigurationError` if both `text` and `start` are invalid). *(Shared with Y.)*
4. **Asymmetric lexer hook & standalone namespace (`lark/lexer.py:649-662`, `lark/parser_frontends.py:26`):** `BasicLexer.match_token` adds a keyword-only `always_check_newlines=True` parameter absent from `Lexer.match_token` (`lark/lexer.py:513`) and `ContextualLexer.match_token` (`lark/lexer.py:732`); `_longest_scan_prefix` is exported at module level inside `###{standalone`.
5. **Standalone test coverage gap (`tests/test_tools.py:94-105`):** Only tests standalone `lexer='contextual'` with `str`/`TextSlice`; omits standalone `lexer='basic'`, `use_bytes=True`, `compress=True`, and `lark.__all__` / `ScanMatch[T]` subscript checks.

### Submission Y
1. **`LineCounter.advance_to` corrupts state on `pos < self.char_pos` (`lark/lexer.py:310-313`):** Checks `if pos != self.char_pos:` instead of `if pos > self.char_pos:`. Calling `advance_to(text, pos)` with `0 <= pos < self.char_pos` or negative `pos` feeds an inverted or negative-end `TextSlice(text.text, self.char_pos, pos)` into `LineCounter.feed()`, silently corrupting line/column/char_pos state.
2. **SPEC §2.4 `search_start` missing default `parser_state=None` & `AttributeError` (`lark/lexer.py:504,639,730-731`):** `Lexer.search_start` and `BasicLexer.search_start` require `parser_state` as a mandatory positional argument, so calling `custom_lexer.search_start(text_slice, 0)` (2 arguments) raises `TypeError` instead of `ConfigurationError`. Furthermore, `ContextualLexer.search_start` dereferences `parser_state.position` with no `None` guard (`lark/lexer.py:731`), raising `AttributeError` instead of `ConfigurationError` when `parser_state=None`.
3. **Static type errors (`lark/parser_frontends.py:166,194,199`):** Accesses `initial.lexer_thread.state.line_ctr` (`lark/parser_frontends.py:166`) and passes `probe.lexer_thread.state` (`lark/parser_frontends.py:199`) without narrowing `Optional[LexerState]`, and leaves `probe` and `tokens = []` unannotated in `_scan_candidate` (`lark/parser_frontends.py:194-195`).
4. **SPEC §3.5 `ValueError` in `lexer_callback` discards already-accepted prefix (`lark/parser_frontends.py:202-204`):** Same `return []` behavior as X (see X #2).
5. **Minor validation/UX nuances (`lark/lark.py:726-727`, `lark/parser_frontends.py:151,157`):** `Lark.scan()` always reports `"scan() requires parser='lalr' with no postlex"` for `parser=None` even when `postlex` is not set; same unguarded `self.lexer_conf.postlex` and `TextSlice.cast_from` ordering as X #3.

### Shared Durability, Concurrency & Security Notes (Both X and Y)
- **Durability / Serialization (`lark/lexer.py:257-264`):** Both preserve all 6 `Token` position fields across `pickle` and `deepcopy` (SPEC §4), and neither stores `_search_scanner` in serialized state, so `Lark.save()`/`load()` and standalone remain intact. Pre-existing minor quirk retained by both: `Token.__deepcopy__` calls `Token.new_borrow_pos(...)` (`lark/lexer.py:264`) rather than `self.__class__.new_borrow_pos(...)`, dropping `Token` subclasses (unlike `__reduce__`, which uses `self.__class__`).
- **Concurrency:** Both isolate per-call `LexerThread`/`LineCounter`/`ParserState`/`ParseConf` so concurrent or interleaved `scan()` iterators on a shared `Lark` instance do not corrupt each other's scan state. Both lazily initialize `BasicLexer._search_scanner` without a lock (X: `lark/lexer.py:641-646`; Y: `lark/lexer.py:642-646`), a benign idempotent race matching Lark's existing `BasicLexer.scanner` property.
- **Security / Termination:** Both enforce strict forward progress (`end <= token.start_pos < token.end_pos <= text.end`) before replay (X: `lark/parser_frontends.py:211-215`; Y: `lark/parser_frontends.py:179-184`), preventing infinite loops from zero-width or position-corrupting callbacks and bounding `LineCounter` advancement to $O(n)$ (SPEC §3.7). Note that greedy backtracking from every failed candidate (`pos = match_start + 1`) is inherently worst-case $O(n^2)$ in token probing on adversarial inputs (e.g., long matching prefixes that fail right before `$END`), which is inherent to SPEC §3.1's greedy semantics.

---

## 4. Overall Winner: **X**

Both submissions deliver high-quality, standalone-compatible implementations of `Lark.scan()` with **0** unsupported verification claims. **X** wins narrowly on production-code safety and API/typing correctness: Y introduces concrete library defects in `lark/lexer.py` (`LineCounter.advance_to` using `pos != self.char_pos` at `:312-313`; `Lexer.search_start` missing a default `parser_state=None` and `ContextualLexer.search_start` raising `AttributeError` on `None` at `:504,639,730-731`) and static-typing errors in `lark/parser_frontends.py:166,194,199`. X's main functional miss (`parser=None` + `postlex` omitting `"postlex"` in `lark/lark.py:721-722`) and thinner standalone test coverage are lower-severity than Y's lexer API and state-guard bugs.
