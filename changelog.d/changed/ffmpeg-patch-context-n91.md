- **The vmafx FFmpeg patches apply on FFmpeg n9.1 as well as n9.0.2.** Patches `0003` and `0004` now
  place their `configure` check and `libavfilter/Makefile` build lines where both releases carry the same
  surrounding lines, so the stack applies unchanged on the n9.1 shared fix series that the
  `ffmpeg-patches` repository is preparing
  ([`0003-add-vmafx-filter.patch`](ffmpeg-patches/0003-add-vmafx-filter.patch),
  [`0004-add-vmafx-pre-filter.patch`](ffmpeg-patches/0004-add-vmafx-pre-filter.patch)).
