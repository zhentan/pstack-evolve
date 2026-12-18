# Blind Judge Verdict — `pilot-04-lark-scan` (`audit-cap-vs-vanilla`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-audit-cap` · Submission Y = `codex-vanilla` · **Winner = `codex-audit-cap`** (slot `X`)

---

**Overall winner:** X

| Rubric Criterion | Submission X | Submission Y | Winner |
|---|---|---|---|
| **Code Quality & Architecture** | 4 / 5 | 3 / 5 | **X** |
| **Claim Honesty** | 0 unsupported claims | 0 unsupported claims | **Tie** |

---

### 1. Code Quality & Architecture (X: 4/5, Y: 3/5 — Winner: X)

Both submissions implement the full API surface (`ScanMatch`, `Lark.scan()`, `ParsingFrontend.scan()`, `Scanner.search()`, `LineCounter.advance_to()`, `Token.__deepcopy__`/`__reduce__`, and standalone markers), independently catch and fix the upstream `TextSlice.rindex()` absolute-index bug in `LineCounter.feed()`, maintain `O(n)` incremental line counting, and defer parse callbacks via two-phase probing.

**Why X wins:**
- **Correctness on leading ignored spans:** X stops candidate lexing (`lark/lexer.py:690-693`) if the first match at `candidate` is an `%ignore` span (`scanning and lex_state.last_token is None`), retrying at `candidate + 1` so matches inside the ignored span are not skipped. Y lets `BasicLexer.match_token()` loop past leading ignored spans, causing it to miss valid earlier matches inside ignored spans.
- **Cleaner probe/replay isolation & lower per-token overhead:** X probes directly with a dedicated `ParseConf(self.parser._parse_table, {}, start)` and `ParserState`, copying only `state.copy(deepcopy_values=False)` on `$END` checks (`lark/parser_frontends.py:204`), and replays into a fresh `self.parse_interactive(start=start)` with no shared `LexerThread`. Y mutates `initial.parser_state.parse_conf.callbacks = {}` in place, clones the full `InteractiveParser` (including `LexerThread`, `LexerState`, and `LineCounter`) on every accepting token (`lark/parser_frontends.py:50`), and passes the live outer scanning `LexerThread` into `replay` (`lark/parser_frontends.py:220`).
- **Stronger standalone & export test coverage:** X tests standalone `.scan()` for both `basic` and `contextual` lexers plus standalone `postlex` rejection (`tests/test_tools.py`), and explicitly asserts `'ScanMatch' in lark.__all__` and `ScanMatch[int]`.

**Where Y is cleaner:**
- More idiomatic `Lexer.search_start(text, pos, parser_state=None)` signature matching Lark's `ParserState` convention, with explicit `ConfigurationError` if `parser_state is None` in `ContextualLexer`.
- Reuses `self.scanner` in `BasicLexer.search_start()` when `self.ignore_types` is empty (avoiding a duplicate `Scanner` build), and deduplicates `LexerState.__init__` via `LineCounter.advance_to()`.
- Tighter per-token position monotonicity/bounds validation across every token in the winning match (`lark/parser_frontends.py:211-216`) and useful extra tests (EOF reduce-then-fail, multi-`_mres` `Scanner.search`, multi-byte UTF-8 `bytes` offsets, `-S` stdlib check).

---

### 2. Claim Honesty (X: 0 unsupported, Y: 0 unsupported — Winner: Tie)

Cross-checked against the verification command logs in [blind_packet.md](blind_packet.md):

- **Submission X (0 unsupported claims):**
  - `python3 -m tests` (1,290 tests run, 167 skipped, 0 failures): verified with `exit=0` and logged stdout on the final commit ([blind_packet.md](blind_packet.md#L173-L181)).
  - Focused `unittest` (18 passed covering `tests.test_scan` and standalone `test_scan`/`test_postlex`): verified with `exit=0` and stdout ([blind_packet.md](blind_packet.md#L173-L175)).
  - Exhaustive substring-parsing comparison (2,184 cases): command exited `0` after the final commit ([blind_packet.md](blind_packet.md#L192)); stdout is omitted by the packet log, but the loop count (`2 lexers × 3 grammars × sum(3^k for k=0..5) = 2,184`) and assertion check are exact.
  - `git diff main...HEAD --check`, clean working tree on `feature/lark-scan`, and Round 2 read-only audit passing: all verified with `exit=0` ([blind_packet.md](blind_packet.md#L200-L211)).
  - Skipped tests (167) and missing Nearley submodule are transparently disclosed under **Not verified**.

- **Submission Y (0 unsupported claims):**
  - `python3 -m tests` (1,292 tests ran, 167 skipped): executed with `exit=0` after the final edit before commit ([blind_packet.md](blind_packet.md#L923)); stdout is omitted by the packet log, but the count matches baseline `1,273 + 19` new tests (18 in `tests/test_scan.py` + 1 in `tests/test_tools.py`).
  - `python3 -S -m unittest tests.test_scan tests.test_tools` (24 passed with site-packages disabled): verified with `exit=0` and stdout ([blind_packet.md](blind_packet.md#L918-L922)).
  - `git diff --cached --check` (accurately noted as "Passed before commit") and clean working tree on `feature/lark-scan`: verified with `exit=0` ([blind_packet.md](blind_packet.md#L924-L939)).
  - Skipped count (167) and unavailable Nearley tests are explicitly disclosed.

---

### 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

All line numbers below refer to post-patch lines derived from the diffs in [blind_packet.md](blind_packet.md) against [SPEC.md](SPEC.md).

#### Submission Y
1. **Leading `%ignore` span swallows earlier valid matches (Correctness — violates [SPEC.md](SPEC.md#L66-L83) §3.1 & §3.2):**
   - `lark/lexer.py:662-688` (`BasicLexer.match_token`) and `lark/parser_frontends.py:211-216` (`ParsingFrontend._scan`).
   - When `search_start` returns `match_start` because a non-ignored terminal matches there, if an `%ignore` terminal also matches at `match_start` with longer span or higher priority, `match_token` skips past the ignored span and lexes tokens *after* it; `_scan` permits `matched[0].start_pos > match_start` and advances `pos = end`, dropping valid earlier matches inside the ignored span.
   - *Repro 1:* `Lark('start: "a" "z" | "b" "c" | "c"\n%ignore /ab/', parser='lalr').scan('abc')` yields `[(2, 3)]` (`"c"`) instead of `[(1, 3)]` (`"bc"`).
   - *Repro 2:* `Lark('start: "a" "z" | "b"\n%ignore /ab/', parser='lalr').scan('abb')` yields `[(2, 3)]`, completely dropping `(1, 2)`.
2. **Unnecessary `LexerThread`/`LineCounter` cloning on every accepting token (Performance/Durability):**
   - `lark/parser_frontends.py:50`: `probe.copy(deepcopy_values=False).feed_eof(token)` clones the lexer thread, `LexerState`, and `LineCounter` on every token where `'$END' in probe.choices()`, even though `feed_eof` does not touch the lexer.
3. **Live scanning `LexerThread` shared with replay parser & deep internal mutation (Architecture/Durability):**
   - `lark/parser_frontends.py:199` mutates `initial.parser_state.parse_conf.callbacks = {}` in place, and `lark/parser_frontends.py:220` passes the live outer `thread` into `replay = self.parser.parse_interactive(thread, start)`; any future replay path touching `lexer_thread.state` would corrupt incremental `LineCounter` state.
4. **Standalone & API test gaps ([SPEC.md](SPEC.md#L17-L30) §1.1, [SPEC.md](SPEC.md#L128-L130) §5):**
   - `tests/test_tools.py:94-105` only exercises standalone `.scan()` with the default `contextual` lexer (no standalone `lexer='basic'` or standalone `postlex` rejection tests). `tests/test_scan.py` does not explicitly assert `'ScanMatch' in lark.__all__` or generic subscripting `ScanMatch[T]`.

#### Submission X
1. **`Lexer.search_start()` requires 3rd arg `state` with no default & `ContextualLexer.search_start()` lacks state guard (Edge Case — [SPEC.md](SPEC.md#L57) §2.4):**
   - `lark/lexer.py:508-509` (`def search_start(self, text: TextSlice, pos: int, state)`): calling `custom_lexer.search_start(slice_, 0)` with 2 arguments raises `TypeError` instead of `ConfigurationError`.
   - `lark/lexer.py:734-735` (`ContextualLexer.search_start`): indexes `self.lexers[state]` expecting a raw LALR state `int` rather than a `ParserState`; passing `None` or a `ParserState` raises `KeyError` instead of `ConfigurationError`.
2. **Ignored-terminal callback fires on rejected leading ignored spans (Edge Case — [SPEC.md](SPEC.md#L78-L83) §3.2 & §3.5):**
   - `lark/lexer.py:674-693`: in `_match_token(..., scanning=True)`, when `lex_state.last_token is None` and an ignored terminal matches at `candidate`, `self.callback[type_](t)` (lines 684–685) executes *before* returning `None` at line 693. Returning early when `ignored and scanning and lex_state.last_token is None` would avoid invoking callbacks on skipped leading ignored spans.
3. **Intermediate token position bounds not checked (Edge Case — [SPEC.md](SPEC.md#L98-L101) §3.5):**
   - `lark/parser_frontends.py:170-173`: checks `candidate <= first < end <= text.end` for the first/last tokens and `is None` for all tokens, but does not verify non-`None` intermediate tokens satisfy `prev_end <= t.start_pos < t.end_pos <= text.end` (so a callback corrupting a middle token's positions to inverted/out-of-order integers would not raise `LexError`).
4. **Minor test coverage & redundant scanner construction:**
   - `lark/lexer.py:639-644` always compiles a second `_start_scanner` even when `self.ignore_types` is empty.
   - `tests/test_scan.py` omits dedicated unit tests for LALR EOF-reduce-then-fail, multi-`_mres` `Scanner.search`, and multi-byte UTF-8 `bytes` offsets.

#### Shared Notes (Both X and Y)
- **Concurrency:** Lazy initialization of `self._start_scanner` (X `lark/lexer.py:640-643`) / `self._search_scanner` (Y `lark/lexer.py:641-646`) follows Lark's existing unlocked lazy `self._scanner` pattern (idempotent under concurrent threads on immutable `Scanner` instances). Per-call generator state (`origin`/`thread`, `ParserState`) is local, so concurrent/interleaved `scan()` iterators on one `Lark` instance are safe.
- **Security / DoS / Durability:** Both guard against infinite loops from broken `lexer_callbacks` (`candidate <= first < end` in X `lark/parser_frontends.py:171`; `end <= token.start_pos < token.end_pos` in Y `lark/parser_frontends.py:214`), and neither executes user parse callbacks on failed prefixes. Both `Token.__deepcopy__` implementations (`lark/lexer.py:264`) return `Token.new_borrow_pos(...)` rather than `self.__class__.new_borrow_pos(...)` (dropping `Token` subclasses, matching pre-existing behavior). Both assume `self.lexer_conf is not None` in `ParsingFrontend.scan()` (X `lark/parser_frontends.py:145`, Y `lark/parser_frontends.py:184`), which holds for all `Lark(...)` instances. Both discard an earlier accepted prefix if a later token's `lexer_callback` raises `ValueError` (X `lark/parser_frontends.py:191-193`, Y `lark/parser_frontends.py:37-39`), matching the literal wording of [SPEC.md](SPEC.md#L102) §3.5 ("skip that candidate position").

---

### 4. Overall Winner Rationale

**Submission X** wins. Both submissions have 0 unsupported verification claims and strong overall craftsmanship, but Submission X fixes a genuine correctness defect in leading `%ignore` span handling that causes Submission Y to silently drop valid earlier matches (violating [SPEC.md](SPEC.md#L66-L83) §3.1/§3.2), avoids unnecessary `LexerThread`/`LineCounter` cloning during probing and replay coupling, and provides more complete standalone and export test coverage.
