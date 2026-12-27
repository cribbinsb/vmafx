- **Tests:** the scratch-program source scan opens every tracked Python file
  without following a link, including a link in a parent path component, so a
  tracked symlink to a FIFO is refused before the open; with `O_NONBLOCK` on
  POSIX, a plain FIFO at a tracked name is refused without blocking (issue 3683;
  [scan tests](scripts/lib/test_scratch_program.py)).
