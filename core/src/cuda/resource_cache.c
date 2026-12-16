/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: EUPL-1.2
 *
 *  Process-wide CUDA resource cache; see resource_cache.h.
 */
#include "resource_cache.h"

#include "log.h"

#include <dlfcn.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define RESOURCE_CACHE_ENV "VMAFX_CUDA_RESOURCE_CACHE"
/* CUresult codes nv-codec-headers does not name. */
#define CACHE_INVALID_VALUE ((CUresult)1) /* CUDA_ERROR_INVALID_VALUE */
#define CACHE_OUT_OF_MEMORY ((CUresult)2) /* CUDA_ERROR_OUT_OF_MEMORY */
#define CACHE_FIRST_CAPACITY 64
/* Unused device (or pinned host) bytes the cache keeps. Past it, the unused
 * buffers returned longest ago go back to the driver until it holds again:
 * runs of one geometry reuse their buffers, and a server that scores many
 * geometries does not keep every geometry's set for good. (Until 2026-12-11 it
 * returned every unused buffer at 1 GiB, so a pass mixing sizes freed and
 * reallocated its buffers on most runs: 30 cuMemFree a run, each a device-wide
 * call that stalls the server's other runs. 3 GiB held a server at 21.6 GB with the
 * other caches and starved the card's other users, 2026-12-11: 1 GiB, oldest first.) */
#define CACHE_FREE_LIMIT ((size_t)1 << 30)
/* Below this much free device memory the cache keeps no unused device buffer.
 * A `vmaf --serve` server starts a run only while 1.5 GiB are free
 * (MIN_FREE_DEVICE_BYTES, tools/vmaf_serve.cpp); on a card another process
 * nearly fills, buffers it kept for reuse held its own next runs back
 * (2026-12-16: every run of a 3-client server beside a process leaving 2.5 GB
 * free waited 600 s after the first batch). Above that gate, so the cache
 * alone never keeps it shut. */
#define CACHE_PRESSURE_FREE_BYTES ((size_t)2 << 30)

/* cuMemGetInfo, which nv-codec-headers' loader does not load. */
typedef CUresult CUDAAPI tcuMemGetInfo_v2(size_t *free_bytes, size_t *total_bytes);

typedef enum ResourceKind {
    KIND_DEVICE,       /* cuMemAlloc: key bytes */
    KIND_DEVICE_PITCH, /* cuMemAllocPitch: key width, height, element */
    KIND_HOST,         /* cuMemHostAlloc: key bytes, flags */
    KIND_STREAM,       /* cuStreamCreate[WithPriority]: key flags, priority */
    KIND_EVENT,        /* cuEventCreate: key flags */
    KIND_MODULE,       /* cuModuleLoadData: key image; shared, never unloaded */
} ResourceKind;

/* The kinds a destroy entry point can be handed. */
typedef enum DestroyClass {
    DESTROY_DEVICE, /* cuMemFree: KIND_DEVICE or KIND_DEVICE_PITCH */
    DESTROY_HOST,
    DESTROY_STREAM,
    DESTROY_EVENT,
    DESTROY_MODULE,
} DestroyClass;

typedef struct ResourceKey {
    ResourceKind kind;
    uintptr_t a; /* bytes, width, flags, or the module image */
    size_t b;    /* height, priority (+ 1 when given), or host flags */
    unsigned c;  /* element size */
} ResourceKey;

/* One driver resource, live (`users` > 0) or kept for reuse. */
typedef struct ResourceEntry {
    ResourceKey key;
    uintptr_t handle;
    size_t pitch;
    unsigned users;
    uint64_t returned; /* clock at its last return; the trim frees the oldest first */
    bool quarantined;  /* returned by a context whose synchronisation failed: never reused */
} ResourceEntry;

static pthread_mutex_t cache_lock = PTHREAD_MUTEX_INITIALIZER;
/* This thread is closing a context whose synchronisation failed
 * (vmaf_cuda_resource_cache_quarantine_begin). */
static _Thread_local bool quarantining;
static pthread_once_t cache_once = PTHREAD_ONCE_INIT;
static bool cache_enabled;
static ResourceEntry *entries;
static uint64_t cache_clock;
static size_t n_entries;
static size_t cap_entries;

/* The driver's own entry points, from the first table installed. */
static struct {
    tcuMemAlloc_v2 *mem_alloc;
    tcuMemAllocPitch_v2 *mem_alloc_pitch;
    tcuMemFree_v2 *mem_free;
    tcuMemHostAlloc *mem_host_alloc;
    tcuMemFreeHost *mem_free_host;
    tcuStreamCreate *stream_create;
    tcuStreamCreateWithPriority *stream_create_with_priority;
    tcuStreamDestroy_v2 *stream_destroy;
    tcuEventCreate *event_create;
    tcuEventDestroy_v2 *event_destroy;
    tcuModuleLoadData *module_load_data;
    tcuModuleUnload *module_unload;
    tcuMemGetInfo_v2 *mem_get_info; /* NULL: no pressure check */
} real;

static void read_environment(void)
{
    const char *value = getenv(RESOURCE_CACHE_ENV);
    cache_enabled = value && strcmp(value, "1") == 0;
}

bool vmaf_cuda_resource_cache_enabled(void)
{
    (void)pthread_once(&cache_once, read_environment);
    return cache_enabled;
}

static bool same_key(const ResourceKey *x, const ResourceKey *y)
{
    return x->kind == y->kind && x->a == y->a && x->b == y->b && x->c == y->c;
}

/* An entry of `key` this request may use, marked used: a free one, or for a
 * module any one. NULL on a miss. Lock held. */
static ResourceEntry *take(const ResourceKey *key)
{
    for (size_t i = 0; i < n_entries; i++) {
        ResourceEntry *e = &entries[i];
        if (same_key(&e->key, key) && !e->quarantined &&
            (e->users == 0 || key->kind == KIND_MODULE)) {
            e->users++;
            return e;
        }
    }
    return NULL;
}

/* Records a new live resource; false if the table cannot grow. Lock held. */
static bool add(const ResourceKey *key, uintptr_t handle, size_t pitch)
{
    if (n_entries == cap_entries) {
        const size_t cap = cap_entries ? 2 * cap_entries : CACHE_FIRST_CAPACITY;
        ResourceEntry *grown = realloc(entries, cap * sizeof(*grown));
        if (!grown)
            return false;
        entries = grown;
        cap_entries = cap;
    }
    entries[n_entries++] =
        (ResourceEntry){.key = *key, .handle = handle, .pitch = pitch, .users = 1, .returned = 0, .quarantined = false};
    return true;
}

static bool in_class(ResourceKind kind, DestroyClass cls)
{
    switch (cls) {
    case DESTROY_DEVICE:
        return kind == KIND_DEVICE || kind == KIND_DEVICE_PITCH;
    case DESTROY_HOST:
        return kind == KIND_HOST;
    case DESTROY_STREAM:
        return kind == KIND_STREAM;
    case DESTROY_EVENT:
        return kind == KIND_EVENT;
    case DESTROY_MODULE:
        return kind == KIND_MODULE;
    }
    return false;
}

/* A destroy of `handle`: CUDA_SUCCESS once it is back in the cache, an error
 * for a second destroy of a cached resource (some unwinding paths do so and
 * ignore the driver's error; passing it on would release what the cache
 * hands out), or `unknown` for a resource the cache never saw. */
static void trim(bool host);

static CUresult give_back(DestroyClass cls, uintptr_t handle, bool *unknown)
{
    CUresult res = CACHE_INVALID_VALUE;
    *unknown = true;
    pthread_mutex_lock(&cache_lock);
    for (size_t i = 0; i < n_entries; i++) {
        ResourceEntry *e = &entries[i];
        if (e->handle != handle || !in_class(e->key.kind, cls))
            continue;
        *unknown = false;
        if (e->users > 0) {
            e->users--;
            e->returned = ++cache_clock;
            res = CUDA_SUCCESS;
        }
        if (quarantining && e->key.kind != KIND_MODULE)
            e->quarantined = true; /* kept and recognised, never handed out or freed */
        if (cls == DESTROY_DEVICE || cls == DESTROY_HOST)
            trim(cls == DESTROY_HOST);
        break;
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

/* Bytes an entry holds (0 for streams, events and modules). */
static size_t entry_bytes(const ResourceEntry *e)
{
    switch (e->key.kind) {
    case KIND_DEVICE:
    case KIND_HOST:
        return (size_t)e->key.a;
    case KIND_DEVICE_PITCH:
        return e->pitch * e->key.b;
    default:
        return 0;
    }
}

/* How many unused bytes of `host` memory (or device memory) the cache keeps:
 * CACHE_FREE_LIMIT, or none of device memory while the device has less than
 * CACHE_PRESSURE_FREE_BYTES free (the closing context is current). */
static size_t unused_limit(bool host)
{
    size_t free_bytes = 0;
    size_t total_bytes = 0;
    if (!host && real.mem_get_info &&
        real.mem_get_info(&free_bytes, &total_bytes) == CUDA_SUCCESS &&
        free_bytes < CACHE_PRESSURE_FREE_BYTES)
        return 0;
    return CACHE_FREE_LIMIT;
}

/* When the unused buffers of `host` memory (or device memory) pass
 * unused_limit(), return the ones returned longest ago to the driver until
 * they are under it. Lock held. A buffer is unused only after its context
 * synchronised (vmaf_close), so freeing it is safe. */
static bool is_buffer(ResourceKind kind)
{
    return kind == KIND_DEVICE || kind == KIND_DEVICE_PITCH || kind == KIND_HOST;
}

static void trim(bool host)
{
    size_t unused = 0;
    for (size_t i = 0; i < n_entries; i++) {
        const ResourceEntry *e = &entries[i];
        if (is_buffer(e->key.kind) && e->users == 0 && !e->quarantined &&
            (e->key.kind == KIND_HOST) == host)
            unused += entry_bytes(e);
    }
    const size_t limit = unused ? unused_limit(host) : CACHE_FREE_LIMIT;
    while (unused > limit) {
        size_t oldest = n_entries;
        for (size_t i = 0; i < n_entries; i++) {
            const ResourceEntry *e = &entries[i];
            if (is_buffer(e->key.kind) && e->users == 0 && !e->quarantined &&
                (e->key.kind == KIND_HOST) == host &&
                (oldest == n_entries || e->returned < entries[oldest].returned))
                oldest = i;
        }
        if (oldest == n_entries)
            break;
        ResourceEntry *e = &entries[oldest];
        unused -= entry_bytes(e);
        const CUresult freed = host ? real.mem_free_host((void *)e->handle) :
                                      real.mem_free((CUdeviceptr)e->handle);
        if (freed != CUDA_SUCCESS) /* still the driver's: out of circulation all the same */
            vmaf_log(VMAF_LOG_LEVEL_WARNING,
                     "CUDA resource cache: freeing an unused %s buffer failed (%d); it is no "
                     "longer handed out\n",
                     host ? "pinned" : "device", (int)freed);
        entries[oldest] = entries[--n_entries];
    }
}

/* ---- Creation ------------------------------------------------------------ */

static CUresult CUDAAPI cached_mem_alloc(CUdeviceptr *dptr, size_t bytes)
{
    const ResourceKey key = {.kind = KIND_DEVICE, .a = bytes};
    pthread_mutex_lock(&cache_lock);
    const ResourceEntry *hit = take(&key);
    CUresult res = CUDA_SUCCESS;
    if (hit) {
        *dptr = (CUdeviceptr)hit->handle;
    } else {
        res = real.mem_alloc(dptr, bytes);
        if (res == CUDA_SUCCESS && !add(&key, (uintptr_t)*dptr, 0)) {
            (void)real.mem_free(*dptr);
            res = CACHE_OUT_OF_MEMORY;
        }
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

static CUresult CUDAAPI cached_mem_alloc_pitch(CUdeviceptr *dptr, size_t *pitch, size_t width,
                                               size_t height, unsigned element)
{
    const ResourceKey key = {.kind = KIND_DEVICE_PITCH, .a = width, .b = height, .c = element};
    pthread_mutex_lock(&cache_lock);
    const ResourceEntry *hit = take(&key);
    CUresult res = CUDA_SUCCESS;
    if (hit) {
        *dptr = (CUdeviceptr)hit->handle;
        *pitch = hit->pitch;
    } else {
        res = real.mem_alloc_pitch(dptr, pitch, width, height, element);
        if (res == CUDA_SUCCESS && !add(&key, (uintptr_t)*dptr, *pitch)) {
            (void)real.mem_free(*dptr);
            res = CACHE_OUT_OF_MEMORY;
        }
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

static CUresult CUDAAPI cached_mem_host_alloc(void **pp, size_t bytes, unsigned flags)
{
    const ResourceKey key = {.kind = KIND_HOST, .a = bytes, .b = flags};
    pthread_mutex_lock(&cache_lock);
    const ResourceEntry *hit = take(&key);
    CUresult res = CUDA_SUCCESS;
    if (hit) {
        *pp = (void *)hit->handle;
    } else {
        res = real.mem_host_alloc(pp, bytes, flags);
        if (res == CUDA_SUCCESS && !add(&key, (uintptr_t)*pp, 0)) {
            (void)real.mem_free_host(*pp);
            res = CACHE_OUT_OF_MEMORY;
        }
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

/* A stream of `flags` and, if `has_priority`, `priority`. */
static CUresult cached_stream(CUstream *stream, unsigned flags, bool has_priority, int priority)
{
    const ResourceKey key = {.kind = KIND_STREAM,
                             .a = flags,
                             .b = has_priority ? (size_t)(uint32_t)priority + 1u : 0u};
    pthread_mutex_lock(&cache_lock);
    const ResourceEntry *hit = take(&key);
    CUresult res = CUDA_SUCCESS;
    if (hit) {
        *stream = (CUstream)hit->handle;
    } else {
        res = has_priority ? real.stream_create_with_priority(stream, flags, priority) :
                             real.stream_create(stream, flags);
        if (res == CUDA_SUCCESS && !add(&key, (uintptr_t)*stream, 0)) {
            (void)real.stream_destroy(*stream);
            res = CACHE_OUT_OF_MEMORY;
        }
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

static CUresult CUDAAPI cached_stream_create(CUstream *stream, unsigned flags)
{
    return cached_stream(stream, flags, false, 0);
}

static CUresult CUDAAPI cached_stream_create_with_priority(CUstream *stream, unsigned flags,
                                                           int priority)
{
    return cached_stream(stream, flags, true, priority);
}

static CUresult CUDAAPI cached_event_create(CUevent *event, unsigned flags)
{
    const ResourceKey key = {.kind = KIND_EVENT, .a = flags};
    pthread_mutex_lock(&cache_lock);
    const ResourceEntry *hit = take(&key);
    CUresult res = CUDA_SUCCESS;
    if (hit) {
        *event = (CUevent)hit->handle;
    } else {
        res = real.event_create(event, flags);
        if (res == CUDA_SUCCESS && !add(&key, (uintptr_t)*event, 0)) {
            (void)real.event_destroy(*event);
            res = CACHE_OUT_OF_MEMORY;
        }
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

static CUresult CUDAAPI cached_module_load_data(CUmodule *module, const void *image)
{
    const ResourceKey key = {.kind = KIND_MODULE, .a = (uintptr_t)image};
    pthread_mutex_lock(&cache_lock);
    const ResourceEntry *hit = take(&key);
    CUresult res = CUDA_SUCCESS;
    if (hit) {
        *module = (CUmodule)hit->handle;
    } else {
        res = real.module_load_data(module, image);
        if (res == CUDA_SUCCESS && !add(&key, (uintptr_t)*module, 0)) {
            (void)real.module_unload(*module);
            res = CACHE_OUT_OF_MEMORY;
        }
    }
    pthread_mutex_unlock(&cache_lock);
    return res;
}

/* ---- Destruction ----------------------------------------------------------- */

static CUresult CUDAAPI cached_mem_free(CUdeviceptr dptr)
{
    bool unknown = false;
    const CUresult res = give_back(DESTROY_DEVICE, (uintptr_t)dptr, &unknown);
    return unknown ? real.mem_free(dptr) : res;
}

static CUresult CUDAAPI cached_mem_free_host(void *p)
{
    bool unknown = false;
    const CUresult res = give_back(DESTROY_HOST, (uintptr_t)p, &unknown);
    return unknown ? real.mem_free_host(p) : res;
}

static CUresult CUDAAPI cached_stream_destroy(CUstream stream)
{
    bool unknown = false;
    const CUresult res = give_back(DESTROY_STREAM, (uintptr_t)stream, &unknown);
    return unknown ? real.stream_destroy(stream) : res;
}

static CUresult CUDAAPI cached_event_destroy(CUevent event)
{
    bool unknown = false;
    const CUresult res = give_back(DESTROY_EVENT, (uintptr_t)event, &unknown);
    return unknown ? real.event_destroy(event) : res;
}

static CUresult CUDAAPI cached_module_unload(CUmodule module)
{
    bool unknown = false;
    const CUresult res = give_back(DESTROY_MODULE, (uintptr_t)module, &unknown);
    return unknown ? real.module_unload(module) : res;
}

bool vmaf_cuda_fault_close_sync(void)
{
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    static long calls;
    const char *v = getenv("VMAFX_FAULT");
    const char *at = v ? strstr(v, "close_sync") : NULL;
    if (!at)
        return false;
    const long n = at[strlen("close_sync")] == ':' ? strtol(at + strlen("close_sync") + 1, NULL, 10) : 1;
    pthread_mutex_lock(&lock);
    const bool fire = ++calls == n;
    pthread_mutex_unlock(&lock);
    return fire;
}

void vmaf_cuda_resource_cache_quarantine_begin(void)
{
    vmaf_log(VMAF_LOG_LEVEL_WARNING, "CUDA resource cache: a context's synchronisation failed; the "
                                     "resources it returns are quarantined\n");
    quarantining = true;
}

void vmaf_cuda_resource_cache_quarantine_end(void) { quarantining = false; }

void vmaf_cuda_resource_cache_install(CudaFunctions *f)
{
    if (!f || !vmaf_cuda_resource_cache_enabled())
        return;
    pthread_mutex_lock(&cache_lock);
    if (!real.mem_alloc) {
        real.mem_alloc = f->cuMemAlloc;
        real.mem_alloc_pitch = f->cuMemAllocPitch;
        real.mem_free = f->cuMemFree;
        real.mem_host_alloc = f->cuMemHostAlloc;
        real.mem_free_host = f->cuMemFreeHost;
        real.stream_create = f->cuStreamCreate;
        real.stream_create_with_priority = f->cuStreamCreateWithPriority;
        real.stream_destroy = f->cuStreamDestroy;
        real.event_create = f->cuEventCreate;
        real.event_destroy = f->cuEventDestroy;
        real.module_load_data = f->cuModuleLoadData;
        real.module_unload = f->cuModuleUnload;
        /* The driver is loaded (the table came from it): only looked up, and
         * kept open for the process. memcpy: ISO C has no object-to-function
         * pointer conversion. */
        void *const driver = dlopen("libcuda.so.1", RTLD_NOW | RTLD_NOLOAD);
        void *const mem_get_info = driver ? dlsym(driver, "cuMemGetInfo_v2") : NULL;
        if (mem_get_info)
            memcpy(&real.mem_get_info, &mem_get_info, sizeof(real.mem_get_info));
    }
    pthread_mutex_unlock(&cache_lock);
    f->cuMemAlloc = cached_mem_alloc;
    f->cuMemAllocPitch = cached_mem_alloc_pitch;
    f->cuMemFree = cached_mem_free;
    f->cuMemHostAlloc = cached_mem_host_alloc;
    f->cuMemFreeHost = cached_mem_free_host;
    f->cuStreamCreate = cached_stream_create;
    f->cuStreamCreateWithPriority = cached_stream_create_with_priority;
    f->cuStreamDestroy = cached_stream_destroy;
    f->cuEventCreate = cached_event_create;
    f->cuEventDestroy = cached_event_destroy;
    f->cuModuleLoadData = cached_module_load_data;
    f->cuModuleUnload = cached_module_unload;
}
