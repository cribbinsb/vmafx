---
paths:
  - core/src/conversion_context.c
  - core/src/conversion_context.h
  - core/src/conversion_policy.c
  - core/src/conversion_policy.h
  - core/src/read_json_model.c
  - core/src/read_json_model.cpp
invariant: Convert on host unless the frame already matches conversion_target; a matching device frame is scored in place.
area: engine
---
<!-- markdownlint-disable MD013 -->
# Model conversion target and input colorimetry

## Device frames already at the target

- A frame whose pixel format, bit depth, size and colour equal the model's
  `conversion_target` is scored in place. On the VMAFx frame API this includes
  a CUDA or SYCL device frame submitted through `vmafx_submit()`: the engine
  never reads it on the host and never copies it there. A device frame that
  needs a conversion is refused with `-ENOTSUP`; convert it before submitting,
  or submit host frames.
- The legacy `vmaf_read_pictures_sycl()` zero-copy entry point carries no
  per-frame colour and refuses every model with a `conversion_target`, even
  when the imported format would match. Use the VMAFx frame API for an
  in-place target-coloured device frame.
- `vmafx_frame_pool_create()` keeps `VmafxFrameDesc.color` on every frame it
  allocates, CPU or device (CUDA/SYCL). An imported device frame carries no
  colour of its own and takes `vmafx_context_set_default_color()`.
- `test_vmafx_frame_input_cuda` proves both: a target-coloured CUDA pool frame
  submits, a source-coloured CUDA pool frame is refused without a host copy.

## `conversion_target` (Netflix/vmaf `1ddf81607`, `a6c0ba6d5`; ADR-2093)

- `vmaf_read_pictures()` calls `vmaf_conversion_state_convert()` first, before
  validation and before any device translation. Zimg reads host planes, so a
  device picture that needs a conversion returns `-ENOTSUP`; one that already
  matches the target passes through (see above). Do not move the call behind
  CUDA translation. failed conversion releases both pictures (ADR-1431);
  upstream leaves them to caller.
- source colour of each input is `VmafConversionState::ref_color` /
  `dist_color`, set by `vmaf_set_input_colorimetry()`. `VmafPicture` has no
  colour (ADR-1822): never read `pic->color`, never add member. policy
  functions take colour as argument.
- All models of run declare same target or none
  (`vmaf_conversion_state_register_model()`); model without target makes
  whole step pass-through.
- `conversion_target` is parsed in `read_json_model.cpp` (built) and
  `read_json_model.c` (fuzz harness). Change both together; block needs all
  four colour attributes and rejects `unknown` values.
- `resolution.display` (Netflix/vmaf `ca2a2a111d`): 1080 or 2160 only;
  `vmaf_conversion_policy_scale()` sets the target size (short side = display,
  long side rounded to even, bicubic up / Lanczos down, -EINVAL above 4:1).
- Different input sizes (Netflix/vmaf `cf9a6ec51b`): the policy fills a
  separate `dist_target` with the reference's scaled size and its own filter;
  orientation must match and the scaled long sides may differ by 2 pixels
  (`SCALE_ASPECT_TOLERANCE`). `validate_pic_pair()` in `libvmaf.c` runs after
  conversion and keeps the same-size rule for runs without a display. `picture_matches()` compares the pinned size;
  `register_model()` treats a different display as a different target.
- `assumed_color_if_untagged` (Netflix/vmaf `272c596770`): upstream writes
  the assumed colour into both `VmafPicture::color`; the fork resolves it into
  local copies of the state colours (`resolve_input_colors()` in
  `conversion_context.c`) and never into a picture or the state. Only a pair
  with both colours all-unknown takes it (`vmaf_conversion_policy_assume_color()`);
  one tagged input against an untagged one is `-EINVAL`, a partly tagged pair
  falls through to the policy's own rejection. `same_conversion()` treats a
  different assumed colour as a different target. Parsed through the shared
  `parse_color_object()` in both readers.
- Guards: `test_conversion_policy`, `test_model`, `test_read_pictures_convert`
  (conversions need `-Denable_zimg=true`).
