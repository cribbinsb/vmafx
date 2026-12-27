## Lint exceptions dated 2027-01-04 (2026-12-23)

`fix/exceptions-end-20270104`. A rebase or upstream sync keeps:

- `core/src/feature/hip/integer_adm/adm_decouple_inline.h` under that name. It was
  `adm_decouple_inline.hip`; nothing compiles it alone, and clang-tidy reads it through
  `adm_csf.hip` and `adm_cm.hip`. The CUDA twin stays `adm_decouple_inline.cuh`.
- `excepted_mirrors()` in `scripts/ci/tidy-ratchet.py`: a vendored Pelorus file leaves the
  measurement only while `.config/lint-exceptions.d/clang-tidy-coverage.toml` of the measured
  checkout (`--repo-root`) names it. No entry names one since the Pelorus `v0.4.2` re-pin.
  `scripts/ci/pelorus-mirror-paths.txt` still exempts the whole mirror from the formatters and
  the changed-file tidy job.
- `adm_asr()` and the unsigned shift counts in `adm_decouple_inline.h`: the header holds the one
  definition, and `adm_cm.hip` uses it from there.
- the sources `scripts/ci/gen-mex-compile-commands.py` adds to the CPU database, and the
  packages for them in `.github/apt/tidy-ratchet.txt` and `.github/apt/clang-tidy-full.txt`.
- `-Dwerror=true` with its two `-Wno-error=` classes on the Netflix parity-pin build of
  `.github/workflows/ffmpeg-integration.yml`. Drop a class once the pinned commit no longer
  raises it.
- the C sources outside `core/` in the `c_core` patterns of `.github/ci-impact.json`: the
  ratchet measures them, so a change to one of them alone has to start it.
- `BPF_OBJECT_SHA256` in `build-config.env`: the lint fixes move lines in the eBPF source,
  and the object's digest moves with them.
