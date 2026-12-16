<!-- markdownlint-disable MD013 MD023 MD033 MD036 MD041 -->
<!-- A centred header needs inline HTML, a banner image, indented headings and
     badge lines past 80 columns, so those five rules are off for this file.
     Same directive style as docs/adr/0000-template.md. The prose below still
     wraps at 80. -->
# VMAFx, nanocodec branch

This is a fork of [VMAFx](https://github.com/vidiko/vmafx), itself a fork of
Netflix's [libvmaf](https://github.com/Netflix/vmaf) with CUDA feature
extractors. The `nanocodec` branch is the scorer that
[nanocodec](https://github.com/cribbinsb/nanocodec) uses for its benchmark. It
scores VMAF v1 (`vmaf_v1.0.16`), MS-SSIM, PSNR and XPSNR on an NVIDIA GPU for
tens of thousands of short encodes per run.

The branch adds 47 code commits (as of 2026-12-16; `git log 1068c69..nanocodec`
lists them) to upstream VMAFx at `1068c69` (2026-11-11). They are licensed
under EUPL-1.2, like VMAFx, and new files carry "Copyright 2026 nanocodec
contributors". The changes were written by AI coding agents (mainly
Claude) and reviewed in a second agent pass. Each was checked by comparing
scores against the build before it. They have not had line-by-line human
review. The original VMAFx README follows this section.

## What the changes do

**One process for many runs.** `vmaf --serve NAME` starts a server that holds
one CUDA context, and `vmaf --via-server NAME <usual arguments>` runs a score
in it.
- **How:** the client passes its arguments, its input file descriptors and its
  working directory to the server over a Unix socket. The server scores the
  run and writes the report to the `-o` path, with relative paths resolved
  against the client's working directory; the client gets back the run's
  exit status. This removes the CUDA start-up and teardown of each run (about 0.2 s
  per run in the benchmark below).
- **Access:** the socket name is abstract, which any local user can reach, so
  each side checks the other's uid: the server serves only its own user, and
  a client talks only to its own user's server.
- **Concurrency:** the server runs a bounded number of jobs at once and holds
  back new ones while free GPU memory is low.
- **Recovery:** clients time out when the server stalls, and a newer build's
  server takes over from an older one cleanly. A run the server abandons (its
  client gone or its input stalled) writes no report. A bad argument,
  `--help` or `--version` fails that run only.
- **Memory:** a server idle for 10 s releases its reference cache, decoder
  sessions and the tool's input buffer pools. libvmaf's CUDA resource cache is
  not released: it keeps up to 1 GiB of device and 1 GiB of pinned host
  buffers for the next runs, and no unused device buffer while the card has
  under 2 GiB free. A run starts only while 1.5 GiB of the card are free; when
  every run waits for that, the server first releases what it keeps idle, so
  runs wait only for memory other processes hold.

**Scoring a bitstream without decoding it on the CPU.**
`--distorted-codec h264|hevc|av1|vp9` decodes the distorted side with NVDEC
straight into device memory. H.264 and HEVC streams are Annex B; AV1 and VP9
streams are IVF.
- **The reference** is read to the device once and kept there across runs.
- **What it saves:** neither picture is copied back to the host, and no CPU
  decoder runs.
- **Reuse:** decoder sessions, CUDA streams, events and pinned staging buffers
  are pooled per server.
- **Failures:** a buffer is reused only once its last reader is known to have
  finished; one whose state is unknown after a failure is withheld for good.

**XPSNR.** A CPU `xpsnr` feature and a CUDA `xpsnr_cuda` twin give XPSNR per
frame and plane, in the same pass as VMAF. Both compute integer per-block
sums and share one host-side scoring header, so the two agree exactly. The
`fps` option is required and selects the temporal filter. The kernel takes
about 13 µs per 720p frame.

**CUDA correctness fixes.**
- **SpEED and CAMBI tables:** these features now wait for their init-time
  table uploads. Before, frame 0's `speed_chroma` was 0 in about 10 % of runs,
  moving frame 0's VMAF v1 by up to 6.5. Frame 0 now matches libvmaf 3.2.1 on
  the CPU to six decimals. Unpatched upstream VMAFx still has this race under
  concurrency: 4 of 480 concurrent runs had a wrong frame 0, with
  `speed_chroma` off by up to 7.8 and pooled VMAF by up to 0.017.
- **MS-SSIM sums:** the per-scale term sums are added on the device in a fixed
  order, so results are deterministic. They used to be read back to the host,
  about 24 MB per 720p frame.

**CUDA kernel speed-ups.** Each is bit-identical unless noted.
- **ADM:** scale-0 work split across blocks and sized by SM count, warp-shared
  neighbours, thresholds shared per row, and no fp64 on the per-pixel path.
- **CAMBI:** chunk sizes retuned for a busy server.
- **SpEED:** the linear-algebra kernel runs at 256 threads.
- **MS-SSIM:** per-block term sums are fused into the vertical pass. The l and
  c quotients are fp32, so this one is **not bit-exact** (see below).
- **CLI:** raw `.yuv` input is read straight into the picture, saving one host
  copy per frame.

## Benchmarks

**Original against this fork, same machine and inputs** (2026-12-16; RTX 5090
otherwise idle, Ryzen 9 5950X). Each run scores VMAF v1 (`vmaf_v1.0.16_3d0h`)
plus `float_ms_ssim` on CUDA, on 120 frames of a 720p pair read as raw YUV, so
no decoding is involved. "Alone" is one run at a time; "8 at once" is 8
concurrent runs. Two interleaved rounds, the second in reverse order; the
rounds agreed within about 10 %. The script is `tools/nanocodec_ab_bench.py`.

| build | alone: s per run | alone: frames/s | 8 at once: frames/s | CPU core-s per 1,000 frames (8 at once) |
|---|---|---|---|---|
| upstream VMAFx `1068c69` | 0.58 | 206 | 275 | 24.9 |
| this fork, separate processes | 0.29 | 413 | 626 | 5.5 |
| this fork, via `--serve` | 0.09 | 1,353 | 2,105 | 2.3 |

- **Results:** pooled VMAF and MS-SSIM were identical in all three setups.
- **Separate processes:** 2.0-2.3x the original with the same command line,
  from the MS-SSIM sums on the device, the direct YUV read and the kernel
  changes below.
- **The server:** a further 3.3x, mostly from not creating and destroying a
  CUDA context per run. It helps most with many short runs like these; on long
  sequences the start-up cost matters less.
- **Overall:** about 6.5x (alone) and 7.7x (8 at once) the original's
  throughput, with under a tenth of its CPU per frame.
- **Not measured here:** bitstream input through NVDEC (`--distorted-codec`),
  which also removes the CPU decoder and the copies of both pictures; in our
  scoring it raised one server's throughput by about 15 % and cut its CPU per
  frame by about 60 %.

**With bitstream input** (same day, machine and clips): each distorted side is the
clip's first 120 frames encoded with x264 (`medium`, 1 Mbit/s, no B-frames).
The original and the fork's ordinary command line read it from ffmpeg's CPU
decoder through a pipe (ffmpeg's default threads); the fork can instead decode
it on the GPU with NVDEC (`--distorted-codec h264`). CPU time includes
ffmpeg's. Script: `tools/nanocodec_ab_bench_decode.py`.

| build and decoder | alone: s per run | alone: frames/s | 8 at once: frames/s | CPU core-s per 1,000 frames (8 at once) |
|---|---|---|---|---|
| upstream VMAFx `1068c69` + ffmpeg | 0.65 | 185 | 255 | 34.7 |
| this fork + ffmpeg, separate processes | 0.34 | 358 | 530 | 18.1 |
| this fork + ffmpeg, via `--serve` | 0.21 | 568 | 954 | 20.1 |
| this fork + NVDEC, separate processes | 0.34 | 352 | 442 | 11.0 |
| this fork + NVDEC, via `--serve` | 0.14 | 874 | 2,308 | 0.8 |

- **Results:** pooled VMAF was identical in all five setups.
- **With a CPU decoder** the decoder becomes the limit: the server gains less
  than with raw YUV (954 against 2,105 frames/s with 8 at once).
- **NVDEC through the server** is about 9x the original with ffmpeg at 8 at
  once (2,308 against 255 frames/s), at about 1/45 of its CPU per frame.
  NVDEC in separate processes gains little, because each run creates its own
  decoder; the server keeps decoder sessions across runs.

**Kernel time per 720p frame** (Nsight Systems, measured as each change landed):

| kernel | before | after |
|---|---|---|
| ADM scale-0 CM launch | 410 µs | 100 µs |
| ADM scale 1-3 AIM | 180 µs | 72 µs |
| ADM, all kernels (no fp64) | 303 µs | 222 µs |
| CAMBI c-values | 730 µs | 360 µs |
| SpEED linalg | 211 µs | 187 µs |
| MS-SSIM | 169 µs | 117 µs |

Where the time now goes, as a share of each frame's wall time: CAMBI 29 %,
SpEED 11 %, ADM 11-13 %, MS-SSIM 8-15 %, motion 2-10 %.

## Agreement with libvmaf

- **Earlier build:** in November 2026, an earlier build of this branch was
  checked against stock libvmaf 3.2.1 on the CPU, on 200 points (same model,
  same streams). VMAF was identical, PSNR-YUV was within 7e-15 dB and MS-SSIM
  within 3.9e-6.
- **Since then:** the only change that alters results is the fused MS-SSIM.
  Against the build before it, per-frame MS-SSIM is within 3.2e-8 and every
  other metric is bit-identical.
- **Reproducibility:** a 1,040-run test of the current build (156,000 frame
  rows: direct runs, 3 concurrent processes, NVDEC input, `--serve` with 3
  clients, and with every cached buffer poisoned with 0xFF) found no
  difference in any per-frame value. An earlier report of 8 of 144 points
  moving by up to 0.037 VMAF (2026-11-13) came from scores stored before the
  frame-0 SpEED/CAMBI fix (`b628f55`) was deployed: each mismatch was one bad
  frame 0, off by up to 5.5 VMAF, which moves a 150-frame sequence by 0.037.

## Building

Build with CUDA as in upstream VMAFx (`build-cuda`); the `vmaf` tool is at
`build-cuda/tools/vmaf`. NVDEC input needs a driver with the NVIDIA Video Codec
SDK interfaces.

---

<div align="center">

  <img src="docs/assets/vmafx-readme-banner.svg" alt="VMAFx — perceptual video quality assessment, GPU-accelerated and SIMD-tuned" height="120" />

  <!-- README-STANDARD badge block: one group, fixed order (docs/README-STANDARD.md) -->
  <!-- 1 release/version -->
  [![Release](https://img.shields.io/static/v1?label=release&message=v1.0.0-rc.3&style=for-the-badge&color=3b82f6&labelColor=111a35)](https://github.com/VMAFx/vmafx/releases) <!-- x-release-please-version -->
  <!-- 2 CI/build -->
  [![Tests](https://raw.githubusercontent.com/VMAFx/vmafx/badges/tests.svg)](https://github.com/VMAFx/vmafx/actions/workflows/tests-and-quality-gates.yml)
  [![Builds](https://raw.githubusercontent.com/VMAFx/vmafx/badges/builds.svg)](https://github.com/VMAFx/vmafx/actions/workflows/libvmaf-build-matrix.yml)
  [![Lint](https://raw.githubusercontent.com/VMAFx/vmafx/badges/lint.svg)](https://github.com/VMAFx/vmafx/actions/workflows/lint-and-format.yml)
  [![FFmpeg](https://raw.githubusercontent.com/VMAFx/vmafx/badges/ffmpeg.svg)](https://github.com/VMAFx/vmafx/actions/workflows/ffmpeg-integration.yml)
  [![Go](https://raw.githubusercontent.com/VMAFx/vmafx/badges/go.svg)](https://github.com/VMAFx/vmafx/actions/workflows/go-ci.yml)
  [![Rust](https://raw.githubusercontent.com/VMAFx/vmafx/badges/rust.svg)](https://github.com/VMAFx/vmafx/actions/workflows/rust-ci.yml)
  <!-- 3 security/scorecard -->
  [![Security](https://raw.githubusercontent.com/VMAFx/vmafx/badges/security.svg)](https://github.com/VMAFx/vmafx/actions/workflows/security-scans.yml)
  [![OpenSSF Scorecard](https://raw.githubusercontent.com/VMAFx/vmafx/badges/scorecard.svg)](https://scorecard.dev/viewer/?uri=github.com/VMAFx/vmafx)
  [![OpenSSF Best Practices](https://raw.githubusercontent.com/VMAFx/vmafx/badges/best-practices.svg)](https://www.bestpractices.dev/projects/14549)
  [![Codacy](https://raw.githubusercontent.com/VMAFx/vmafx/badges/codacy.svg)](https://app.codacy.com/gh/VMAFx/vmafx/dashboard)
  [![CodeRabbit](https://img.shields.io/badge/Reviews-CodeRabbit-8b5cf6?style=for-the-badge&logo=coderabbit&logoColor=white&labelColor=111a35)](https://coderabbit.ai)
  <!-- 4 standards -->
  [![HISS-21](https://img.shields.io/badge/Standards-HISS--21-06b6d4?style=for-the-badge&logo=nasa&labelColor=111a35)](AGENTS.md)
  [![Power of 10](https://img.shields.io/badge/NASA_JPL-Power_of_10-3b82f6?style=for-the-badge&logo=nasa&labelColor=111a35)](docs/principles.md)
  [![Conventional Commits](https://img.shields.io/badge/Commits-Conventional-8b5cf6?style=for-the-badge&logo=conventionalcommits&logoColor=white&labelColor=111a35)](CONTRIBUTING.md)
  <!-- 5 licence -->
  [![License](https://img.shields.io/badge/License-EUPL--1.2_·_BSD--2--Clause--Patent-3b82f6?style=for-the-badge&labelColor=111a35)](docs/adr/1250-eupl-fork-relicense.md)
  <!-- 6 support -->
  [![GitHub Sponsors](https://img.shields.io/badge/Sponsor-GitHub-8b5cf6?style=for-the-badge&logo=githubsponsors&logoColor=white&labelColor=111a35)](https://github.com/sponsors/lusoris)
  [![Ko-fi](https://img.shields.io/badge/Support-Ko--fi-8b5cf6?style=for-the-badge&logo=kofi&logoColor=white&labelColor=111a35)](https://ko-fi.com/lusoris)

  **Perceptual video quality assessment — GPU-accelerated, SIMD-tuned, numerically exact**

  *A fork of [Netflix/vmaf](https://github.com/Netflix/vmaf) that keeps the reference scores byte-for-byte*

</div>

VMAFx is a perceptual video quality assessment (VMAF) library and `vmaf`
command-line tool. It adds CUDA, SYCL, HIP and Metal backends and AVX2,
AVX-512, NEON and SVE2 SIMD paths, each checked against the CPU scores, and
keeps Netflix's reference scores as a required CI gate. It also ships ONNX
tiny models, an MCP server and FFmpeg filters.

**[📖 Full documentation](https://vmafx.dev/)** · [Documentation source](docs/index.md)

---

## 🎯 Why VMAFx

VMAFx keeps upstream's numbers and adds the parts a production pipeline needs. The
three Netflix reference pairs are a required CI gate, so every change below is
measured against scores that never move.

| | Upstream `libvmaf` | VMAFx |
| --- | --- | --- |
| **GPU backends** | CUDA | CUDA · SYCL · HIP · Metal, selected at runtime |
| **SIMD** | AVX2, AVX-512 | AVX2 · AVX-512 · NEON · SVE2, held to feature-specific parity tolerances |
| **Output precision** | `%.6f` | `%.6f` by default, `--precision=max` for IEEE-754 round-trip |
| **Model surface** | `.json` / `.pkl` | plus ONNX tiny models with a signed registry |
| **Integrations** | FFmpeg filter | FFmpeg, an MCP server, a Kubernetes operator, Go and Rust bindings |
| **Numerical contract** | — | cross-backend parity is a gate, not a promise |

## 🚀 Get started

Follow the [installation and source-build guide](docs/getting-started/index.md)
for your platform. For a container workflow, see [Docker](docs/usage/docker.md).

From a clone of the repository, score the tracked 576x324 clip pair:

```sh
vmaf --reference testdata/ref_576x324_48f.yuv \
     --distorted testdata/dis_576x324_48f.yuv \
     --width 576 --height 324 --pixel_format 420 --bitdepth 8 \
     --backend cpu --json --output scores.json
```

The terminal ends with the pooled score of the default model, and `scores.json`
holds all 48 frames:

```text
vmaf_v1.0.16_3d0h: 95.938229
```

For your own files, compare a matching reference and distorted Y4M pair:

```sh
vmaf --reference reference.y4m --distorted distorted.y4m --json --output scores.json
```

Raw YUV needs its geometry spelled out, and a GPU backend is one flag:

```sh
vmaf --reference ref.yuv --distorted dis.yuv \
     --width 1920 --height 1080 --pixel_format 420 --bitdepth 8 \
     --backend cuda --feature cambi --json --output scores.json
```

See the [CLI reference](docs/usage/cli.md) for model selection, backend selection
and output options. For compressed inputs such as MP4, use
[FFmpeg integration](docs/usage/ffmpeg.md).

## 🧩 Backends at a glance

[![C23](https://img.shields.io/badge/C-23-3b82f6?style=for-the-badge&labelColor=111a35)](docs/principles.md)
[![C++23](https://img.shields.io/badge/C%2B%2B-23-3b82f6?style=for-the-badge&labelColor=111a35)](docs/principles.md)
[![Go](https://img.shields.io/badge/Go-1.27-06b6d4?style=for-the-badge&labelColor=111a35)](go.mod)
[![Rust](https://img.shields.io/badge/Rust-2024-8b5cf6?style=for-the-badge&labelColor=111a35)](bindings/rust/vmafx-sys/Cargo.toml)
[![Python](https://img.shields.io/badge/Python-3.14%2B-3b82f6?style=for-the-badge&labelColor=111a35)](pyproject.toml)
[![CUDA](https://img.shields.io/badge/CUDA-13.4-06b6d4?style=for-the-badge&labelColor=111a35)](docs/backends/cuda/overview.md)
[![ROCm](https://img.shields.io/badge/ROCm-10.1-06b6d4?style=for-the-badge&labelColor=111a35)](docs/backends/hip/overview.md)
[![SYCL](https://img.shields.io/badge/SYCL-oneAPI-06b6d4?style=for-the-badge&labelColor=111a35)](docs/backends/sycl/overview.md)
[![Metal](https://img.shields.io/badge/Metal-Apple_Silicon-06b6d4?style=for-the-badge&labelColor=111a35)](docs/backends/metal/index.md)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-n9.0.2-8b5cf6?style=for-the-badge&labelColor=111a35)](docs/usage/ffmpeg.md)

Every GPU-backed feature extractor has at least one device twin, and each twin
is held to the CPU reference by the cross-backend parity gate. The coverage
matrix below distinguishes those extractors from CPU-only metrics.

| Backend | Selected with | Notes |
| --- | --- | --- |
| CPU | `--backend cpu` | scalar reference; SIMD paths dispatch automatically |
| CUDA | `--backend cuda` | NVIDIA, CUDA 13.4 |
| SYCL | `--backend sycl` | Intel oneAPI; fp64-free device contract |
| HIP | `--backend hip` | AMD ROCm 10.1 |
| Metal | `--backend metal` | Apple Silicon, Apple Family 7 and later |

See [GPU and SIMD backends](docs/backends/index.md) for feature coverage per
backend and the tolerances the gate enforces.

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "primaryColor": "#111a35", "primaryTextColor": "#e2e8f0", "primaryBorderColor": "#3b82f6", "lineColor": "#3b82f6", "edgeLabelBackground": "#111a35"}}}%%
flowchart TD
    opts["Options<br/>--backend · --model · --feature"]:::input
    feats["Features to compute<br/>named by the model or the CLI"]:::step
    reg["Extractor registry<br/>feature name + backend flag"]:::step
    twin{"Device twin for this<br/>feature and frame size?"}:::decide
    gpu["GPU twin<br/>CUDA · SYCL · HIP · Metal"]:::gpu
    cpu["CPU extractor<br/>AVX-512 · AVX2 · NEON · SVE2 · C"]:::cpu
    opts --> feats --> reg --> twin
    twin -- yes --> gpu
    twin -- no --> cpu
    classDef input fill:#0b1020,stroke:#06b6d4,stroke-width:2px,color:#e2e8f0
    classDef step fill:#111a35,stroke:#3b82f6,stroke-width:2px,color:#e2e8f0
    classDef decide fill:#111a35,stroke:#8b5cf6,stroke-width:2px,color:#e2e8f0
    classDef gpu fill:#06b6d4,stroke:#0b1020,stroke-width:2px,color:#0b1020
    classDef cpu fill:#8b5cf6,stroke:#0b1020,stroke-width:2px,color:#f8fafc
```

Backends you disable (`--no_cuda` and the like) leave the candidate list first.
With `--backend NAME`, a missing or failing backend is an error, never a silent
fallback to the CPU.

## 📚 Guides and reference

| Task | Documentation |
| --- | --- |
| Score videos and choose output formats | [CLI reference](docs/usage/cli.md) |
| Use VMAFx in FFmpeg | [FFmpeg guide](docs/usage/ffmpeg.md) |
| Select hardware and check feature coverage | [GPU and SIMD backends](docs/backends/index.md) |
| Choose metrics and extractor options | [Feature reference](docs/metrics/features.md) |
| Choose a scoring model | [Models](docs/models/overview.md) |
| Embed VMAFx in an application | [VMAFx C API](docs/api/vmafx/index.md); existing `libvmaf.h` callers: [compatibility API](docs/api/index.md) |
| Train and run ONNX quality models | [Tiny AI](docs/ai/index.md) |
| Connect scoring tools through MCP | [MCP servers](docs/mcp/index.md) |

Build requirements, backend limitations and model defaults live in these
guides so they can be maintained alongside their implementations.

## 🤝 Contribute

Start with [CONTRIBUTING.md](CONTRIBUTING.md) for setup, required checks and
pull-request expectations. The [engineering principles](docs/principles.md)
cover coding and numerical-correctness standards; the
[repository guide](docs/architecture/index.md) explains the source layout.

- [Report a bug or request a feature](https://github.com/VMAFx/vmafx/issues)
- [Good first issues](https://github.com/VMAFx/vmafx/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
  for a first contribution
- [Help wanted](https://github.com/VMAFx/vmafx/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22)
  for issues open to anyone
- [Ask a question](https://github.com/VMAFx/vmafx/discussions) or read
  [how to get support](SUPPORT.md)
- [Code of conduct](CODE_OF_CONDUCT.md)
- [Accessibility](ACCESSIBILITY.md)
- [Security reporting policy](SECURITY.md)
- [Support development](docs/support-vmafx.md)

## 💖 Support VMAFx

**Why it matters.** VMAFx is a fork of Netflix/vmaf that keeps Netflix's
reference scores and checks every GPU backend (CUDA, SYCL, HIP, Metal) and SIMD
path against the CPU scores, so a score means the same on every device.

**What support funds.**

- CI time, the largest running cost: build matrix, numerical-exactness gates,
  sanitizer jobs.
- Cloud GPU test time on hardware the project does not own.
- Next, an AI workstation for training and evaluating the tiny models.

Sponsor on [GitHub Sponsors](https://github.com/sponsors/lusoris) (USD), any
amount; no support or priority is sold. Also on
[Ko-fi](https://ko-fi.com/lusoris) or
[Patreon](https://www.patreon.com/Lusoris) (EUR). Open Collective: pending.
Sponsors are thanked in [SPONSORS.md](SPONSORS.md);
[Support VMAFx](docs/support-vmafx.md) explains what it pays for.

## 📈 Roadmap and releases

- [Roadmap and release goals](docs/roadmap.md)
- [Releases and downloads](https://github.com/VMAFx/vmafx/releases)
- [Changelog](CHANGELOG.md)
- [Release process](docs/development/release.md)

## Upstream and license

VMAFx builds on [Netflix/vmaf](https://github.com/Netflix/vmaf).
See [upstream releases](https://github.com/Netflix/vmaf/releases) for Netflix's
release history.

Each file's `SPDX-License-Identifier` header says which licence applies to it
([ADR-1250](docs/adr/1250-eupl-fork-relicense.md)). The files at the repository
root hold the texts ([ADR-1699](docs/adr/1699-root-licence-files-eupl.md)):

| Code | Licence | Text |
| --- | --- | --- |
| Written by the fork | EUPL-1.2, a reciprocal licence | [`LICENSE`](LICENSE) |
| Inherited, ported or translated from Netflix/vmaf | BSD-2-Clause-Patent, with Netflix's copyright notice | [`NOTICE`](NOTICE) |
| Carried from libjxl, Xiph, IQA and other projects | that project's licence, with its notice in the file | [`LICENSES/`](LICENSES/) |

**What that means in practice**: the shipped `libvmaf` links both together.
Distributing it, modified or not, obliges you to provide its source or point to
a repository that has it (EUPL-1.2, Article 5). A modified library is
distributed under EUPL-1.2. If you need permissive terms, use
[Netflix/vmaf](https://github.com/Netflix/vmaf) upstream, which is unaffected.
The per-file tags are authoritative; this section is a summary, not legal
advice. [Licensing](docs/licensing.md) lists what each published package
carries, and [Embedding VMAFx in another product](docs/licensing.md#embedding-vmafx-in-another-product)
goes through linking, modification and network use. [Credits](docs/credits.md)
names every third-party project, model, dataset, paper and tool VMAFx builds on.

## Standards & Governance

This repository conforms to High-Integrity Systems Standards (HISS-21)
and modernized NASA JPL Power-of-10 rules.

<!-- praetor:readme-governance:start -->
[![Documentation Governance][praetor-docs-badge]][praetor-docs-runs]

Praetor manages this repository's declared governance policy. This managed
block records adoption state; it is not a verification certificate.

**Verification**: `make verify-all` runs the repository's configured
verification cascade.

**HISS Audit**: `praetorctl audit` enforces policy, generated-surface
integrity, and the debt ratchet.

**Context Sync**: `praetorctl compile-context --verify` verifies every
generated agent context against `AGENTS.md`.

**Documentation**: `make docs-lint` enforces locked Markdown style and the
private scratch-link policy.

**Debt Baseline**: `.standards-baseline.json` anchors the debt ratchet at
0 recorded infractions; audit forbids growth.

[praetor-docs-badge]: https://github.com/vmafx/vmafx/actions/workflows/praetor-docs.yml/badge.svg
[praetor-docs-runs]: https://github.com/vmafx/vmafx/actions/workflows/praetor-docs.yml
<!-- praetor:readme-governance:end -->
