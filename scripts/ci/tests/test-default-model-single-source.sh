#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

# Regression test for scripts/ci/check-default-model-single-source.sh.
#
# A gate that only ever passes proves nothing. This exercises both directions:
# the clean tree passes, and each way of breaking the single-source rule is
# actually caught. Cases share one isolated scratch repository and start at
# the same clean commit. The caller's working tree is never modified.
set -euo pipefail

# Drop the git hook environment and the fixture identity (see the helper).
# shellcheck source=/dev/null
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/../../lib/clean-git-env.sh"
export LC_ALL=C

repo_root=$(git rev-parse --show-toplevel)
gate=scripts/ci/check-default-model-single-source.sh
fails=0

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Snapshot the tracked tree once, including local edits. Refuse an incomplete
# snapshot instead of testing HEAD when the caller has pending changes.
d="$work/repo"
mkdir "$d"
git -C "$repo_root" archive --format=tar HEAD | tar -x -C "$d"
git -C "$repo_root" diff HEAD --binary >"$work/wip.patch"
git -C "$d" init -q
if [ -s "$work/wip.patch" ]; then
  git -C "$d" apply "$work/wip.patch"
fi
git -C "$d" add -A -f
git -C "$d" commit -qm scratch
baseline=$(git -C "$d" rev-parse HEAD)

expect() { # $1=label $2=expected-exit $3=dir
  local out residue rc=0
  out=$(cd "$3" && bash "$gate" 2>&1) || rc=$?
  if [ "$rc" -eq "$2" ]; then
    printf 'PASS: %s (exit %d)\n' "$1" "$rc"
  else
    printf 'FAIL: %s — expected exit %d, got %d\n' "$1" "$2" "$rc"
    printf '%s\n' "$out" | sed 's/^/      /'
    fails=$((fails + 1))
  fi
  # Every mutation is committed. Switch back to the snapshot, rewriting
  # only changed paths. Refuse leftover edits or files before the next case.
  git -C "$3" switch -q --detach "$baseline"
  residue=$(git -C "$3" status --porcelain --untracked-files=all --ignored)
  if [ -n "$residue" ]; then
    printf 'FAIL: %s left files in the scratch repository\n%s\n' "$1" "$residue" >&2
    exit 1
  fi
}

# A failed scan must not look like a clean tree. Keep the stub outside
# the scratch repository and forward all other Git commands unchanged.
mkdir "$work/bin"
export REAL_GIT
REAL_GIT=$(command -v git)
cat >"$work/bin/git" <<'STUB'
#!/usr/bin/env bash
if [ "$1" = "$FAILED_SCAN" ]; then
  exit 128
fi
exec "$REAL_GIT" "$@"
STUB
chmod +x "$work/bin/git"
for scan in ls-files grep; do
  PATH="$work/bin:$PATH" FAILED_SCAN="$scan" expect "git $scan failure propagates" 128 "$d"
done

# 1. the tree as it stands must pass
expect "clean tree passes" 0 "$d"

# 2. a Go mirror that disagrees with the C header must fail
sed -i 's/^const DefaultVersion = ".*"$/const DefaultVersion = "vmaf_v0.6.1"/' \
  "$d/pkg/model/default.go"
git -C "$d" commit -aqm drift >/dev/null 2>&1
expect "drifted Go mirror is caught" 1 "$d"

# 3. a Python mirror that disagrees must fail
sed -i 's/^DEFAULT_MODEL = ".*"$/DEFAULT_MODEL = "vmaf_4k_v0.6.1"/' \
  "$d/tools/vmaf-tune/src/vmaftune/defaultmodel.py"
git -C "$d" commit -aqm drift >/dev/null 2>&1
expect "drifted Python mirror is caught" 1 "$d"

# 3b. the vmaf-mcp mirror is checked like the others
sed -i 's/^DEFAULT_MODEL = ".*"$/DEFAULT_MODEL = "vmaf_v0.6.1"/' \
  "$d/mcp-server/vmaf-mcp/src/vmaf_mcp/defaultmodel.py"
git -C "$d" commit -aqm drift >/dev/null 2>&1
expect "drifted vmaf-mcp mirror is caught" 1 "$d"

# 3c. the model argument spelled "version=<name>" is a literal default too.
# These four forms shipped in the MCP servers with the pre-v1 model after the
# library default had moved, and the gate read none of them.
printf '\nfunc reintroducedArgDefault(args map[string]any) string {\n\treturn strArg(args, "model", "version=vmaf_v0.6.1")\n}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm strarg >/dev/null 2>&1
expect "Go strArg --model fallback is caught" 1 "$d"

printf '\nvar reintroducedSchema = map[string]any{"model": map[string]any{"type": "string", "default": "version=vmaf_v0.6.1"}}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm schemadefault >/dev/null 2>&1
expect "schema default naming another model is caught" 1 "$d"

printf '\n\nclass _Reintroduced:\n    model: str = "version=vmaf_v0.6.1"\n' \
  >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
git -C "$d" commit -aqm pyannotation >/dev/null 2>&1
expect "python annotated --model default is caught" 1 "$d"

printf '\n\ndef _reintroduced(body):\n    return body.get("model", "version=vmaf_v0.6.1")\n' \
  >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
git -C "$d" commit -aqm pyget >/dev/null 2>&1
expect "python .get --model fallback is caught" 1 "$d"

# 4. a newly reintroduced hardcoded default must fail
printf '\nfunc reintroducedDefault() string {\n\tif true {\n\t\treturn "vmaf_v0.6.1"\n\t}\n\treturn ""\n}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm hardcode >/dev/null 2>&1
expect "new hardcoded default is caught" 1 "$d"

# 4b. a hardcoded default in ai/scripts/ must fail (verifying ai/ is no longer exempt)
printf '\ndef _reintroduced_ai_default():\n    return "vmaf_v0.6.1"\n' \
  >>"$d/ai/scripts/extract_full_features.py"
git -C "$d" commit -aqm aihardcode >/dev/null 2>&1
expect "ai script hardcoded default is caught" 1 "$d"

# 5. a deliberate pin carrying the marker must NOT fail
printf '\nfunc specMandatedModel() string {\n\treturn "vmaf_v0.6.1" // vmaf-model-pin: test fixture\n}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm pinned >/dev/null 2>&1
expect "marked deliberate pin is allowed" 0 "$d"

# 5b. the fallback spellings an adversarial review found the first regex missing.
# Each of these is a real way to substitute a literal default, and each was
# invisible to the gate before 2026-09-03; cli.py:122 actually shipped one.
for spelling in \
  'model = getattr(args, "m", "vmaf_v0.6.1")' \
  'model = opts.get("model", "vmaf_v0.6.1")' \
  'model = chosen or "vmaf_v0.6.1"'; do
  printf '\n\ndef _reintroduced_default(args, opts, chosen):\n    %s\n    return model\n' \
    "$spelling" >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
  git -C "$d" commit -aqm form >/dev/null 2>&1
  expect "python fallback form is caught: ${spelling}" 1 "$d"
done

printf '\nfunc reintroducedFlagDefault(cmd *cobra.Command, s *string) {\n\tcmd.Flags().StringVar(s, "vmaf-model", "vmaf_v0.6.1", "model")\n}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm goflag >/dev/null 2>&1
expect "Go flag-registration default is caught" 1 "$d"

# 5c. a doc-comment naming the current default is NOT a hardcoded fallback and
# must not fail the gate, or the gate becomes unusable and gets switched off.
printf '\n// ResolveExample turns a name (e.g. "vmaf_v0.6.1") into a path.\n// Callers may pass "vmaf" or "vmaf_v0.6.1" interchangeably.\nfunc ResolveExample() {}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm comment >/dev/null 2>&1
expect "doc-comment naming the default is allowed" 0 "$d"

# 5d. forms an ANCHORED comment filter must still catch. An earlier unanchored
# filter treated any line with a '*' or ';' before the literal as a comment,
# which silently blinded the gate to `const char *model = "vmaf_v0.6.1";` — the
# single most idiomatic C spelling of a hardcoded default.
printf '\nconst char *reintroduced_default(void)\n{\n    const char *model = "vmaf_v0.6.1";\n    return model;\n}\n' \
  >>"$d/core/tools/vmaf_vpl.c"
git -C "$d" commit -aqm cptr >/dev/null 2>&1
expect "C pointer declaration default is caught (not read as a comment)" 1 "$d"

printf '\ndef _two_statements(x):\n    y = 1; model = "vmaf_v0.6.1"\n    return y, model\n' \
  >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
git -C "$d" commit -aqm semi >/dev/null 2>&1
expect "default after a semicolon is caught (not read as a comment)" 1 "$d"

printf '\ndef _ternary(chosen):\n    return chosen if chosen else "vmaf_v0.6.1"\n' \
  >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
git -C "$d" commit -aqm ternary >/dev/null 2>&1
expect "python ternary fallback is caught" 1 "$d"

printf '\nimport os\n\n\ndef _from_env():\n    return os.getenv("VMAF_MODEL", "vmaf_v0.6.1")\n' \
  >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
git -C "$d" commit -aqm getenv >/dev/null 2>&1
expect "os.getenv fallback is caught" 1 "$d"

# 5e. code that a comment heuristic used to swallow. There is no such heuristic
# any more; these pin that it stays gone.
printf '\nvoid reintroduced_deref(const char **dest)\n{\n    *dest = "vmaf_v0.6.1";\n}\n' \
  >>"$d/core/tools/vmaf_vpl.c"
git -C "$d" commit -aqm deref >/dev/null 2>&1
expect "pointer-dereference assignment is caught" 1 "$d"

printf '\n#define REINTRODUCED_FALLBACK(x) ((x) ? (x) : "vmaf_v0.6.1")\n' \
  >>"$d/core/tools/vmaf_vpl.c"
git -C "$d" commit -aqm macro >/dev/null 2>&1
expect "preprocessor-macro fallback is caught" 1 "$d"

# 5f. the further idioms a third review named.
for spelling in \
  'model = kwargs.pop("model", "vmaf_v0.6.1")' \
  'model = opts.setdefault("model", "vmaf_v0.6.1")' \
  "model = chosen or 'vmaf_v0.6.1'"; do
  printf '\n\ndef _more_forms(kwargs, opts, chosen):\n    %s\n    return model\n' \
    "$spelling" >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
  git -C "$d" commit -aqm idiom >/dev/null 2>&1
  expect "fallback idiom is caught: ${spelling}" 1 "$d"
done

printf '\nchar *reintroduced_strdup(void)\n{\n    return strdup("vmaf_v0.6.1");\n}\n' \
  >>"$d/core/tools/vmaf_vpl.c"
git -C "$d" commit -aqm strdup >/dev/null 2>&1
expect "C strdup fallback is caught" 1 "$d"

# 5g. prose must still be allowed, including a Python docstring, which no
# comment heuristic could have handled.
printf '\n\ndef _documented():\n    """Return a name.\n\n    Callers usually pass "vmaf_v0.6.1" or "vmaf_4k_v0.6.1".\n    """\n    return None\n' \
  >>"$d/tools/vmaf-tune/src/vmaftune/score.py"
printf '\n// ResolveThing maps a name (e.g. "vmaf_v0.6.1") to a path.\nfunc ResolveThing() {}\n' \
  >>"$d/pkg/fast/pipeline.go"
git -C "$d" commit -aqm prose >/dev/null 2>&1
expect "docstring and doc-comment prose are allowed" 0 "$d"

# 6. removing the authoritative macro must fail loudly, not silently pass
sed -i '/^#define VMAF_DEFAULT_MODEL_VERSION /d' "$d/core/include/libvmaf/model.h"
git -C "$d" commit -aqm nomacro >/dev/null 2>&1
expect "missing authoritative macro is caught" 1 "$d"

# 7. an API contract that documents another default model must fail; the
# proto, OpenAPI and server-page forms are each checked. The OpenAPI phrase
# wraps across lines, as YAML descriptions do.
printf '\n// Optional model name. Defaults to vmaf_v0.6.1.\n' >>"$d/proto/vmafx/v1/vmafx.proto"
git -C "$d" commit -aqm protodoc >/dev/null 2>&1
expect "proto documenting another default is caught" 1 "$d"

printf '\n// Optional model name. Defaults to vmaf_v0.6.1.\n' >>"$d/proto/vmafx/controller/v1/controller.proto"
git -C "$d" commit -aqm controllerprotodoc >/dev/null 2>&1
expect "controller proto documenting another default is caught" 1 "$d"

printf '\n# Optional model name. Defaults to vmaf_v0.6.1.\n' >>"$d/api/vmafx-platform.toml"
git -C "$d" commit -aqm platformdoc >/dev/null 2>&1
expect "platform definition documenting another default is caught" 1 "$d"

# shellcheck disable=SC2016 # the backticks are planted Markdown, not an expansion
printf '\nx-planted:\n  description: |\n    the server defaults to\n    `vmaf_4k_v0.6.1` when omitted.\n' \
  >>"$d/api/openapi/vmafx-server-v1.yaml"
git -C "$d" commit -aqm openapidoc >/dev/null 2>&1
expect "OpenAPI documenting another default (wrapped) is caught" 1 "$d"

# shellcheck disable=SC2016 # the backticks are planted Markdown, not an expansion
printf '\n| `model` | string | No | Model name (default: `vmaf_v0.6.1`) |\n' \
  >>"$d/docs/server/rest.md"
git -C "$d" commit -aqm serverdoc >/dev/null 2>&1
expect "server page documenting another default is caught" 1 "$d"

if [ "$fails" -ne 0 ]; then
  printf '\n%d case(s) failed\n' "$fails"
  exit 1
fi
printf '\nall cases passed\n'
