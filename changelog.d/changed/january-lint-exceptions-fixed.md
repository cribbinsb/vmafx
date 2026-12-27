- End the clang-tidy and warnings exceptions that were dated 4 January 2027 by
  fixing what they covered; the vendored Pelorus test follows with the
  [Pelorus `v0.4.2` mirror](docs/api/pelorus-interop.md). The
  [tidy ratchet](scripts/ci/tidy-ratchet.py) now measures the vendored Pelorus
  library files, the node's eBPF program, the MinGW `getopt` shim and the Go
  test's C client, and the pinned Netflix reference build in the FFmpeg
  integration workflow compiles with warnings as errors, except for the gcc
  classes `maybe-uninitialized` and `discarded-qualifiers`, which stay warnings.
