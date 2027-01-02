#!/usr/bin/env bash
# Test harness for scripts/ci/release-pr-exempt.sh (ADR-1151, ADR-1388).
#
# Runs the predicate with every combination of head ref, author identity,
# and diff content that the release pipeline can produce, and asserts the
# emitted `exempt=` value. Hermetic: only `mktemp -d` is written.
#
# Usage: bash scripts/ci/tests/test-release-pr-exempt.sh
#
# Exit 0 on all-pass, 1 on any failure.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
GATE="$SCRIPT_DIR/../release-pr-exempt.sh"
# shellcheck source=scripts/lib/clean-git-env.sh
. "$SCRIPT_DIR/../../lib/clean-git-env.sh"

if [[ ! -f "$GATE" ]]; then
  printf 'ERROR: %s not found\n' "$GATE" >&2
  exit 1
fi

TMPDIR_TESTS="$(mktemp -d)"
NOGIT_DIR="$TMPDIR_TESTS/nogit"
mkdir -p "$NOGIT_DIR"
cleanup() {
  rm -rf -- "$TMPDIR_TESTS"
}
trap cleanup EXIT

pass=0
fail=0

# expect <label> <want-exempt> <head-ref> <author> <author-type> [diff-file] [pat-user]
expect() {
  local label="$1" want="$2" head_ref="$3" author="$4" author_type="$5"
  local diff_file="${6:-}"
  local pat_user="${7:-lusoris}"
  local out_file="$TMPDIR_TESTS/out"
  local log_file="$TMPDIR_TESTS/log"
  : >"$out_file"
  local rc=0
  # Run the gate outside any Git checkout. Without DIFF_FILE it diffs the checkout
  # it runs in against origin/master, and inside the release PR's own CI run that
  # diff is release-shaped, so the "without diff" cases saw a diff and failed on
  # every release PR (T-CI-RELEASE-PR-EXEMPT-TEST-READS-CHECKOUT-2026-10-07).
  # GIT_CEILING_DIRECTORIES stops Git from finding a repository above the scratch
  # directory.
  (
    cd "$NOGIT_DIR" &&
      GIT_CEILING_DIRECTORIES="$TMPDIR_TESTS" \
        HEAD_REF="$head_ref" \
        PR_AUTHOR="$author" \
        PR_AUTHOR_TYPE="$author_type" \
        DIFF_FILE="$diff_file" \
        RELEASE_BOT_PAT_USER="$pat_user" \
        GITHUB_OUTPUT="$out_file" \
        bash "$GATE"
  ) >"$log_file" 2>&1 || rc=$?
  if [[ $rc -ne 0 ]]; then
    printf 'FAIL %s: exited %d (must always exit 0)\n' "$label" "$rc"
    sed 's/^/      /' "$log_file"
    fail=$((fail + 1))
    return
  fi
  local got
  got="$(sed -n 's/^exempt=//p' "$out_file")"
  if [[ "$got" != "$want" ]]; then
    printf 'FAIL %s: GITHUB_OUTPUT exempt=%s, want %s\n' "$label" "$got" "$want"
    sed 's/^/      /' "$log_file"
    fail=$((fail + 1))
    return
  fi
  if ! grep -q "exempt=${want}" "$log_file"; then
    printf 'FAIL %s: stdout does not report exempt=%s\n' "$label" "$want"
    sed 's/^/      /' "$log_file"
    fail=$((fail + 1))
    return
  fi
  printf 'PASS %s\n' "$label"
  pass=$((pass + 1))
}

RP_REF="release-please--branches--master--components--vmafx"

# The real release PR, both before and after the release-bot App exists (ADR-1151).
expect "release branch, github-actions bot" true \
  "$RP_REF" "github-actions[bot]" "Bot"
expect "release branch, release-bot App" true \
  "$RP_REF" "vmafx-release-bot[bot]" "Bot"

# `user.type` missing from the payload: the `[bot]` login suffix still
# identifies the author.
expect "release branch, bot login without user.type" true \
  "$RP_REF" "github-actions[bot]" ""

# Branch name alone without verified diff must never disarm a required gate.
expect "release-shaped branch, human author without diff" false \
  "$RP_REF" "lusoris" "User"
expect "release-shaped branch, no author info" false \
  "$RP_REF" "" ""

# Ordinary PRs, human and bot alike, keep every gate armed.
expect "ordinary branch, human author" false \
  "fix/release-please-setup" "lusoris" "User"
expect "ordinary branch, renovate bot" false \
  "renovate/anyio-4.x" "renovate[bot]" "Bot"
expect "branch merely containing the prefix" false \
  "chore/release-please--notes" "lusoris" "User"

# Non-pull_request events hand the workflow an empty head ref.
expect "empty head ref" false "" "" ""

# PAT fallback release PRs (ADR-1388):
DIFF_VALID="$TMPDIR_TESTS/diff_valid.txt"
cat <<'EOF' >"$DIFF_VALID"
.release-please-manifest.json
core/meson.build
mcp-server/vmaf-mcp/pyproject.toml
CHANGELOG.md
EOF

DIFF_CUT="$TMPDIR_TESTS/diff_cut.txt"
cat <<'EOF' >"$DIFF_CUT"
CHANGELOG.md
changelog.d/releases/1.0.0-rc.2.json
docs/changelog-archive/1.0.0-rc.1.md
release-please-config.json
EOF

# The cut's `make docs-render` also puts pending state fragments into the ledger
# and deletes them (ADR-3668). The guide beside them is not part of a render.
DIFF_STATE="$TMPDIR_TESTS/diff_state.txt"
cat <<'EOF' >"$DIFF_STATE"
CHANGELOG.md
docs/state.d/some-bug.md
docs/state.md
EOF

DIFF_STATE_ONLY="$TMPDIR_TESTS/diff_state_only.txt"
cat <<'EOF' >"$DIFF_STATE_ONLY"
CHANGELOG.md
docs/state.d/some-bug.md
EOF

# The merge queue replays a ledger only when a rendered file changed with it, so
# without CHANGELOG.md a deleted fragment could be missing from the ledger unseen.
DIFF_STATE_UNREPLAYED="$TMPDIR_TESTS/diff_state_unreplayed.txt"
cat <<'EOF' >"$DIFF_STATE_UNREPLAYED"
core/meson.build
docs/state.d/some-bug.md
docs/state.md
EOF

DIFF_LEDGER_ONLY="$TMPDIR_TESTS/diff_ledger_only.txt"
cat <<'EOF' >"$DIFF_LEDGER_ONLY"
core/meson.build
docs/state.md
EOF

DIFF_GUIDE="$TMPDIR_TESTS/diff_guide.txt"
cat <<'EOF' >"$DIFF_GUIDE"
CHANGELOG.md
docs/state.d/_README.md
EOF

DIFF_DIRTY="$TMPDIR_TESTS/diff_dirty.txt"
cat <<'EOF' >"$DIFF_DIRTY"
.release-please-manifest.json
core/src/feature/vif.c
EOF

DIFF_EMPTY="$TMPDIR_TESTS/diff_empty.txt"
: >"$DIFF_EMPTY"

expect "release branch, PAT author with valid release diff" true \
  "$RP_REF" "lusoris" "User" "$DIFF_VALID"
expect "release branch, PAT author with changelog cut diff" true \
  "$RP_REF" "lusoris" "User" "$DIFF_CUT"
expect "release branch, PAT author with rendered state fragments" true \
  "$RP_REF" "lusoris" "User" "$DIFF_STATE"
expect "release branch, PAT author with a state fragment and no ledger" false \
  "$RP_REF" "lusoris" "User" "$DIFF_STATE_ONLY"
expect "release branch, PAT author with a state change the queue does not replay" false \
  "$RP_REF" "lusoris" "User" "$DIFF_STATE_UNREPLAYED"
expect "release branch, PAT author with a ledger edit the queue does not replay" false \
  "$RP_REF" "lusoris" "User" "$DIFF_LEDGER_ONLY"
expect "release branch, PAT author editing the state fragment guide" false \
  "$RP_REF" "lusoris" "User" "$DIFF_GUIDE"
expect "release branch, PAT author with dirty non-release diff" false \
  "$RP_REF" "lusoris" "User" "$DIFF_DIRTY"
expect "release branch, PAT author with empty diff" false \
  "$RP_REF" "lusoris" "User" "$DIFF_EMPTY"
expect "release branch, non-PAT stranger with valid release diff" false \
  "$RP_REF" "attacker" "User" "$DIFF_VALID"
expect "ordinary branch, PAT author with valid release diff" false \
  "fix/release-please-setup" "lusoris" "User" "$DIFF_VALID"
expect "release branch, custom PAT user with valid release diff" true \
  "$RP_REF" "custom-bot" "User" "$DIFF_VALID" "custom-bot"

# Without DIFF_FILE the gate asks Git for the paths. A fragment that is moved to
# an allowed path must still count as gone from docs/state.d/.
#
# moved_fragment <label> <want-exempt> <scratch name> [ledger row]
moved_fragment() {
  local label="$1" want="$2" repo="$TMPDIR_TESTS/$3" row="${4:-}"
  local out_file="$TMPDIR_TESTS/out" base head source
  git init -q "$repo"
  mkdir -p "$repo/docs/state.d" "$repo/docs/changelog-archive"
  printf 'ledger\n' >"$repo/docs/state.md"
  printf 'a pending row\nand its second line\n' >"$repo/docs/state.d/some-bug.md"
  git -C "$repo" add -A
  git -C "$repo" commit -q -m base
  base="$(git -C "$repo" rev-parse HEAD)"
  git -C "$repo" update-ref refs/remotes/origin/master "$base"
  mv "$repo/docs/state.d/some-bug.md" "$repo/docs/changelog-archive/some-bug.md"
  [[ -z "$row" ]] || printf '%s\n' "$row" >>"$repo/docs/state.md"
  printf 'cut\n' >"$repo/CHANGELOG.md"
  git -C "$repo" add -A
  git -C "$repo" commit -q -m cut
  head="$(git -C "$repo" rev-parse HEAD)"
  for source in event checkout; do
    [[ "$source" == event ]] || base="" head=""
    : >"$out_file"
    if (
      cd "$repo" &&
        BASE_SHA="$base" HEAD_SHA="$head" DIFF_FILE="" HEAD_REF="$RP_REF" \
          PR_AUTHOR=lusoris PR_AUTHOR_TYPE=User RELEASE_BOT_PAT_USER=lusoris \
          GITHUB_OUTPUT="$out_file" bash "$GATE"
    ) >"$TMPDIR_TESTS/log" 2>&1 && grep -qx "exempt=${want}" "$out_file"; then
      printf 'PASS %s (%s)\n' "$label" "$source"
      pass=$((pass + 1))
    else
      printf 'FAIL %s (%s): want exempt=%s\n' "$label" "$source" "$want"
      sed 's/^/      /' "$TMPDIR_TESTS/log"
      fail=$((fail + 1))
    fi
  done
}
moved_fragment "release PR moves a state fragment, ledger untouched" false moved
moved_fragment "release PR moves a state fragment, ledger rendered" true rendered "a pending row"

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[[ $fail -eq 0 ]]
