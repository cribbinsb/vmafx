## Tune executor container decode (2026-11-30)

`pkg/tune/executor` decodes a container reference once per `RunPlan` and each encoded container in its score workdir before `RunScore`, to Y4M through `y4mdecode.Argv` and the injectable `DecodeRunner`. `BuildVMAFCommand` omits the geometry flags for a Y4M pair; a rebase must not restore them, because they make vmaf read the files as raw YUV. A rebase keeps the reference decode outside the per-cell score workdir and the decode-failure path before vmaf. No upstream Netflix file is touched.
