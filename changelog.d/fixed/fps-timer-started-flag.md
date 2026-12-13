- **The reported fps no longer restarts its timer when the first `clock()` reads 0.**
  `vmaf_feature_collector_append()` took a zero `timer.begin` to mean that timing had not started,
  but `clock()` on Windows counts milliseconds from process start and can read 0 on its first
  call, so a later frame stamped the start again and the CPU-time fps came out too high. An
  explicit flag now marks the start of both timers (twin of the upstream Netflix/vmaf fix on
  branch fix/fps-timer-started-flag of vidiko/netflix-vmaf-contributions;
  [`feature_collector.cpp`](core/src/feature/feature_collector.cpp),
  [`test_feature_collector.c`](core/test/test_feature_collector.c)).
