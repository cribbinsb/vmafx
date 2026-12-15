- **Hooks:** `make install-hooks` backs up stale Lefthook shims so removed hook
  stages stop running obsolete commands during Git operations. Code:
  [`install.py`](scripts/githooks/install.py); test:
  `test_install_retires_stale_lefthook_shims` in
  [`test_install.py`](scripts/githooks/tests/test_install.py).
