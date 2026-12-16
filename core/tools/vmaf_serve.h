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
 * contexts, and the context start-up is paid once. The name is an abstract
 * socket, open to every local user, so each end checks the other's uid
 * (SO_PEERCRED): a server serves only its own user, and a client talks only
 * to its own user's server. A server publishes its state in
 * /tmp/vmaf-serve-NAME.status (JSON) and logs to /tmp/vmaf-serve-NAME.log.
 */
#ifndef VMAF_SERVE_H_
#define VMAF_SERVE_H_

#include <atomic>

/* One scoring run of the CLI: parse (serialised) and run. `abandoned`
 * becomes true when the server gives up on the run (its client went, its
 * inputs stalled) and ends its inputs: the run must then not write its
 * report, which would hold a truncated sequence. */
typedef int (*VmafServeJobFn)(int argc, char *argv[], const std::atomic<bool> *abandoned);

/* Called once the server owns NAME, before the first job: whatever must
 * live as long as the server (e.g. a reference to the device's context). */
typedef void (*VmafServeStartFn)(void);

/* Gives back what the server keeps between runs; false when it could not run
 * (it is retried later). Called with `all` false when the server has had no
 * run for IDLE_RELEASE_SECONDS (once per idle spell): down to a bounded floor.
 * Called with `all` true when runs wait for device memory and none is
 * scoring: everything not in use, since what the server keeps may be the very
 * memory they wait for. */
typedef bool (*VmafServeIdleFn)(bool all);

/* argv: {prog, "--serve", NAME[, IDLE_SECONDS[, MAX_JOBS]]}. */
int vmaf_serve_main(int argc, char *argv[], VmafServeJobFn job, VmafServeStartFn start,
                    VmafServeIdleFn idle);

/* argv: {prog, "--via-server", NAME, args...}; relative paths in args are
 * resolved against the client's working directory, which the client passes
 * as a descriptor and the run's thread enters, and the distorted (or
 * reference) input may be /dev/stdin. The client opens
 * /dev/stdin and every argument naming a FIFO itself and passes them as
 * descriptors: the server never opens a FIFO by path. Exits with the run's
 * status, or one of the VMAF_SERVE_STATUS_* codes. */
int vmaf_serve_client_main(int argc, char *argv[]);

/* The server protocol's generation: the number of the nanocodec VMAFx patch
 * that last changed it. Drains are one way: a server honours
 * `--drain-server` only from a build of a strictly higher generation, so an
 * older tree can never retire a newer pool. Servers publish it in their
 * status file. */
#define VMAF_SERVE_GENERATION 11

/* argv: {prog, "--drain-server", NAME}: if this build's generation is newer
 * than the server's, the server finishes its running jobs, refuses new ones
 * (VMAF_SERVE_STATUS_RETIRED) and then keeps only its name, with no GPU
 * memory, for a few hours; otherwise it ignores the request. Exits 1 if no
 * server of this user listens on NAME. */
int vmaf_serve_drain_main(int argc, char *argv[]);

/* `vmaf --serve-generation`: prints VMAF_SERVE_GENERATION. */
int vmaf_serve_generation_main(void);

/* argv: {prog, "--serve-retired", NAME, LISTEN_FD}: a drained server's last
 * form (it re-executes itself into it). */
int vmaf_serve_retired_main(int argc, char *argv[]);

/* The run was refused: its server was drained (a newer build is in use). */
#define VMAF_SERVE_STATUS_RETIRED 86
/* The run never started: the GPU had no free memory for it in time. */
#define VMAF_SERVE_STATUS_NO_MEMORY 87
/* The run was abandoned: its inputs moved no byte for too long (server
 * side), or the client heard nothing from its server for too long. */
#define VMAF_SERVE_STATUS_STALLED 88

#endif /* VMAF_SERVE_H_ */
