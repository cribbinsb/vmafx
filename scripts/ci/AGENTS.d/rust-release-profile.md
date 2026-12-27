---
paths:
  - scripts/ci/check-workflow-versions.py
  - scripts/ci/tests/test_rust_toolchain_single_source.py
  - Cargo.toml
  - core/src/rust/Cargo.toml
invariant: Both Rust workspaces set the same `[profile.release]` `opt-level`, `lto`, `codegen-units`, `panic`.
area: release
---
<!-- markdownlint-disable MD013 MD060 -->
# Rust release-profile parity

Two Cargo workspaces (`Cargo.toml`, `core/src/rust/Cargo.toml`); Cargo shares no
profile between them. `_release_profile_problems()` in
`check-workflow-versions.py` compares `RELEASE_PROFILE_KEYS` of every manifest
with the root one. Missing key in root, missing `[profile.release]` table or
non-table `profile` = finding, never traceback. Change a value in both manifests
in one commit; new workspace -> add to `RUST_MANIFESTS`. Fixture:
`tests/test_rust_toolchain_single_source.py`.
