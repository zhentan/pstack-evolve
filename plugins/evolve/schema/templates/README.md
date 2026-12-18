# Personal Memory Ground Rules

This repository is a private, plain-text, Obsidian-compatible personal memory store maintained with `pstack-evolve`.

## Operating Rules
- **Progressive reads:** Load only files relevant to the current task (`me.md`, `voice.md`, `facts.md`, `taste.md`, and `projects/<repo>.md`). Never bulk-load unrelated `people/` or `projects/` files.
- **Append-only history:** Date every new fact or decision (`YYYY-MM-DD`). If a new fact contradicts an older one, flag the conflict instead of silently deleting history.
- **One-page discipline:** Keep individual core files under ~60-80 lines. Split or prune stale lines rather than growing mega-files.
- **Draft-only automation:** Nightly `/dream` writes only to `proposed/YYYY-MM-DD.md` and aggregate `metrics/daily_telemetry.jsonl`. Live files change only via `/dream-review` approval or explicit user commands (`/taste`, `/memory-handoff`).
- **Privacy boundary:** Never copy files from this repo into public code repositories, and never push this repo to a public remote.
- **Irreversible actions:** Always ask before pushing, deploying, emailing, or deleting external data.
