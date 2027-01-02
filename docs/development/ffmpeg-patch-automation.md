# FFmpeg patch automation

The FFmpeg integration follows stable upstream release tags. The root
`build-config.env` owns `FFMPEG_REMOTE`, `FFMPEG_TAG` and `FFMPEG_COMMIT`
(the commit the tag names); the patch tooling reads all three from that
file. Container ARG defaults are generated mirrors, and publication uses
those defaults without a separate release override.
Development branches, snapshots and prerelease tags are outside this channel.

A change to a libvmaf public surface that affects the integration updates the
patch series in the same pull request (hard rule 11 in
[agent-hard-rules.md](agent-hard-rules.md)). The commands below are how to
check and refresh it.

## Shared FFmpeg fix series

Fixes to FFmpeg itself are not kept in `ffmpeg-patches/`. They live in
[vidiko/ffmpeg-patches](https://github.com/vidiko/ffmpeg-patches), which
publishes a signed release tarball per FFmpeg base, and every VMAFx FFmpeg
build applies that series first and `ffmpeg-patches/series.txt` second
([ADR-3143](../adr/3143-ffmpeg-shared-fix-series.md)). `build-config.env`
pins it:

| Key | Meaning |
| --- | --- |
| `FFMPEG_FIX_SERIES_REPO` | URL of the repository that publishes the series |
| `FFMPEG_FIX_SERIES_TAG` | the release tag |
| `FFMPEG_FIX_SERIES_SHA256` | sha256 of `ffmpeg-patches-<tag>.tar.gz` |

`scripts/ci/ffmpeg-shared-series.sh` is the only code that fetches and applies
it. The patch-stack replay below, `ffmpeg-patches/test/build-and-run.sh`, the
hosted FFmpeg jobs and the five container builds all call it:

```bash
# Apply to a checkout of FFMPEG_TAG (commits each patch with git am --3way):
scripts/ci/ffmpeg-shared-series.sh apply /path/to/ffmpeg
# Apply to an unpacked release archive that is not a Git checkout:
scripts/ci/ffmpeg-shared-series.sh apply --method apply /path/to/FFmpeg-n9.1
# Only download, verify and unpack into a new directory:
scripts/ci/ffmpeg-shared-series.sh fetch /tmp/ffmpeg-fix-series
```

The script stops, without applying anything, when:

- the tarball's sha256 is not the pinned one;
- the tarball's `base.env` names another FFmpeg tag or commit than
  `FFMPEG_TAG` / `FFMPEG_COMMIT`;
- a member of the tarball would be written outside its directory;
- `FFMPEG_FIX_SERIES_VERIFY=cosign` is set and cosign is missing, or cosign
  refuses the release's signed `SHA256SUMS`.

A failed github.com release download is fetched again with `gh release download`
through the forge API (needs `gh` and `GH_TOKEN` or a gh login). The output names
the address that failed and the path that ran, while the sha256, `SHA256SUMS` and
signature checks apply unchanged. `FFMPEG_FIX_SERIES_DOWNLOAD_SECONDS` ($S$,
default 120) bounds each direct download attempt and each forge API fallback
attempt through the deadline helper. One script run makes at most $N = 3$
download calls (tarball, `SHA256SUMS` and `SHA256SUMS.sigstore.json`), so the
worst-case download time is $N \times 2 \times S = 6 \times S$ (720 s at the
default $S = 120$). `scripts/ci/ffmpeg_patch_stack.py` gives the script
`max(600, N * 2 * S + 120)` seconds, so 840 s when $S$ is unset.

Whatever the verify mode, the script also downloads the release's `SHA256SUMS`,
prints the tarball's sha256 next to the line it lists and refuses a difference
(`FFMPEG_FIX_SERIES_SUMS_URL` names another location; a `FFMPEG_FIX_SERIES_URL`
override skips this unless it is set).

With the default `FFMPEG_FIX_SERIES_VERIFY=auto` the signature is checked when
cosign is installed; the script's one-line summary says whether it was. The
`FFmpeg Patch Stack` gate installs cosign and requires it.
`FFMPEG_FIX_SERIES_SUMS_SIGSTORE_URL` names the signature bundle when a mirror
serves `SHA256SUMS` and its bundle together; the cosign identity still names
the release repository and tag. The verified tarball
is cached under `<cache root>/vmafx/ffmpeg-fix-series/` and unpacked afresh on
every run; the container builds cache nothing (`FFMPEG_FIX_SERIES_CACHE=none`).

The `v0.8.0` release targets FFmpeg `n9.1`. Its `series.txt` lists 46
patches in application order. The four local patches start at `0001` again
after this series finishes.

| Shared patch | Area | Change |
| --- | --- | --- |
| 0001 | Vulkan barriers | Keep frames in their queue family on devices with a single family. |
| 0002 | GCC 14 and 16 | Fix compiler diagnostics and handle errors across codecs, filters and formats. |
| 0003 | `hevc_nvenc` | Drop SEI payloads that would take the picture total above 512 bytes and warn on the first drop. |
| 0004 | VAAPI | Accept `GR1616` chroma when importing P010 or P012 frames through DRM. |
| 0005 | Vulkan interop | Include the image format list in the external-memory query for DRM modifier tiling. |
| 0006 | Vulkan interop | Wait on the CPU before mapping a RADV frame to DRM. |
| 0007 | Vulkan interop | Import a frame again when the CUDA context changes. |
| 0008 | QSV decoding | Discard the correct frames for MP4 edit lists. |
| 0009–0010 | Dolby Vision | Add the `dovi_reshape` helper and filter. |
| 0011–0014, 0017–0021 | Tone mapping | Add `bt2408_hable` for software, OpenCL, VAAPI and Vulkan, preserve signal metadata and detect peaks in software and Vulkan. |
| 0015–0016 | OpenCL filters | Release each OpenCL object once when a filter fails to initialise (two FFmpeg master fixes). |
| 0022 | Dolby Vision | Add profile 8.1 RPU output to `dovi_reshape`. |
| 0023–0026 | Denoising | Add `hqdn3d` filters for Vulkan, CUDA, OpenCL and VideoToolbox. |
| 0027–0028 | Scaling | Allow same-colour YUV repacking and negotiate IPT-C2 in `scale`. |
| 0029–0034 | HDR | Share HDR10 output properties, reshape Dolby Vision profile 5 in OpenCL, use level 1 peaks in OpenCL and VAAPI and detect peaks on the GPU in OpenCL. Rebuild `tonemap_opencl` when colour properties or Dolby Vision mode change mid-stream. |
| 0035 | GCC 15.2 | Include `intmath.h` before public headers in `tests/checkasm/snowdsp.c`. |
| 0036 | GCC 15.2 | Tell the compiler that predicted film grain has at most 14 luma points in `aom_film_grain.c`. |
| 0037 | GCC 15.2 | Bound the reference corner extension in `vvc/intra_template.c`. |
| 0038 | GCC 15.2 | Clear the subframe flags as an array in `wmalosslessdec.c`. |
| 0039 | `vf_libvmaf` | Accept more planar pixel formats for CUDA frames. |
| 0040 | `vf_libvmaf` | Copy all planes of a CUDA frame. |
| 0041 | `vf_libvmaf` | Pop the CUDA context when a plane copy fails. |
| 0042 | Encoders | Add `-qpfile` for libx264, libsvtav1 and libaom. Older libaom versions build and encode, but `-qpfile` requires 3.13.0 or newer. |
| 0043 | Loopback decoding | Allow hardware acceleration options before `-dec`. |
| 0044 | `hqdn3d_vulkan` tests | Check the 12-bit output range and require `EINVAL` when the filter refuses a frame. |
| 0045 | Vulkan interop | Build with Vulkan-Headers 1.4.370. |
| 0046 | Vulkan execution | Release the resources allocated before pool creation failed. |

Send fixes to FFmpeg itself to the shared repository. When updating the
series, update the three release pins together and replace
`scripts/ci/testdata/ffmpeg-fix-series-release-cert.pem` with the public
leaf certificate for the new release's signed `SHA256SUMS`. The test
`scripts/ci/test_ffmpeg_series_pin.py` uses OpenSSL to compare its URI with the
identity passed to cosign. Run the refresh and check below.

## Check a change locally

```bash
python3 scripts/ci/ffmpeg_patch_stack.py --check \
  --output-dir .workingdir/cache/ffmpeg-patch-stack/manual-check
```

The check fetches the configured release, applies the shared fix series and
replays the complete patch series in order. It fails on a replay conflict or
when patches need a canonical refresh.
It leaves the tracked patch files and release setting unchanged. Inspect the
command output and the diagnostics under the selected output directory when it
fails.

### The local hook

The `ffmpeg-patches-apply-check` hook runs `--refresh` against the configured
release at both pre-commit and pre-push. It regenerates canonical patches after
a successful replay. The hook framework stops the commit or push if tracked
files changed, so review and stage those changes before retrying.

The hook runs when a change touches one of these inputs:

- the patch directory and the patch workflow;
- the CI helpers under `scripts/ci/`;
- the shared build configuration (`build-config.env`);
- public headers under `core/include/`;
- Meson build and options files.

An ordinary documentation edit does not select the hook. Install the hooks
with `make install-hooks`; see
[Automated rule enforcement](automated-rule-enforcement.md) for what the
installed hooks do.

## The local FFmpeg source cache

The tool does not download FFmpeg on every run. It keeps one bare Git
repository per remote and stores each fetched release commit in it under the
tag's name, so the hook at every commit and push reads the commit from disk.

- **Location:** `$XDG_CACHE_HOME/vmafx/ffmpeg-patch-stack/<remote hash>/source.git`.
  Without `XDG_CACHE_HOME` it is `~/.cache/...`, on macOS
  `~/Library/Caches/...` and on Windows `%LOCALAPPDATA%\...`.
  `--cache-dir <dir>` selects another root.
- **What is verified:** the commit of the configured tag must equal
  `FFMPEG_COMMIT`. A cache entry or a network fetch that names another commit
  fails with both commits in the message; the wrong commit is never stored or
  used. After a deliberate pin bump the first run fetches the new tag, and the
  old entry stays unused.
- **Which path ran:** the command output and `receipt.json` (`source`,
  `target_source`, `cache`) say `cache hit`, `fetched into cache` or, for a
  newer release found by `--latest`, `fetched (unpinned)`. A newer release has
  no pin yet: it is always fetched, and `--refresh --latest` writes its commit
  to `FFMPEG_COMMIT` together with the tag.
- **Concurrency:** writers hold a lock file next to the repository (waiting at
  most ten minutes), and a ref moves only after its commit was fetched and
  verified, so parallel hooks share one entry.
- **Self-repair:** an empty or corrupt cache directory, or a ref whose objects
  are gone, is dropped and fetched again. A missing cache directory is expected
  on first use. Any other removal failure stops the run with the error.
  Before deleting anything, cache removal refuses trees with more than 65,536
  entries and roots that are symlinks or junctions.
  The read-only retry runs only on Windows and assumes the tool created and
  owns the cache tree and that no other process is writing to it.
  If the walk reports an error, `remove_tree` raises the first unrecovered
  error received by the `onexc` hook, preserving that error's filename.
  If the walk reports no error but the root remains, `remove_tree` raises
  `ENOTEMPTY` with the root as its filename.
  A cached commit that differs from the pin is not repaired silently; delete
  the directory below to discard it.

To clear the cache, remove `<cache root>/vmafx/ffmpeg-patch-stack/`.

## Refresh the configured release

```bash
python3 scripts/ci/ffmpeg_patch_stack.py --refresh \
  --output-dir .workingdir/cache/ffmpeg-patch-stack/manual-refresh
```

The refresh regenerates the series only after every patch replays successfully.
Review the resulting diff and diagnostics, then run the check again before
committing. A conflict requires a code change and another complete replay; a
failed refresh is not a valid replacement series.

On failure, `receipt.json` records `status: failed` and the first error in
`error`. If removing the temporary checkout also fails, the receipt records
that failure in `cleanup_error` and the command prints it on a separate line.
The receipt holds `status`, `error` and `cleanup_error` only when writing it
succeeds. If the write fails, the command still reports the original error,
with a `Could not write failure receipt: {receipt_error}` note, and
`receipt.json` may be missing or left from an earlier write. If cleanup is the
first failure, it appears in `error` and the command exits nonzero. Replay Git
commands disable automatic maintenance and garbage collection so a detached Git
process cannot race checkout removal.

If a filesystem failure or a second interruption also prevents rollback, the
tool preserves adjacent `.ffmpeg-refresh-<filename>-original-*` backups for
recovery. Keep these until the original files have been restored. The failure
receipt identifies failed replacements when recovery can finish reporting.

## Continuous checks and release discovery

The **FFmpeg Patch Stack** check registers on every ready pull request to
`master` and every push to `master`. Two workflow jobs split the work:

| Trigger | What runs | Which release |
| --- | --- | --- |
| Pull request, push to `master`, manual dispatch | Contract tests on every event; fetch and replay of the complete series when the ADR-1140 impact planner selects it | The configured release (`FFMPEG_TAG`); never discovers a newer one |
| Schedule, 05:43 UTC daily (**FFmpeg Release Refresh** job) | `--refresh --latest`, see below | The newest stable upstream release |

The impact planner selects the expensive fetch and replay for core, patch,
workflow or CI-authority changes. Unknown inputs take the full validation
path. Documentation-only edits finish after the contracts without fetching
FFmpeg.

The broad CI pre-commit job skips the `ffmpeg-patches-apply-check` hook
because the independent required check owns its replay and impact routing.
Local pre-commit and pre-push runs keep it enabled.

### Scheduled release discovery

The scheduled updater owns upstream discovery. Renovate no longer opens
separate FFmpeg pin-only updates that omit the series rebase. The job runs:

```bash
python3 scripts/ci/ffmpeg_patch_stack.py --refresh --latest \
  --output-dir "$RUNNER_TEMP/ffmpeg-patch-refresh"
```

`--latest` is accepted only with `--refresh`. It discovers the highest stable
`nX.Y` or `nX.Y.Z` upstream release tag and replays the complete series onto
it. Development, RC and snapshot refs are excluded.

The pinned shared fix series targets one FFmpeg release. When a newer release
exists, the refresh reports the new tag and the base of the pinned series
(currently `v0.8.0` targets `n9.1`). It leaves the tree unchanged and
keeps the rebased candidate patches under `<output-dir>/patches`. Move
`FFMPEG_FIX_SERIES_TAG` and `FFMPEG_FIX_SERIES_SHA256` to a series release for
the new FFmpeg together with `FFMPEG_TAG` and `FFMPEG_COMMIT`, then run
`--refresh`.

The job uploads a `ffmpeg-patch-refresh-<run-id>-<attempt>` artifact, retained
for 14 days, containing:

- the tool's diagnostics;
- the command log;
- `source-revision.txt`;
- `worktree-status.txt`;
- `proposed-refresh.patch`.

The diff includes tracked generated configuration mirrors as well as the patch
series. Review it against the recorded source revision before applying it to
an isolated branch and running the configured-release check.

A replay conflict leaves the scheduled job failed and retains its diagnostics.
The workflow has read-only repository permissions and creates no pull request,
merge or release tag. The scheduled result is a proposal for maintainer
review.

## Test the automation contract

```bash
python3 -m unittest discover -s scripts/ci -p 'test_ffmpeg_patch*.py' -v
```

These tests cover replay behavior, hook triggers, PR-versus-schedule separation,
impact routing and propagation of command failures through diagnostic capture.
