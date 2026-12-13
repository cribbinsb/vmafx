- **Netflix fixture caching** now restores verified clips before use, verifies
  clip MD5 digests via BSD `md5 -q` on macOS when `md5sum` is absent, and
  reserves the post-test resource cache for Python tox jobs.
