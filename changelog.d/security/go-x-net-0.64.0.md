- **`golang.org/x/net` moves from v0.63.0 to v0.64.0** for GO-2026-7051
  (excessive CPU use in IDNA processing in `net/http`), which `govulncheck`
  traces from the operator's trainer status poll
  ([`vmafxmodeltraining_controller.go`](cmd/vmafx-operator/internal/controller/vmafxmodeltraining_controller.go)).
  v0.64.0 requires `golang.org/x/crypto` v0.60.0, so that module moves from
  v0.59.0 too. With both,
  [`govulncheck-gate.py`](scripts/ci/govulncheck-gate.py) and the pre-push
  `security` hook report no finding.
