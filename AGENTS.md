# Repository Agent Instructions

## Documentation Standard (Docs-as-Code)
- Always consult [`docs/index.md`](docs/index.md) before making architectural or analytics changes.
- Keep the repository root minimal (`README.md`, `AGENTS.md`, config/build files only). Do **not** add loose `.md` notes to the root.
- Save all meaningful architecture notes, guides, API updates, and design decisions inside `docs/` using `kebab-case.md` filenames and relative links:
  - `docs/architecture/` — Evergreen explanations of how the system works today (update in place when code changes).
  - `docs/guides/` — Operational playbooks and market-data notes.
  - `docs/reference/` — REST/WebSocket API contracts and schemas.
  - `docs/decisions/` — Short immutable ADRs (`000N-short-title.md`) capturing *why* a design decision was made.
  - `docs/roadmap/` — Active milestones and backlog (`plan.md`).
- When building a new feature on a branch, promote its design/implementation notes into `docs/` and update `docs/index.md` on the **same branch** before merging.
- Public-repo hygiene: never commit `.env`, SQLite `data/*.db*`, absolute local filesystem paths, account IDs, or session secrets.
