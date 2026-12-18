---
name: memory-handoff
description: Write a concise (<1-page, <=60 lines) session handoff into private workspace memory for immediate pickup in a fresh conversation without context rot.
disable-model-invocation: true
---

# `/memory-handoff` — Concise Session Handoff

Capture the durable state of the current session in `<memory-dir>/handoffs/YYYY-MM-DD-<repo>-<slug>.md` so a fresh session can resume immediately without dragging stale context.

## Procedure

1. Resolve `<memory-dir>` (`${PSTACK_MEMORY_DIR:-~/Projects/.pstack-evolve/memory}`). Reference `<plugin-root>/schema/templates/handoff-template.md` (`../..` relative to this skill directory) if needed for exact section headings.
2. Identify current repo name (`basename $(git rev-parse --show-toplevel)` or workspace folder), current branch, and short HEAD SHA.
3. Write `<memory-dir>/handoffs/YYYY-MM-DD-<repo>-<slug>.md` (`0600` perms) strictly **<= 60 lines** containing ONLY:
   - **Branch / Commit** & exact working-tree status
   - **Decisions & Why** (concrete rationale, no fluff)
   - **Finished vs Remaining** (verified done items + exact next command/step)
   - **Key Files** (exact paths + line ranges where helpful)
   - **Failed Attempts (Do Not Repeat)** (dead ends + root cause)
4. Scrub any secrets, tokens, or credentials before writing.
5. Commit locally inside `<memory-dir>` (never push) and print the clickable `file://` link to the handoff file.
