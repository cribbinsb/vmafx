---
paths:
  - core/src/meson.build
  - core/test/meson.build
  - core/test/test_win32_pthread_shim_contract.py
  - core/test/fuzz/meson.build
  - core/test/dnn/meson.build
invariant: shared-only vmaf_test_link uses uninstalled static vmafx_test/vmaf_test archives; both stay build_by_default false.
area: build-and-platform
---
<!-- markdownlint-disable MD013 -->
# Shared-only white-box archive invariant

## The contract

`vmaf_test_link` is the link contract for white-box tests and fuzz harnesses.
In a `default_library=shared` build it must resolve engine-internal symbols that
`libvmaf.so` and `libvmafx.so` hide. Keep the two uninstalled archives in
`core/src/meson.build`:

- `libvmafx_test_static` reuses `libvmafx.extract_all_objects(recursive: true)`
  and carries `libvmafx_deps`.
- `libvmaf_test_static` compiles `libvmaf_compat_sources`, links
  `libvmafx_test_static`, and stays private.
- Both set `build_by_default : false` and `install : false`; only targets that
  link `vmaf_test_link` pull them in.

## Rebase rules

Do not replace the shared branch of `vmaf_test_link` with the installed shared
libraries; that reintroduces the #3777 link failures. Keep the static and both
branches on `libvmaf_static_lib`. When the compat source list or engine
dependency list changes, update `libvmafx_deps` in the same edit so the archives
stay link-complete.

## Gates

- `.github/workflows/libvmaf-build-matrix.yml` `Shared-only white-box link`
  configures `-Ddefault_library=shared -Dfuzz=true` with Clang on pull requests
  and links `fuzz_json_model`, `fuzz_dnn_sidecar`, `test_dnn_session_api`,
  `test_ep_fp16` and `test_ort_internals`.
- Local shared-only check: `test_model_collection_score_repeat` and
  `test_model` link and pass.
