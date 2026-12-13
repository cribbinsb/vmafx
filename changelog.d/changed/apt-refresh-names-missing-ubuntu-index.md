- CI refreshes list APT sources and name a missing Ubuntu package index after
  one retry ([`apt-install-cached.sh`](scripts/ci/apt-install-cached.sh),
  tested by
  [`test-apt-install-cached.sh`](scripts/ci/tests/test-apt-install-cached.sh)).
  Ubuntu dev-image installs retry failed fetches up to 30 times
  ([`ubuntu.sh`](scripts/setup/ubuntu.sh)).
