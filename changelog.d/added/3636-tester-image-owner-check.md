- **Windows PowerShell 5.1 CI check for tester attestation owner-ID blocks
  (issue 3636).** Job `owner-id-check` (`Owner-ID Check (PS 5.1)`) in
  [`.github/workflows/docs.yml`](.github/workflows/docs.yml) runs
  [`scripts/ci/check_tester_image_owner_id.ps1`](scripts/ci/check_tester_image_owner_id.ps1)
  on `windows-2025` under `shell: powershell` whenever
  `docs/usage/tester-image.md`, the script or `docs.yml` changes. It extracts
  both `$att = @((gh attestation verify ...))` blocks, checks four stubbed `gh`
  cases (empty `[]`, valid `340303765`, legacy `288567244`, nonzero exit) and
  proves on 5.1 `Desktop` that a planted single-parenthesis
  `@(gh ... | ConvertFrom-Json)` variant fails to throw on `[]`.
