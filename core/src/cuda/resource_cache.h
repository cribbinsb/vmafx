/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: EUPL-1.2
 *
 *  Process-wide cache of CUDA driver resources (device and pinned host
 *  buffers, streams, events, modules), for a process that runs many short
 *  scoring contexts one after another and side by side (`vmaf --serve`).
 *
 *  Every context of a scoring run creates the same resources and destroys
 *  them at vmaf_close(). In one process shared by many runs that costs about
 *  a second of driver time per run, all of it under the driver's context
 *  locks: cuMemFree and cuMemFreeHost synchronise the device, cuMemHostAlloc
 *  pins pages, and module loads, stream and event creation each take the
 *  context lock every other run's kernel launches wait on. With the cache a
 *  destroyed resource is kept and handed to the next request of the same
 *  kind and shape; a module is loaded once and shared (the kernels' modules
 *  hold no state a run writes: no cuModuleGetGlobal user). The driver is
 *  only called on a miss. Live resources are bounded by the runs in
 *  flight; unused device and pinned buffers by 3 GiB each (past that, the
 *  unused ones returned longest ago go back to the driver).
 *
 *  Opt-in: active when VMAFX_CUDA_RESOURCE_CACHE=1 is in the environment
 *  when the first CUDA state is created. vmaf_close() then synchronises the
 *  context before anything returns to the cache, so no resource is handed
 *  out while work of its previous owner may still use it. The process must
 *  also hold the device's primary context for its lifetime: releasing it
 *  would destroy every cached resource (`vmaf --serve` does).
 */
#ifndef VMAF_CUDA_RESOURCE_CACHE_H_
#define VMAF_CUDA_RESOURCE_CACHE_H_

#include <stdbool.h>

#include "common.h"

/* Routes `f`'s resource entry points through the cache when it is enabled. */
void vmaf_cuda_resource_cache_install(CudaFunctions *f);

/* Whether the cache is enabled in this process. */
bool vmaf_cuda_resource_cache_enabled(void);

/* A context's synchronisation failed while closing: work of its resources may
 * still run, and a zero user count would not prove completion. Between begin
 * and end, on this thread, every resource the closing context returns is
 * quarantined: kept in the table (a repeated destroy is still recognised) but
 * never handed out or freed. Other contexts' returns are unaffected. */
void vmaf_cuda_resource_cache_quarantine_begin(void);
void vmaf_cuda_resource_cache_quarantine_end(void);

/* Fault injection for the failure-path tests (tests only): true on the N-th
 * close of a context when VMAFX_FAULT names close_sync:N; the close then
 * reports that synchronisation as failed (-EIO) instead of running it. */
bool vmaf_cuda_fault_close_sync(void);

#endif /* VMAF_CUDA_RESOURCE_CACHE_H_ */
