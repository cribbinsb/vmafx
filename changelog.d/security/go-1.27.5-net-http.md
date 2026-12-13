- **The Go toolchain moves from 1.27.4 to 1.27.5** for GO-2026-7037,
  GO-2026-7038, GO-2026-7039, GO-2026-7049, GO-2026-7051 and GO-2026-7052.
  [`go.mod`](go.mod) declares `go 1.27.5`, and the release, development and
  observability images use the `golang:1.27-trixie` digest that carries
  Go 1.27.5 (`sha256:0927a69e8e51`), as in
  [`Dockerfile.go-server`](Dockerfile.go-server).
