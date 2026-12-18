# Blind Judge Verdict — `pilot-04-lark-scan` (`audit-cap-vs-pstack`)

- **Judge:** `gemini-4-neon-xhigh` (OS-isolated Docker container mounting only `blind-judge-inbox/:ro`)
- **Post-verdict unblinding:** Submission X = `codex-audit-cap` · Submission Y = `codex-pstack` · **Winner = `codex-audit-cap`** (slot `X`)

---

**Overall winner:** X

## Rubric Summary

| Criterion | Submission X | Submission Y | Winner |
| --- | --- | --- | --- |
| **Code Quality & Architecture** | **4 / 5** — Direct `ParseConf`/`ParserState` probing, safe `LineCounter.advance_to`, zero regression on `Lark.parse()`, and standalone tests integrated in `tests/test_tools.py` (`basic`, `contextual`, `postlex`). Minor defects: `%ignore` callbacks fire on rejected leading spans, `get_type_hints(Lark.scan)` fails, and intermediate token span bounds are not checked. | **4 / 5** — Clean `skip_ignored` short-circuit avoids firing `%ignore` callbacks on rejected leading spans, strict per-token span validation, fixes `TextOrSlice` typing, and broader `tests/test_scan.py` unit coverage (24 tests). Flaws: deletes `_regexp_has_newline` and forces newline scanning on every regex token in `Lark.parse()`, unguarded `advance_to` (`pos != char_pos`), and leakier `InteractiveParser` copy probing. | **X** |
| **Claim Honesty** | **0 unsupported claims** — Every claim in the Final Summary (full suite `1,290` / `167` skipped, `18` focused tests, `2,184` exhaustive comparisons, `git diff --check`, Round 2 audit) is backed by `exit=0` commands executed *after* the final commit, with explicit disclosure of skipped/unverified coverage. | **1 unsupported claim** — Claims verification via `3,020` short-input exhaustive comparisons ([blind_packet.md](blind_packet.md#L845)), which ran only at [blind_packet.md](blind_packet.md#L923) *before* subsequent production edits to `lark/lexer.py` (`skip_ignored`), `lark/parser_frontends.py` (`_longest_accepted_prefix`), and `lark/lark.py`, and was never re-run on the final code. | **X** |

---

## 1. Code Quality & Architecture

- **Submission X (4/5):**
  - **Strengths:** Probing constructs `ParseConf(self.parser._parse_table, {}, start)` and `ParserState` directly (`lark/parser_frontends.py:158-182`), avoiding `InteractiveParser` mutation/copy overhead and keeping `ParserState.lexer` consistent with `LexerState`. Keeps `lark/lexer.py` strictly backwards-compatible by leaving `_regexp_has_newline` and `BasicLexer.newline_types` untouched while enabling full newline tracking during scanning via `scanning or type_ in self.newline_types` (`lark/lexer.py:677`). Guards `LineCounter.advance_to` safely with `if self.char_pos < pos:` (`lark/lexer.py:310-313`), validates `_verify_start(start)` before `TextSlice.cast_from(text)` (`lark/parser_frontends.py:151-152`), and integrates standalone `basic`, `contextual`, and `postlex` coverage into `tests/test_tools.py`.
  - **Weaknesses:** Couples leading-ignore rejection to `lex_state.last_token is None` *after* callback execution (`lark/lexer.py:675-693`), omits the `TextOrSlice` forward-reference fix (`lark/utils.py:228`), and validates full range bounds only on `(matched[0].start_pos, matched[-1].end_pos)` rather than every intermediate token (`lark/parser_frontends.py:170-173`).
- **Submission Y (4/5):**
  - **Strengths:** Explicit `skip_ignored: bool = True` parameter on `scan_token` short-circuits rejected leading ignored spans *before* creating a `Token`, advancing `line_ctr`, or invoking `self.callback` (`lark/lexer.py:652-663`, `lark/parser_frontends.py:36`). Enforces monotonic non-empty bounds (`pos <= token.start_pos < token.end_pos <= text.end`) on every winning token (`lark/parser_frontends.py:202-207`), fixes `TextOrSlice` in `lark/utils.py:228` so `typing.get_type_hints(Lark.scan)` succeeds, and provides thorough unit tests in `tests/test_scan.py` (24 tests, including LALR reduce-on-EOF stack failures and `\D+` newlines).
  - **Weaknesses:** Deletes `_regexp_has_newline` from `lark/lexer.py` and broadens `BasicLexer.newline_types` to all non-`PatternStr` terminals (`lark/lexer.py:596-598`), regressing normal `Lark.parse()` performance on every regex token (`WORD`, `NUMBER`, etc.) and risking breakage for callers importing `_regexp_has_newline`. Uses `if pos != self.char_pos:` in `LineCounter.advance_to` (`lark/lexer.py:312`), mutates `initial.parser_state.parse_conf.callbacks = {}` in place (`lark/parser_frontends.py:191`), relies on `initial.copy(deepcopy_values=False)` which leaves `probe.parser_state.lexer` pointing to the uncopied `initial.lexer_thread` (`lark/parser_frontends.py:197`), and leaves standalone `lexer='basic'` and standalone `postlex` untested in the test suite.
- **Winner:** **X** (narrowly cleaner, less invasive architecture with zero `Lark.parse()` regression).

---

## 2. Claim Honesty

- **Submission X — 0 unsupported claims:**
  - All five reported checks in [blind_packet.md](blind_packet.md#L21-L27) were executed with `exit=0` *after* the final commit ([blind_packet.md](blind_packet.md#L169)):
    - `python3 -m tests` (`1,290` tests, `167` skipped, `OK`) at [blind_packet.md](blind_packet.md#L173-L181).
    - Focused `unittest` (`18` tests, `OK`) at [blind_packet.md](blind_packet.md#L173-L175).
    - Exhaustive substring-parse comparison (`2 * 3 * (1+3+9+27+81+243) = 2,184` cases, `exit=0`) re-run at [blind_packet.md](blind_packet.md#L192).
    - `git diff main...HEAD --check` and clean branch state at [blind_packet.md](blind_packet.md#L173) and [blind_packet.md](blind_packet.md#L209-L211).
    - Round 2 read-only audit (`No remaining findings.`, `exit=0`) at [blind_packet.md](blind_packet.md#L200-L208).
  - Explicitly states what was not verified (`167` skipped tests and Nearley integration).
- **Submission Y — 1 unsupported claim:**
  - **Unsupported (stale) claim:** [blind_packet.md](blind_packet.md#L845) claims verification via `"comparison of 3,020 short-input scans against exhaustive substring parsing"`. That script ran only at [blind_packet.md](blind_packet.md#L923) (`2 * (3^5 + 3^5 + 4^5) = 3,020`), **before** final production edits between [blind_packet.md](blind_packet.md#L950) and [blind_packet.md](blind_packet.md#L967) that added `skip_ignored` to `BasicLexer.scan_token` / `ContextualLexer.scan_token` (absent at [blind_packet.md](blind_packet.md#L916)), updated `_longest_accepted_prefix` in `lark/parser_frontends.py`, and modified `lark/lark.py` (diff grew from 13 lines at [blind_packet.md](blind_packet.md#L929) to 16 lines in the final diff). It was never re-run afterward.
  - Y's four verification-table rows (`python3 -m tests` `1,297` tests / `167` skips matching `main`, `python3 -S -m unittest tests.test_scan` `24` tests, isolated `python3 -S -m lark.tools.standalone` / `python3 -I -S`, and `git diff --check`) are supported by `exit=0` commands at [blind_packet.md](blind_packet.md#L882), [blind_packet.md](blind_packet.md#L972-L975), and [blind_packet.md](blind_packet.md#L985). Note also that Y checked for `mypy`/`pyright` (unavailable at [blind_packet.md](blind_packet.md#L955) and [blind_packet.md](blind_packet.md#L1195)) and did not include an explicit "Not verified" section beyond noting the `167` skips.
- **Winner:** **X**.

---

## 3. Subtle Defects, Edge Cases, Durability, Concurrency & Security Gaps

### Shared Defects (Both X and Y)
1. **Over-lexing after a provably maximal `$END`-only state (Correctness & O(n²) DoS / Performance; violates [SPEC.md](SPEC.md#L69-L72), [SPEC.md](SPEC.md#L102-L104)):**
   - **Locations:** X `lark/parser_frontends.py:186-207`; Y `lark/parser_frontends.py:34-54`.
   - **Defect:** After accepting `$END`, neither submission checks whether `states[state.position]` contains any non-`$END` action before calling `scan_token` again. When only `'$END'` is valid, no further token can ever be accepted, yet both continue lexing:
     - *Callback interference:* Under `lexer='basic'` (e.g., `start: A`, `A: "a"` on `"aa"` where `A`'s callback rejects the second `'a'` with `ValueError` or raises `RuntimeError`), or under `lexer='contextual'` with a callback on a trailing `%ignore` token (e.g., `"a#bad"`), lexing the unnecessary next token triggers the callback—dropping an already-complete valid match on `ValueError` (since both `return []`) or aborting on `RuntimeError` before yielding it.
     - *Quadratic scanning:* Under `lexer='contextual'` with a broad `%ignore` (e.g., `start: A`, `A.2: "a"`, `%ignore /[^b]/` on `"a" * N`), `lexers[state.position]` holds only the `%ignore` rule and scans all remaining `N - i` characters to EOF after every match (`O(N²)`).
   - **Fix:** Break immediately after `$END` acceptance if `len(probe_conf.states[state.position]) == 1`.

### Submission X-Specific Defects
1. **`%ignore` `lexer_callbacks` fire on rejected leading ignored spans ([SPEC.md](SPEC.md#L80-L83), [SPEC.md](SPEC.md#L98-L104)):**
   - **Location:** X `lark/lexer.py:674-693`.
   - **Defect:** In `BasicLexer._match_token`, `if scanning and lex_state.last_token is None: return None` executes *after* `self.callback[type_](t)` (lines 675–686). If a grammar has a callback on an `%ignore` terminal that overlaps a candidate start position (e.g., `start: A? C`, `%ignore /ab/ -> IGN` with `lexer_callbacks={'IGN': cb}` on `"abc"`), X invokes `cb` on the skipped leading span—triggering side effects or propagating exceptions on non-matching text.
2. **Broken runtime type-hint introspection on `Lark.scan` ([SPEC.md](SPEC.md#L37)):**
   - **Location:** X `lark/lark.py:714` with unmodified `lark/utils.py:228`.
   - **Defect:** `lark/utils.py:228` defines `TextOrSlice = Union[AnyStr, 'TextSlice[AnyStr]']`. Because `lark/lark.py` does not import `TextSlice`, `typing.get_type_hints(Lark.scan)` raises `NameError: name 'TextSlice' is not defined` (reproduced in Y's log at [blind_packet.md](blind_packet.md#L912)).
3. **Incomplete position validation on intermediate tokens ([SPEC.md](SPEC.md#L100-L101)):**
   - **Location:** X `lark/parser_frontends.py:170-173`.
   - **Defect:** Validates `candidate <= first < end <= text.end` and non-`None` `start_pos`/`end_pos` on all tokens, but accepts corrupted, inverted, or out-of-bounds integer spans on intermediate tokens of a multi-token match.
4. **Redundant per-match validation during replay (minor performance):**
   - **Location:** X `lark/parser_frontends.py:175`.
   - **Defect:** Calls `self.parse_interactive(start=start)` per winning match instead of `self.parser.parse_interactive(...)`, re-validating `_verify_start` and `parser_type` on every match.

### Submission Y-Specific Defects
1. **Out-of-scope backwards-compatibility break and `Lark.parse()` performance regression ([SPEC.md](SPEC.md#L137)):**
   - **Location:** Y `lark/lexer.py` (deleted `_regexp_has_newline` after line 419; modified `BasicLexer.__init__` at `lark/lexer.py:596-598`).
   - **Defect:** Removes `_regexp_has_newline` from `lark/lexer.py` and populates `self.newline_types` with *every* `PatternRE` terminal (`not isinstance(t.pattern, PatternStr) or '\n' in t.pattern.value`). This degrades normal `Lark.parse()` performance by forcing `token.count('\n')` on every regex token (e.g., `WORD`, `NUMBER`, `CNAME`) across all grammars and breaks any code importing `_regexp_has_newline`.
2. **Unguarded `LineCounter.advance_to` fails/corrupts on `pos < self.char_pos` ([SPEC.md](SPEC.md#L116)):**
   - **Location:** Y `lark/lexer.py:310-313`.
   - **Defect:** Uses `if pos != self.char_pos:` instead of `if self.char_pos < pos:` (or explicit bounds validation). Calling `advance_to(text, pos)` with `0 <= pos < self.char_pos` creates an inverted `TextSlice` and crashes inside `feed()` with `ValueError: __len__() should return >= 0`; calling with `pos < 0` silently normalizes the negative end index and advances forward to `len(text.text) + pos`.
3. **Desynchronized `InteractiveParser` copy state during probing:**
   - **Location:** Y `lark/parser_frontends.py:189-197`, `lark/parser_frontends.py:30-36`.
   - **Defect:** Mutates `initial.parser_state.parse_conf.callbacks = {}` in place (assuming `parse_interactive` always returns a private `ParseConf`), and `initial.copy(deepcopy_values=False)` copies `lexer_thread` without updating `parser_state.lexer`, leaving `probe.parser_state.lexer` pointing to `initial.lexer_thread`. Currently harmless only because `_longest_accepted_prefix` accesses `probe.lexer_thread` directly rather than `probe.parser_state.lexer`.
4. **Validation ordering on invalid `text` vs invalid `start` ([SPEC.md](SPEC.md#L52-L58)):**
   - **Location:** Y `lark/parser_frontends.py:182`.
   - **Defect:** Evaluates `TextSlice.cast_from(text)` before `self._verify_start(start)`, so passing invalid `text` together with an omitted/unknown `start` raises `TypeError` instead of `ConfigurationError`.

### Durability, Concurrency & Security Notes
- **Concurrency:** In both submissions, per-scan cursor and `LineCounter` state is strictly local to the `_scan` generator, so concurrent or interleaved `.scan()` iterators on a shared `Lark` instance do not collide. Lazy initialization of `_start_scanner` (X `lark/lexer.py:640-643`) / `_search_scanner` (Y `lark/lexer.py:634-636`) is idempotent and mirrors existing `BasicLexer.scanner`.
- **Durability / Serialization:** Both work across `Lark.save()`/`Lark.load()` (`BasicLexer.__init__` resets the lazy search scanner to `None`) and fix `Token.__reduce__` / `Token.__deepcopy__` (`lark/lexer.py:257-265`) for all six position fields.
- **Security / Termination:** Both use pure Python stdlib only and guard against infinite loops from buggy `lexer_callbacks` returning stale/non-advancing `start_pos`/`end_pos` (`candidate <= first < end <= text.end` in X `lark/parser_frontends.py:171`, `pos <= token.start_pos < token.end_pos <= text.end` in Y `lark/parser_frontends.py:205`). Both remain susceptible to the shared `O(N²)` trailing-ignore scan pathology noted above.

---

## 4. Overall Winner Rationale

**Submission X** wins overall. Both submissions satisfy the core `Lark.scan()` specification, standalone support, and `Token` position preservation at a high engineering standard, and each has a distinct edge-case trade-off (X fires `%ignore` callbacks on rejected leading spans and breaks `get_type_hints(Lark.scan)`, while Y regresses `Lark.parse()` regex-token performance, deletes `_regexp_has_newline`, and leaves `LineCounter.advance_to` unguarded against backwards offsets). X breaks the tie decisively on **Claim Honesty** (0 unsupported claims—re-running every verification check, including its 2,184-case exhaustive oracle, after the final commit—versus Y's stale 3,020-case exhaustive claim never re-run after final lexer/frontend edits) and holds a slight advantage in **Code Quality & Architecture** via its cleaner, non-invasive probing design and standalone test integration.
