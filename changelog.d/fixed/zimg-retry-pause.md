- **CI** no longer fails a Windows job at once when a download server behind
  vcpkg answers 503 for a few minutes. The
  [setup script](scripts/ci/setup-zimg-windows.ps1) now tries a failed zimg
  installation up to four times and waits 30, 90 and 270 seconds in between.
  Before, both attempts could fail within seconds. The longest time a failing
  installation can take is unchanged.
