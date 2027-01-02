# ADR-3561: Install CI ONNX Runtime from pinned NuGet packages

- **Status**: Accepted
- **Date**: 2026-11-18
- **Deciders**: VMAFx maintainers
- **Tags**: `ci`, `ai`, `supply-chain`

## Context

On 2026-11-18 the GitHub release source for the Linux ONNX Runtime
archives returned 404. The CPU and GPU coverage CI jobs need the C API,
shared libraries, and pkg-config metadata to exercise DNN builds.

## Decision

Use the `microsoft.ml.onnxruntime` (CPU) and
`microsoft.ml.onnxruntime.gpu.linux` (GPU; `microsoft.ml.onnxruntime.gpu`
is a meta package without libraries) NuGet packages, pinned per package by
source address pattern, header directory, library allow-list, and per
version size and SHA-256 in `scripts/ci/ort-nuget-pins.json`.

`scripts/ci/ort_nuget_install.py` selects `--package cpu|gpu`, checks the
package before extracting allow-listed files, and fails closed when the
source is gone or a pin does not match. With `--cache-dir`, a cached
package is reused only after passing the same size and SHA-256 check; a
mismatching cached file is deleted and fetched again once.

## Alternatives considered

| Option | Benefit | Reason not chosen |
| --- | --- | --- |
| Mirror | Decouples availability | Adds a service and a provenance chain |
| PyPI wheel | Available to Python jobs | Does not provide the same C SDK layout |
| Distribution package | Uses system tooling | Version and availability vary by runner |
| Wait | No source migration | Leaves affected CI jobs failing |

## Raising the version

Print the size and SHA-256 pin entry for a new version without writing
files or modifying `scripts/ci/ort-nuget-pins.json`:

```bash
python3 scripts/ci/ort_nuget_install.py --package cpu --print-pin 1.30.0
python3 scripts/ci/ort_nuget_install.py --package gpu --print-pin 1.30.0
```

Replace `1.30.0` with the version to measure.

## Consequences

- The installer includes both upstream licence notices under its prefix.
- `scripts/ci/check_ort_tarball_pins.py` verifies that every workflow step
  calling the helper names a pinned `ORT_VERSION` for its package.
- The development container uses the same installer; the guard checks tracked
  container files for old sources, direct NuGet downloads, and helper version
  pins, refusing addresses split across `RUN` or `ADD` continuations with
  comments and allowing container `ort_nuget_install.py` instructions only in
  the canonical `RUN` grammar (`RUN` without flags, exec form `RUN [`, or
  heredoc `<<`; continuation-joined body split on `&&` only; refusing `;`,
  `||`, `|`, `&`, `(`, `)`, `` ` ``, `$(`, `{` or `}` outside
  `${ORT_VERSION}`, `eval`, `sh -c`, `bash -c`, `env`, and quotes enclosing
  the helper token; each helper command matching `[ORT_VERSION=<literal>]`
  followed by `python3 [/build/vmaf/]scripts/ci/ort_nuget_install.py <flags>`
  with `/build/vmaf/` permitted for `dev/Containerfile:745`, unique helper
  argument-parser flags, and `--version` in `<literal>`, `$ORT_VERSION`,
  `${ORT_VERSION}`, `"${ORT_VERSION}"`, or `"$ORT_VERSION"`; and any
  non-helper `ORT_VERSION` segment matching `[export ]ORT_VERSION=<literal>`).
- Follow-up: the `renovate.json` custom manager (`renovate.json:603-617`,
  `matchStrings` at `renovate.json:610-614` matching `ORT_SHA256`) still
  references the old GitHub release tarball source.

## References

- req (paraphrased, 2026-11-18, runtime fetch source): the maintainer asked
  for one shared helper that fetches ONNX Runtime from the NuGet package with
  a pinned version and sha256, retries, and a named error when the source is
  gone, with no silent fallback.
- [Installer](../../scripts/ci/ort_nuget_install.py),
  [pins](../../scripts/ci/ort-nuget-pins.json), and
  [guard](../../scripts/ci/check_ort_tarball_pins.py).

### Status update 2026-11-28

Workflow files checked by `scripts/ci/check_ort_tarball_pins.py` are read with
a YAML parser: step boundaries, the step `env:` mapping and the `run:` script
come from the parsed document, and a file that does not parse is refused.
Dynamic `ORT_VERSION` and NuGet package variables bind only from the step's
own `env:` key. A step whose `run:` script names an ONNX Runtime marker or
`ORT_VERSION` must use a literal block (`run: |`) or a one-line plain scalar,
must run under bash, must keep every shell line closed (after joining
backslash continuations, no open quote, backtick, `$(` or `${`, and no
heredoc), and must spell each marker as one shell word. Inside such a step a
`#` comment boundary is trusted only when the text before it on that line
holds no quote, backtick, `$` or backslash, and never on a continued line.
Container helper calls no longer accept the `[ORT_VERSION=<literal>]` prefix
listed under Consequences. Download lines and ONNX Runtime marker checks
percent-decode up to three rounds (refusing text that still changes), always
reject direct ONNX Runtime package names even alongside unrelated NuGet URLs,
and refuse NuGet paths with `.` or `..` segments or malformed static package
identifiers. Workflow files holding an ONNX Runtime marker after decoding
refuse any YAML anchor, alias, or `<<` merge key in the bounded event stream
and require each `run` scalar to start on its own `run:` key line. ONNX Runtime
workflow steps may not use flow-style step mappings or flow-style `steps`
sequences, and step binding resolution refuses any slice that does not parse to
a single step matching the enclosing step's start line.

### Status update 2026-11-29

The guard refuses workflow YAML nested deeper than 64 levels before the parser
composes it, and reports a parser recursion error as the same finding instead
of a traceback. NuGet path rules (dot segments, package identifiers) apply only
to URLs whose host, after any userinfo and before any port, is `nuget.org` or
one of its subdomains; the same text in another host's path is not a NuGet
download. The NuGet and ONNX Runtime download checks read each line with
quotes and backslashes removed, as Bash quote removal joins a word, so a quoted
or escaped character inside an address no longer hides it, in workflow and
container files alike. A one-line plain `run:` value is scanned as the YAML
parser returns it, so a YAML comment after the value is not part of the script
and an `ORT_VERSION` named in it is not a binding site; the `#` comment
boundary rule above applies to `run: |` lines. The shell of an
ONNX Runtime step is the step's `shell`, else the job's `defaults.run.shell`,
else the workflow's; the step is refused when that shell is not `bash` or when
a `defaults`, `run` or `shell` key on that path repeats.

### Status update 2026-12-30

As built for issue #3560, every `&&`-separated simple command in a container
helper `RUN` must be on a short allow list: the helper call, an `ORT_VERSION`
assignment, or `ldconfig`. Other commands, including `set -eux && ...` and
`apt-get update && ...`, are refused with a finding naming that allow list and
saying that other commands go in their own `RUN`. Sourced files (`. /vars`,
`source /vars`) and `--print-pin` are refused; the module invocation form
`scripts.ci.ort_nuget_install` is detected as a helper token in container
instructions and refused like any non-canonical shape. The helper name must be
written out literally: shell-assembled names such as `ort_nuget_"install".py`
or `ort_nuget_*.py` are not recognized. The guard reads only the tracked
`Dockerfile*` and `Containerfile*` files it discovers at the repository root
and below — other Dockerfiles such as `docker/dev/*.Dockerfile` are not read —
and a shell script that the image copies and then runs (`COPY install.sh
/install.sh`, `RUN sh /install.sh`) is not read either; the helper's own pin
and digest checks still apply at run time.
