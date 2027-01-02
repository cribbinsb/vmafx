## State ledger rows arrive as `docs/state.d/` fragments (2026-12-24)

Fork-only; upstream has no state ledger. `make docs-render` now writes
`docs/state.md` and deletes the fragments it applied
([ADR-3668](adr/3668-state-ledger-fragments.md)). A branch that edits the ledger
directly still merges as before. Keep the five section headings the renderer
names in `scripts/docs/state_fragments.py`; renaming one breaks the render.
