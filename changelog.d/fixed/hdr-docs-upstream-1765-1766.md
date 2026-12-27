- **Docs:** the HDR models section now scores a 4K HDR10 pair with a 2160
  model instead of the 1080-display model, adds HDR PSNR and SSIM examples,
  and states that the reference and distorted videos may differ in size at
  one orientation and aspect ratio, the rule `scale_check_match` applies
  ([`v1.md`](docs/models/v1.md),
  [`conversion_policy.c`](core/src/conversion_policy.c)); the CUDA note in
  [`docker.md`](docs/usage/docker.md) now feeds the distorted video to
  `vmafx` first (upstream 1765 and 1766).
