## The fps timers start on an explicit flag (2026-12-08)

`fix/fps-timer-started-flag`, twin of the upstream Netflix/vmaf fix on branch
`fix/fps-timer-started-flag` of vidiko/netflix-vmaf-contributions.

- `core/src/feature/feature_collector.h`: the `timer` struct of
  `VmafFeatureCollector` gains `bool started`.
- `core/src/feature/feature_collector.cpp`: `vmaf_feature_collector_append()`
  stamps `timer.begin` and `wall_timer.begin` once, when `timer.started` is
  false, instead of treating a zero `begin` as unset; `wall_clock_now()` no
  longer nudges a zero time to 1 ns.
- **On sync**: when the upstream fix lands, keep one flag for both timers (the
  fork adds `wall_timer`); `test_feature_collector_timer_begin_stamped_once`
  in `core/test/test_feature_collector.c` fails if either `begin` is stamped
  twice.
