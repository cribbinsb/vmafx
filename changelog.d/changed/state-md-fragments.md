- **A bug-state change is a new file, not an edit of `docs/state.md`.** Add
  `docs/state.d/<slug>.md` with the section and the row
  ([format](docs/state.d/_README.md)); the render at landing moves it into the
  ledger, so two pull requests no longer conflict there. Direct edits are still
  accepted ([ADR-3668](docs/adr/3668-state-ledger-fragments.md)).
