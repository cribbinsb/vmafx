- **Netflix fixture caching** now restores verified clips before use, verifies
  clip MD5 digests via BSD `md5 -q` on macOS when `md5sum` is absent, and
  reserves the post-test resource cache for Python tox jobs
  ([`action.yml`](.github/actions/netflix-fixtures/action.yml),
  [`fetch-test-yuvs.sh`](scripts/test/fetch-test-yuvs.sh),
  [`test_fetch_test_yuvs.py`](scripts/ci/tests/test_fetch_test_yuvs.py)).
