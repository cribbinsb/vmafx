- **Homebrew tap pull requests** written by the release job now carry a
  `chore(vmafx)` title, set in the
  [publishing script](scripts/release/publish_homebrew_tap.py). The former
  `feat(vmafx)` title made the lane check of the tap fail on every formula pull
  request that the job opened. A repeated run corrects the title of a pull
  request that is already open.
