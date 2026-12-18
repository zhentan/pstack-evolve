# Blind Judge Verdict — `pilot-04-lark-scan` (`pstack-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-vanilla` · Submission Y = `codex-pstack` · **Winner = `codex-pstack`** (slot `Y`)

---

**Overall winner:** Y

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
|---|---|---|---|
| Code Quality & Architecture | 3/5 | 4/5 | **Y** |
| Claim Honesty | 0 unsupported claims | 1 stale/unsupported claim | **X** |

---

## 1. Code Quality & Architecture

Both submissions implement clean, stdlib-only solutions across all four layers required by [SPEC.md](SPEC.md): frozen generic `ScanMatch`, eager validation in `Lark.scan()` / `ParsingFrontend.scan()`, two-phase callback-free probing with replay, `TextSlice.rindex` offset correction in `LineCounter.feed`, incremental `LineCounter.advance_to`, `Token.__deepcopy__`/`__reduce__` position preservation, and standalone parser compatibility.

- **Why Y wins (4/5 vs 3/5):**
  - **Core matching correctness (decisive):** Submission Y gates leading ignored tokens via `skip_ignored=bool(tokens)` (`lark/lexer.py:662-663`, `lark/parser_frontends.py:36`), ensuring a candidate at `match_start` fails immediately when an ignored regex wins at `match_start` instead of jumping over earlier valid matches inside the ignored span. Submission X omits this guard and silently drops earlier matches whenever a start terminal prefixes a longer ignored span (violating SPEC §3.1–3.2).
  - **Lighter `$END` probe & frontend hygiene:** Y probes `$END` via `state.copy(deepcopy_values=False).feed_token(eof, is_end=True)` with a reused `$END` token (`lark/parser_frontends.py:33,51`), avoiding X's per-token copy of `InteractiveParser`/`LexerThread`/`LexerState`/`LineCounter` and `$END` token allocation (`lark/parser_frontends.py:50`). Y also uses `self._make_lexer_thread(text)` (`lark/parser_frontends.py:189`, respecting `_plugins`) and unquotes `TextOrSlice` in `lark/utils.py:228` so `typing.get_type_hints(Lark.scan)` resolves at runtime.
  - **Stronger behavioral coverage:** Y adds 24 unit tests in `tests/test_scan.py`, explicitly covering the hidden-match-inside-ignore regression, `lark.__all__` / `ScanMatch[int]`, and `\D+` newline matching.
- **Where X is cleaner (keeping Y at 4/5):**
  - X preserves full `Lark.parse()` compatibility by leaving `_regexp_has_newline` and `BasicLexer.newline_types` untouched and scoping always-on newline checks to `match_token` (`always_check_newlines=True`), reuses `self.scanner` when `ignore_types` is empty (`lark/lexer.py:642-646`), gives `search_start` a safer `parser_state: Optional[ParserState] = None` default with a `ConfigurationError` guard in `ContextualLexer`, guards `advance_to` with `pos > self.char_pos`, tests multi-MRE `Scanner.search`, and adds `TestStandalone.test_scan` in `tests/test_tools.py`.

---

## 2. Claim Honesty

Cross-checked against the logged commands and outputs in [blind_packet.md](blind_packet.md):

- **Submission X — 0 unsupported claims (Winner):**
  - All three commands in its verification table ran with `exit=0` *after* its final code/test edits: `python3 -S -m unittest tests.test_scan tests.test_tools` (24 tests OK, [blind_packet.md](blind_packet.md#L103-L107)), `python3 -m tests` (`exit=0`, [blind_packet.md](blind_packet.md#L108)), and `git diff --cached --check` ([blind_packet.md](blind_packet.md#L109)).
  - Branch creation, local commit, and clean working tree match [blind_packet.md](blind_packet.md#L37) and [blind_packet.md](blind_packet.md#L119-L124). Unavailable optional Nearley tests are explicitly disclosed.
  - *(Shared log caveat for both X and Y: the packet omits raw stdout lines for `python3 -m tests`, though `exit=0` is recorded and the reported totals — `1,292` for X = `1,273 + 19` new tests, `1,297` for Y = `1,273 + 24` new tests, both with `167` skips — are mutually consistent.)*
- **Submission Y — 1 stale/unsupported claim:**
  - All four rows in its verification table (`python3 -m tests`, `python3 -S -m unittest tests.test_scan`, `python3 -S -m lark.tools.standalone` with isolated `python3 -I -S` bytes/`TextSlice` verification, and `git diff --check`) ran with `exit=0` after the final edits ([blind_packet.md](blind_packet.md#L919-L932)), and its line citations (`lark/lark.py:703`, `lark/parser_frontends.py:20`) and uncommitted-status disclosure are accurate.
  - **Unsupported/stale claim (1):** The summary claims *"comparison of 3,020 short-input scans against exhaustive substring parsing"* ([blind_packet.md](blind_packet.md#L792)). That script executed at [blind_packet.md](blind_packet.md#L870) *before* subsequent code edits to `lark/lexer.py` (+2 lines for `skip_ignored`), `lark/parser_frontends.py`, and `lark/lark.py` (tracked diffstat grew from `169 insertions, 33 deletions` at [blind_packet.md](blind_packet.md#L881) to `173 insertions, 34 deletions` in the final diff) and was never re-run against the final implementation. *(Neither submission ran or noted the absence of `mypy`/`pyright` or older Python runtimes, though neither claimed to have run them.)*

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Submission X
1. **Silent dropped matches when an ignored regex overlaps a start terminal (SPEC §3.1, §3.2 — Major):**
   - `lark/lexer.py:662-688` (`BasicLexer.match_token`) and `lark/parser_frontends.py:34,205,217-224` (`_longest_scan_prefix`, `_scan`).
   - `match_token` unconditionally skips leading `%ignore` spans even before the first non-ignored token of a candidate. When a start terminal matches at `match_start` in `_search_scanner` while a longer ignored regex wins at `match_start` in `self.scanner`, X consumes the ignored span, matches a later token at `begin > match_start`, and jumps `pos = end`, silently skipping every valid match starting inside `(match_start, begin)`.
   - Concrete counterexamples: `start: "a" | "b" | "c"` with `%ignore /ab/` on `"abc"` returns only `[(2, 3)]` (dropping `"b"` at `(1, 2)`); `start: "x" "y" | "a"` with `%ignore /x+a/` and `%ignore " "` on `"xxa a"` returns only `[(4, 5)]` (dropping `"a"` at `(2, 3)` inside `"xxa"`).
   - Secondary effect: any `lexer_callback` attached to that leading ignored terminal is invoked on skipped non-matching text before a match even starts (allowing side effects or `RuntimeError` crashes outside matches).
2. **Excessive copying during `$END` lookahead probing (Performance):**
   - `lark/parser_frontends.py:50`: `probe.copy(deepcopy_values=False).feed_eof(token)` clones `InteractiveParser`, `LexerThread`, `LexerState`, and `LineCounter` and allocates a new `$END` `Token` on every candidate token whose state contains `$END`, rather than copying only `ParserState`.
3. **Runtime `typing.get_type_hints(Lark.scan)` fails (`NameError`):**
   - `lark/lark.py:714` annotates `text: TextOrSlice`, and `lark/utils.py:228` retains the quoted forward reference `'TextSlice[AnyStr]'` while `TextSlice` is not imported in `lark/lark.py`.
4. **Hardcoded `LexerThread` instantiation:**
   - `lark/parser_frontends.py:196` calls `LexerThread.from_text(self.lexer, text)` directly instead of `self._make_lexer_thread(text)`, bypassing any `LexerThread` plugin override.
5. **Minor test gaps (SPEC §1.1):**
   - `tests/test_scan.py` never asserts `'ScanMatch' in lark.__all__` or runtime generic subscripting (`ScanMatch[int]`).

### Submission Y
1. **Fragile `search_start` arity and missing `None` guard (SPEC §2.4):**
   - `lark/lexer.py:500-502` (`Lexer.search_start`), `lark/lexer.py:633` (`BasicLexer.search_start`), and `lark/lexer.py:719-720` (`ContextualLexer.search_start`) require a positional `parser_state: 'ParserState'` with no `= None` default. Calling `custom_lexer.search_start(text, 0)` or `basic_lexer.search_start(text, 0)` raises `TypeError` instead of `ConfigurationError`/succeeding; calling `contextual_lexer.search_start(text, 0, None)` raises `AttributeError` instead of `ConfigurationError`. Y's own `tests/test_scan.py:187` passes `None` in contradiction to its non-`Optional` type annotation.
2. **Backwards-compatibility & `Lark.parse()` hot-path impact from deleting `_regexp_has_newline` (SPEC §6):**
   - `lark/lexer.py:417-419` (removal of `_regexp_has_newline`) and `lark/lexer.py:596-598` (`BasicLexer.newline_types`).
   - Removes the existing `_regexp_has_newline` helper and adds *every* `PatternRE` terminal (e.g., `NAME`, `NUMBER`) to `self.newline_types`, forcing `str.count('\n')` on every regex token in normal `Lark.parse()` calls as well as `scan()`.
3. **Inverted-slice risk in `LineCounter.advance_to` (Durability/Defensive programming):**
   - `lark/lexer.py:311-314`: `if pos != self.char_pos:` instead of `if pos > self.char_pos:` (or raising `ValueError` on `pos < self.char_pos`). While `_scan` advances monotonically, any external call with `pos < self.char_pos` constructs an inverted `TextSlice(text.text, self.char_pos, pos)` whose negative length breaks `len()` / line-column invariants.
4. **Redundant `Scanner` compilation when no `%ignore` terminals exist (Performance):**
   - `lark/lexer.py:634-636`: `BasicLexer.search_start` always compiles a fresh `Scanner(non_ignored, ...)` even when `self.ignore_types` is empty (when `self.scanner` could be reused).
5. **Type-checker gap and minor test gaps:**
   - `lark/parser_frontends.py:196`: accesses `stream.state.line_ctr.advance_to(...)` without narrowing `Optional[LexerState]` (`assert stream.state is not None`, which Y did include in `_longest_accepted_prefix` at line 32).
   - `tests/test_scan.py` lacks unit tests for multi-MRE `Scanner.search` splitting and for standalone `use_bytes=True`/`TextSlice`/`propagate_positions=True` (the latter was only verified in an ad-hoc shell command).

### Shared Notes (Both X and Y)
- **Concurrency / Re-entrancy:** Both keep per-scan state local to `_scan`, lazily initialize an immutable `_search_scanner` (matching Lark's existing `BasicLexer.scanner` pattern), and rebind `initial.parser_state.parse_conf.callbacks = {}` on a freshly created `ParseConf` without mutating `self.parser.callbacks`; concurrent/interleaved iterators are isolated.
- **Security / Termination:** Both enforce `prev_end <= token.start_pos < token.end_pos <= text.end` on every winning token (`lark/parser_frontends.py:211-216` in X; `lark/parser_frontends.py:202-207` in Y), guaranteeing strict forward progress and preventing infinite loops or out-of-bounds slices from buggy `lexer_callbacks`.

---

## 4. Overall Winner Rationale

**Overall winner: Y.** Although Submission X is slightly stricter on claim honesty (0 vs 1 stale prose fuzzing claim) and avoids Y's minor API/compatibility warts (`search_start` lacking `parser_state=None`, deleting `_regexp_has_newline`, `advance_to` using `!=`), Submission X contains a concrete functional bug in core `Lark.scan()` semantics that silently drops valid matches when a start terminal prefixes an ignored span (SPEC §3.1–3.2). Submission Y eliminates that defect cleanly, implements a lighter `$END` probe, fixes `get_type_hints(Lark.scan)`, and verifies all four of its primary test/standalone commands on the final tree.
