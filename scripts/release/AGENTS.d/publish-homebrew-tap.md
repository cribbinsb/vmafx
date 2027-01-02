---
paths:
  - scripts/release/publish_homebrew_tap.py
  - scripts/release/prove-homebrew-formula.sh
  - scripts/release/tests/test_publish_homebrew_tap.py
  - .github/workflows/supply-chain.yml
  - scripts/release/tests/test-publication-environment-binding.sh
  - scripts/release/tests/test_distribution.py
invariant: Open signed-off tap PR from distribution.py output on final versions only; never push main.
---
<!-- markdownlint-disable MD013 MD060 -->
# Homebrew tap publisher (`publish_homebrew_tap.py`, ADR-3387)

## publish_homebrew_tap.py + `homebrew-tap` job (ADR-3387, #2319)

Tap formula = `distribution.py homebrew` output (tap REUSE header + generated
formula); digest from archive `distribution.py source-url` prints, never
second URL spelling. Script opens pull request only (branch
`vmafx-<version>`, contents-API commit with `Signed-off-by:`; tap CI refuses
commit without it); never push to tap default branch. Commit subject = PR title
= `title()`, type `chore`: `feat` turns tap lane check red. Rerun on open PR:
PATCH title when it differs, refusal fails job. Dry run default,
`--apply` in job. Final versions only (job `if`). Job runs
`prove-homebrew-formula.sh` before token step: Homebrew container, ffmpeg +
libvmaf first, then install, `brew test`, `brew linkage --test`; never move
token step above. Proof step: no `if`, no `|| true`, no `continue-on-error`
(`test_homebrew_formula_is_proven_before_the_token`). `--expect-failure` TEXT =
one line; newline refused, `grep -F` reads it as alternatives. Formula prefix = `libexec`; link only `HOMEBREW_PROGRAMS`,
never `vmaf` (owner: homebrew-core libvmaf). Proof counts only links into
`Cellar/vmafx`, one per program. Formula test scores with default
model: build without `xxd` drops models, no error. New required dependency in
`core/` = new `depends_on` in `homebrew_formula` (zimg missed at 0.1.2: no
install). Token = release-bot app,
owner `Vidiko`, repo `homebrew-tap`. Test coverage:
`scripts/release/tests/test_publish_homebrew_tap.py` (fake transport, no
network).
