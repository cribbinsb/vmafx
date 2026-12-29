/**
 * Copyright 2026 Bernando Cribbenza
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/*
 * Every CUDA extractor that uploads tables while it initialises scores its
 * first frame from the finished tables, whatever else the GPU is doing.
 *
 * speed_chroma_cuda and speed_temporal_cuda (the SpEED filter taps and the
 * lanczos4 prescale weights) and cambi_cuda (the reciprocal, TVI, contrast
 * weight and resize index tables) uploaded their tables with cuMemcpyHtoD
 * from pageable memory. That call may return once the source is staged,
 * before the DMA lands, and it is ordered only on the legacy stream, which the
 * library's CU_STREAM_NON_BLOCKING streams do not wait for. Frame 0's kernels
 * could then read a table still in flight: speed_chroma came out 0 or wrong on
 * frame 0 in some runs while other processes used the GPU. vif_cuda's log2
 * table, the one other init-time upload, is checked too.
 *
 * A second context keeps the copy engines busy, as other processes do, and
 * each round starts NUM_THREADS instances on one shared CUcontext, each with
 * its own VmafCudaState and VmafContext, so every round initialises the
 * extractors afresh. Every score of every frame must equal the score of one
 * instance run on a quiet GPU, bit for bit, and that single run must itself
 * match the CPU extractors (to the parity tests' tolerances: equality for SpEED
 * and CAMBI, 1e-4 for VIF), so a frame 0 that is wrong every time fails too.
 * Every score the test names must be present at every frame of every run.
 *
 * The test can expose the race; it does not rule it out. On the machine it was
 * written on about 3 % of the unfixed instances scored frame 0 wrong, so
 * NUM_ROUNDS x NUM_THREADS instances failed every run there. On another machine
 * (RTX 4090) the unfixed SpEED and CAMBI uploads passed every run.
 *
 * The test skips (exit 77) only when the CUDA driver cannot be loaded or
 * reports no CUDA device; any other driver error, cleanup included, fails it.
 */

#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <time.h>
#endif

#include "float_bits.h"
#include "mu_table.h"
#include "test.h"

#include "cuda/common.h"
#include "cuda/vmafx_cuda_internal.h"
#include "libvmaf/feature.h"
#include "libvmaf/libvmaf.h"
#include "libvmaf/libvmaf_cuda.h"
#include "libvmaf/picture.h"

/* NOLINTBEGIN(modernize-use-nullptr): C TU, ADR-1138. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe. */

#define NUM_THREADS 4u
#define NUM_ROUNDS 40u
#define NUM_FRAMES 2u
#define FRAME_W 576u
#define FRAME_H 324u
#define LOAD_BYTES ((size_t)16u << 20)
/* The load stops when the rounds are done, or after this many round trips
 * (16 MiB each way, far more than the rounds take). */
#define LOAD_MAX_ROUND_TRIPS 100000u
#define LOAD_WAIT_STEPS 500u
#define LOAD_WAIT_STEP_MS 10u

/* The extractors whose init() uploads tables to the device. A SpEED instance
 * with a lanczos4 prescale also uploads the prescale weights. */
typedef struct {
    const char *cuda_name;
    const char *cpu_name;
    int lanczos4_prescale;
} Extractor;

#define NUM_EXTRACTORS 5u
static const Extractor EXTRACTORS[NUM_EXTRACTORS] = {
    {"speed_chroma_cuda", "speed_chroma", 0},
    {"speed_temporal_cuda", "speed_temporal", 0},
    {"speed_temporal_cuda", "speed_temporal", 1},
    {"cambi_cuda", "cambi", 0},
    {"vif_cuda", "vif", 0},
};

/* BACKEND_CUDA first: a zeroed Job runs on CUDA. */
typedef enum { BACKEND_CUDA, BACKEND_CPU } Backend;

#define NUM_KEYS 7u
#define KEY_CAMBI 5u
typedef const char *FeatureKey;
static const FeatureKey KEYS[NUM_KEYS] = {
    "Speed_chroma_feature_speed_chroma_u_score",  "Speed_chroma_feature_speed_chroma_v_score",
    "Speed_chroma_feature_speed_chroma_uv_score", "Speed_temporal_feature_speed_temporal_score",
    "speed_temporal_ps_0.5_psm_lanczos4",         "Cambi_feature_cambi_score",
    "VMAF_integer_feature_vif_scale0_score",
};

/* CUDA vs CPU tolerance per key, as the parity tests have it: 0 means equal
 * (test_cuda_speed_chroma_parity, test_cuda_speed_temporal_parity,
 * test_cuda_cambi_parity); VIF 1e-4 (test_integer_vif_cpu_cuda_parity). */
static const double CPU_TOLERANCE[NUM_KEYS] = {0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1e-4};

/* One run's scores; a score a run does not have is recorded as absent, and an
 * absent score fails the test. */
typedef struct {
    double value[NUM_FRAMES][NUM_KEYS];
    int present[NUM_FRAMES][NUM_KEYS];
} Scores;

typedef struct {
    VmafCudaState *shared;
    Scores scores;
    int err;
    Backend backend;
} Job;

/* lowbias32 hash of position, frame, plane and picture: stateless, so every
 * instance sees the same pictures. */
static uint32_t sample_hash(unsigned row, unsigned col, unsigned frame, unsigned salt)
{
    uint32_t x =
        ((uint32_t)row << 16) ^ (uint32_t)col ^ (frame * 0x9E3779B9u) ^ (salt * 0x85EBCA6Bu);
    x ^= x >> 16;
    x *= 0x7FEB352Du;
    x ^= x >> 15;
    x *= 0x846CA68Bu;
    x ^= x >> 16;
    return x;
}

/* Luma is a banded ramp with a sparse +1 dither (CAMBI scores its bands, the
 * other metrics see texture); chroma is noise (speed_chroma needs a regular
 * covariance). The distorted picture (salt 1) differs in its dither and adds a
 * smaller, independent noise to chroma. */
static uint8_t sample_value(unsigned plane, unsigned row, unsigned col, unsigned frame,
                            unsigned salt)
{
    if (plane == 0u) {
        const unsigned band = 16u + (col / 32u) * 3u + (row / 48u) * 2u + frame;
        const unsigned dither = (sample_hash(row, col, frame, salt) >> 29) < 2u ? 1u : 0u;
        return (uint8_t)(band + dither);
    }
    const unsigned plane_salt = 2u + plane;
    uint32_t v = sample_hash(row, col, frame, plane_salt) >> 24;
    if (salt != 0u)
        v = (v + (sample_hash(row, col, frame, plane_salt * 16u + salt) >> 27)) & 0xFFu;
    return (uint8_t)v;
}

static int fill_picture(VmafPicture *pic, unsigned frame, unsigned salt)
{
    const int err = vmaf_picture_alloc(pic, VMAF_PIX_FMT_YUV420P, 8, FRAME_W, FRAME_H);
    if (err)
        return err;
    for (unsigned p = 0; p < 3u; p++) {
        for (unsigned row = 0; row < pic->h[p]; row++) {
            uint8_t *line = (uint8_t *)pic->data[p] + ((size_t)row * pic->stride[p]);
            for (unsigned col = 0; col < pic->w[p]; col++)
                line[col] = sample_value(p, row, col, frame, salt);
        }
    }
    return 0;
}

static int feed_frames(VmafContext *vmaf)
{
    for (unsigned i = 0; i < NUM_FRAMES; i++) {
        VmafPicture ref;
        VmafPicture dist;
        int err = fill_picture(&ref, i, 0u);
        if (err)
            return err;
        err = fill_picture(&dist, i, 1u);
        if (err) {
            (void)vmaf_picture_unref(&ref);
            return err;
        }
        err = vmaf_read_pictures(vmaf, &ref, &dist, i);
        if (err)
            return err;
    }
    return vmaf_read_pictures(vmaf, NULL, NULL, 0);
}

static void read_scores(VmafContext *vmaf, Scores *out)
{
    for (unsigned i = 0; i < NUM_FRAMES; i++) {
        for (unsigned k = 0; k < NUM_KEYS; k++) {
            double value = 0.0;
            const int err = vmaf_feature_score_at_index(vmaf, KEYS[k], &value, i);
            out->present[i][k] = err == 0;
            out->value[i][k] = err == 0 ? value : 0.0;
        }
    }
}

static int use_extractor(VmafContext *vmaf, const Extractor *e, Backend backend)
{
    VmafFeatureDictionary *opts = NULL;
    int err = 0;
    if (e->lanczos4_prescale) {
        err = vmaf_feature_dictionary_set(&opts, "speed_prescale", "0.5");
        if (!err)
            err = vmaf_feature_dictionary_set(&opts, "speed_prescale_method", "lanczos4");
        if (err) {
            (void)vmaf_feature_dictionary_free(&opts);
            return err;
        }
    }
    /* Consumes `opts` once the extractor is found. */
    return vmaf_use_feature(vmaf, backend == BACKEND_CUDA ? e->cuda_name : e->cpu_name, opts);
}

static int use_extractors(VmafContext *vmaf, Backend backend)
{
    for (unsigned e = 0; e < NUM_EXTRACTORS; e++) {
        const int err = use_extractor(vmaf, &EXTRACTORS[e], backend);
        if (err)
            return err;
    }
    return 0;
}

/* vmaf_close()'s contract: a failed close keeps the context teardown-only and
 * must be retried; the imported CUDA state must outlive a successful close. */
static int close_context(VmafContext *vmaf)
{
    int err = vmaf_close(vmaf);
    if (err)
        err = vmaf_close(vmaf);
    return err;
}

static int score_instance(VmafContext *vmaf, VmafCudaState *state, Job *job)
{
    int err = state ? vmaf_cuda_import_state(vmaf, state) : 0;
    if (!err)
        err = use_extractors(vmaf, job->backend);
    if (!err)
        err = feed_frames(vmaf);
    if (!err)
        read_scores(vmaf, &job->scores);
    return err;
}

/* One instance: its own VmafContext and, on CUDA, its own state on the shared
 * context, so its extractors initialise (and upload their tables) afresh. A
 * state whose context could not be closed is left allocated, as the close
 * contract requires: the test fails and the process ends. */
static int run_instance(Job *job)
{
    VmafCudaState *state = NULL;
    if (job->backend == BACKEND_CUDA) {
        VmafCudaConfiguration cuda_cfg = {.cu_ctx = job->shared->ctx};
        const int err = vmaf_cuda_state_init(&state, cuda_cfg);
        if (err)
            return err;
    }
    VmafConfiguration cfg = {.log_level = VMAF_LOG_LEVEL_NONE};
    VmafContext *vmaf = NULL;
    int err = vmaf_init(&vmaf, cfg);
    if (!err)
        err = score_instance(vmaf, state, job);
    if (vmaf) {
        const int close_err = close_context(vmaf);
        if (close_err)
            return err ? err : close_err;
    }
    const int free_err = state ? vmaf_cuda_state_free(state) : 0;
    return err ? err : free_err;
}

static void *instance_main(void *arg)
{
    Job *job = arg;
    CudaFunctions *cu = job->shared->f;
    /* The driver keeps the current context per thread. */
    if (cu->cuCtxPushCurrent(job->shared->ctx) != CUDA_SUCCESS) {
        job->err = -EIO;
        return NULL;
    }
    job->err = run_instance(job);
    const CUresult popped = cu->cuCtxPopCurrent(NULL);
    if (job->err == 0 && popped != CUDA_SUCCESS)
        job->err = -EIO;
    return NULL;
}

static int same_score(const Scores *a, const Scores *b, unsigned i, unsigned k)
{
    if (!a->present[i][k] || !b->present[i][k])
        return 0;
    return vmaf_test_identical_f64(a->value[i][k], b->value[i][k]);
}

static unsigned count_differences(const Scores *ref, const Scores *run, unsigned round,
                                  unsigned thread)
{
    unsigned differences = 0;
    for (unsigned i = 0; i < NUM_FRAMES; i++) {
        for (unsigned k = 0; k < NUM_KEYS; k++) {
            if (same_score(ref, run, i, k))
                continue;
            (void)fprintf(stderr,
                          "\n  round %u thread %u frame %u %s: single=%.17g concurrent=%.17g",
                          round, thread, i, KEYS[k], ref->value[i][k], run->value[i][k]);
            differences++;
        }
    }
    return differences;
}

static int run_round(Job *jobs, VmafCudaState *shared)
{
    pthread_t threads[NUM_THREADS];
    unsigned started = 0;
    for (unsigned t = 0; t < NUM_THREADS; t++) {
        (void)memset(&jobs[t], 0, sizeof(jobs[t]));
        jobs[t].shared = shared;
        jobs[t].backend = BACKEND_CUDA;
        if (pthread_create(&threads[t], NULL, instance_main, &jobs[t]) != 0)
            break;
        started++;
    }
    for (unsigned t = 0; t < started; t++)
        (void)pthread_join(threads[t], NULL);
    return started == NUM_THREADS ? 0 : -EAGAIN;
}

/* The copy-engine load: a context of its own (as another process would have)
 * moving LOAD_BYTES to the device and back until the rounds are done. */
typedef struct {
    VmafCudaState *shared;
    atomic_int started;
    atomic_int finished;
    atomic_int stop;
    int err;
} Load;

/* The first error of two calls: cleanup goes on after a failure without hiding
 * it, and a cleanup that fails on its own is reported. */
static CUresult first_error(CUresult earlier, CUresult later)
{
    return earlier != CUDA_SUCCESS ? earlier : later;
}

static CUresult load_round_trip(CUdeviceptr dev, void *host, CUstream stream,
                                const CudaFunctions *cu)
{
    CUresult res = cu->cuMemcpyHtoDAsync(dev, host, LOAD_BYTES, stream);
    if (res == CUDA_SUCCESS)
        res = cu->cuMemcpyDtoHAsync(host, dev, LOAD_BYTES, stream);
    if (res == CUDA_SUCCESS)
        res = cu->cuStreamSynchronize(stream);
    return res;
}

static CUresult free_load_buffers(const CudaFunctions *cu, CUstream stream, CUdeviceptr dev,
                                  void *host, CUresult res)
{
    if (stream)
        res = first_error(res, cu->cuStreamDestroy(stream));
    if (dev)
        res = first_error(res, cu->cuMemFree(dev));
    if (host)
        res = first_error(res, cu->cuMemFreeHost(host));
    return res;
}

static int load_copies(Load *load, const CudaFunctions *cu)
{
    void *host = NULL;
    CUdeviceptr dev = 0;
    CUstream stream = NULL;
    CUresult res = cu->cuMemHostAlloc(&host, LOAD_BYTES, 0);
    if (res == CUDA_SUCCESS)
        res = cu->cuMemAlloc(&dev, LOAD_BYTES);
    if (res == CUDA_SUCCESS)
        res = cu->cuStreamCreate(&stream, CU_STREAM_NON_BLOCKING);
    for (unsigned trip = 0; trip < LOAD_MAX_ROUND_TRIPS && res == CUDA_SUCCESS; trip++) {
        if (atomic_load_explicit(&load->stop, memory_order_acquire))
            break;
        res = load_round_trip(dev, host, stream, cu);
        if (trip == 0u && res == CUDA_SUCCESS)
            atomic_store_explicit(&load->started, 1, memory_order_release);
    }
    res = free_load_buffers(cu, stream, dev, host, res);
    return res == CUDA_SUCCESS ? 0 : -EIO;
}

static void *load_main(void *arg)
{
    Load *load = arg;
    const CudaFunctions *cu = load->shared->f;
    CUcontext ctx = NULL;
    if (cu->cuCtxCreate(&ctx, 0, load->shared->dev) != CUDA_SUCCESS) {
        load->err = -EIO;
    } else {
        load->err = load_copies(load, cu);
        const CUresult destroyed = cu->cuCtxDestroy(ctx);
        if (load->err == 0 && destroyed != CUDA_SUCCESS)
            load->err = -EIO;
    }
    atomic_store_explicit(&load->finished, 1, memory_order_release);
    return NULL;
}

static int pause_load_step(void)
{
#ifdef _WIN32
    return SleepEx(LOAD_WAIT_STEP_MS, FALSE) == 0 ? 0 : -EIO;
#else
    struct timespec pause = {.tv_sec = 0, .tv_nsec = (long)LOAD_WAIT_STEP_MS * 1000000L};
    for (unsigned restart = 0; restart <= 3u; restart++) {
        struct timespec rem = {0};
        if (nanosleep(&pause, &rem) == 0)
            return 0;
        if (errno != EINTR)
            return -EIO;
        pause = rem;
    }
    return -EINTR;
#endif
}

/* 1 once the load finished one round trip, 0 if the wait ended without one, or
 * a negative errno when the sleep itself failed. */
static int wait_for_load(const Load *load)
{
    for (unsigned step = 0; step < LOAD_WAIT_STEPS; step++) {
        if (atomic_load_explicit(&load->started, memory_order_acquire))
            return 1;
        if (atomic_load_explicit(&load->finished, memory_order_acquire))
            return atomic_load_explicit(&load->started, memory_order_acquire) != 0;
        const int err = pause_load_step();
        if (err != 0)
            return err;
    }
    return atomic_load_explicit(&load->started, memory_order_acquire) != 0;
}

static int score_rounds(const Job *single, Job *jobs, VmafCudaState *shared)
{
    int result = 0;
    for (unsigned r = 0; r < NUM_ROUNDS && result >= 0; r++) {
        if (run_round(jobs, shared) != 0)
            return -EAGAIN;
        for (unsigned t = 0; t < NUM_THREADS && result >= 0; t++) {
            if (jobs[t].err != 0) {
                result = jobs[t].err;
            } else {
                result += (int)count_differences(&single->scores, &jobs[t].scores, r, t);
            }
        }
    }
    return result;
}

/* Every round's instances against the single instance, beside the copy-engine
 * load; the number of scores that differ, or a negative error code. Sets
 * *load_copied when at least one load round trip finished before round 0. */
static int run_rounds(const Job *single, VmafCudaState *shared, int *load_copied)
{
    static Job jobs[NUM_THREADS];
    static Load load;
    *load_copied = 0;
    load.shared = shared;
    load.err = 0;
    atomic_init(&load.started, 0);
    atomic_init(&load.finished, 0);
    atomic_init(&load.stop, 0);
    pthread_t load_thread;
    if (pthread_create(&load_thread, NULL, load_main, &load) != 0)
        return -EAGAIN;
    int result = wait_for_load(&load);
    if (result > 0) {
        *load_copied = 1;
        result = score_rounds(single, jobs, shared);
    }
    atomic_store_explicit(&load.stop, 1, memory_order_release);
    if (pthread_join(load_thread, NULL) != 0)
        return result < 0 ? result : -EIO;
    return (result >= 0 && load.err != 0) ? load.err : result;
}

typedef enum { DEVICE_PRESENT, DEVICE_ABSENT, DEVICE_ERROR } DeviceProbe;

/* Absent: no driver library, or a driver that reports no device. Any other
 * driver error is an error, not a reason to skip. The probe calls the driver
 * itself because vmafx_cuda_driver() is NULL for every failed cuInit(). The
 * library stays loaded until the process ends. */
static DeviceProbe probe_cuda_device(void)
{
    static CudaFunctions *cu;
    if (cuda_load_functions(&cu, NULL) != 0 || !cu)
        return DEVICE_ABSENT;
    const char *call = "cuInit";
    int count = 0;
    CUresult res = cu->cuInit(0);
    if (res == CUDA_SUCCESS) {
        call = "cuDeviceGetCount";
        res = cu->cuDeviceGetCount(&count);
    }
    if ((int)res == VMAFX_CU_ERROR_NO_DEVICE)
        return DEVICE_ABSENT;
    if (res != CUDA_SUCCESS) {
        (void)fprintf(stderr, "\n  %s failed with %d\n", call, (int)res);
        return DEVICE_ERROR;
    }
    return count > 0 ? DEVICE_PRESENT : DEVICE_ABSENT;
}

/* Every score present at every frame, and within the parity tolerance of the
 * CPU extractors; the number of scores that fail. */
static unsigned check_reference(const Scores *cuda, const Scores *cpu)
{
    unsigned failures = 0;
    for (unsigned i = 0; i < NUM_FRAMES; i++) {
        for (unsigned k = 0; k < NUM_KEYS; k++) {
            const double a = cuda->value[i][k];
            const double b = cpu->value[i][k];
            const int ok = cuda->present[i][k] && cpu->present[i][k] &&
                           (CPU_TOLERANCE[k] > 0.0 ? fabs(a - b) <= CPU_TOLERANCE[k] :
                                                     vmaf_test_identical_f64(a, b));
            if (ok)
                continue;
            (void)fprintf(stderr, "\n  frame %u %s: cuda=%.17g (%s) cpu=%.17g (%s)", i, KEYS[k], a,
                          cuda->present[i][k] ? "present" : "absent", b,
                          cpu->present[i][k] ? "present" : "absent");
            failures++;
        }
    }
    return failures;
}

static char *check_concurrent(const Job *single, VmafCudaState *shared)
{
    int load_copied = 0;
    const int result = run_rounds(single, shared, &load_copied);
    if (result < 0) {
        (void)fprintf(stderr, "\n  a concurrent instance or the load failed with %d\n", result);
        return "a concurrent instance or the copy-engine load failed";
    }
    if (!load_copied)
        return "the copy-engine load never copied";
    if (result > 0) {
        (void)fprintf(stderr, "\n  %d scores differ or are absent\n", result);
        return "concurrent instances score differently from a single instance";
    }
    return NULL;
}

static char *test_concurrent_instances_score_frame_0_from_finished_tables(void)
{
    const DeviceProbe probe = probe_cuda_device();
    mu_assert("the CUDA driver failed while looking for a device", probe != DEVICE_ERROR);
    if (probe == DEVICE_ABSENT) {
        (void)fprintf(stderr, "[skip: no CUDA device] ");
        mu_skipped = 1;
        return NULL;
    }
    VmafCudaState *shared = NULL;
    VmafCudaConfiguration cuda_cfg = {0};
    mu_assert("vmaf_cuda_state_init failed with a CUDA device present",
              vmaf_cuda_state_init(&shared, cuda_cfg) == 0 && shared != NULL);

    static Job cpu;
    static Job single;
    cpu.backend = BACKEND_CPU;
    single.shared = shared;
    single.backend = BACKEND_CUDA;
    cpu.err = run_instance(&cpu);
    if (cpu.err == 0)
        (void)instance_main(&single);
    char *msg = NULL;
    if (cpu.err != 0) {
        (void)fprintf(stderr, "\n  CPU reference run failed with %d\n", cpu.err);
        msg = "the CPU reference run failed";
    } else if (single.err != 0) {
        (void)fprintf(stderr, "\n  single instance failed with %d\n", single.err);
        msg = "the single-instance reference run failed";
    } else if (check_reference(&single.scores, &cpu.scores) != 0) {
        msg = "the single CUDA instance does not match the CPU extractors";
    } else if (!(single.scores.value[0][KEY_CAMBI] > 0.0)) {
        msg = "the fixture shows CAMBI no banding";
    } else {
        msg = check_concurrent(&single, shared);
    }
    const int free_err = vmaf_cuda_state_free(shared);
    if (free_err != 0)
        (void)fprintf(stderr, "\n  vmaf_cuda_state_free failed with %d\n", free_err);
    return !msg && free_err != 0 ? "the shared CUDA state was not released" : msg;
}

char *run_tests(void)
{
    static const MuTest tests[] = {
        MU_TEST(test_concurrent_instances_score_frame_0_from_finished_tables),
    };
    return mu_run_table(tests, MU_TABLE_LEN(tests));
}

/* NOLINTEND(modernize-use-nullptr) */
