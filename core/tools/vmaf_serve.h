/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * Shared scoring server for the vmaf CLI (POSIX only).
 *
 * `vmaf --via-server NAME <usual arguments>` hands its command line and its
 * stdin to one long-lived `vmaf --serve NAME` process, starting it if none
 * is listening, and exits with the job's status. Every job runs on its own
 * thread of that one process, so all jobs share one CUDA context: their
 * kernels run concurrently instead of time-slicing between per-process
 * contexts, and the context start-up is paid once.
 */
#ifndef VMAF_SERVE_H_
#define VMAF_SERVE_H_

/* One scoring run of the CLI: parse (serialised) and run. */
typedef int (*VmafServeJobFn)(int argc, char *argv[]);

/* Called once the server owns NAME, before the first job: whatever must
 * live as long as the server (e.g. a reference to the device's context). */
typedef void (*VmafServeStartFn)(void);

/* argv: {prog, "--serve", NAME[, IDLE_SECONDS[, MAX_JOBS]]}. */
int vmaf_serve_main(int argc, char *argv[], VmafServeJobFn job, VmafServeStartFn start);

/* argv: {prog, "--via-server", NAME, args...}; paths in args must be absolute
 * and the distorted (or reference) input may be /dev/stdin. */
int vmaf_serve_client_main(int argc, char *argv[]);

#endif /* VMAF_SERVE_H_ */
