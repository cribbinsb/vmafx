/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * Shared scoring server for the vmaf CLI; see vmaf_serve.h.
 *
 * Wire format on an abstract AF_UNIX stream socket ("\0" + NAME):
 *   client -> server: uint32 argc, uint32 bytes, then `bytes` of argv strings,
 *                     each NUL-terminated; the run's input descriptors travel
 *                     as SCM_RIGHTS on the header message, and argument
 *                     "vmaf-serve-input:K" stands for the K-th of them. After
 *                     the inputs comes the client's working directory (a
 *                     directory descriptor; clients before generation 11 send
 *                     none), against which the run resolves relative paths.
 *   server -> client: int32 messages: MESSAGE_HEARTBEAT while the run waits
 *                     or makes progress, then its exit status (>= 0).
 *   A header with argc 0 is a control request: the second word is its code,
 *   with no reply. 1: drain, followed by the sender's uint32 generation
 *   (VMAF_SERVE_GENERATION). Builds before generations send no generation
 *   (their drain is ignored) and ignore it themselves (so a newer build's
 *   drain still retires them).
 * An abstract name needs no file and disappears with the server.
 *
 * Why the inputs travel as descriptors and through a relay (2026-11-14): the
 * server used to open the client's FIFOs by path, on the run's thread. A run
 * whose client had gone (its point torn down while the run queued) then
 * blocked for ever in open(), because the FIFO's writer was gone too, and
 * kept its slot; once every slot of a server was held like that, every
 * later run queued for ever and the whole pool wedged silently. Now the
 * client opens its inputs (it lives and dies with its point), and the server
 * relays each one into a pipe of its own that the scorer reads. The relay
 * sees every byte, so it can tell a dead client or a stalled run, and end the
 * scorer's input to free the slot.
 *
 * Why drains carry a generation (2026-11-14): a process of an older nceval
 * tree drained the newer pool (any build other than its own counted as
 * "other"), so every job of the current tree failed as retired. A server now
 * honours a drain only from a strictly newer generation: draining is one way.
 */
#include "vmaf_serve.h"

#include <algorithm>
#include <atomic>
#include <cstddef>
#include <cerrno>
#include <climits>
#include <chrono>
#include <condition_variable>
#include <mutex>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>
#include <thread>
#include <vector>

#include <dlfcn.h>
#include <fcntl.h>
#include <poll.h>
#include <sched.h>
#include <signal.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

namespace
{

using Clock = std::chrono::steady_clock;

constexpr int DEFAULT_IDLE_SECONDS = 60;
/* No run for this long: the server gives back what it keeps between runs (idle_fn). */
constexpr int IDLE_RELEASE_SECONDS = 10;
/* Jobs scored at once; later ones wait for a free slot. A server holds
 * ~0.5 GB plus ~0.2 GB per live 720p job (~0.4 GB at 1080p), at most 1 GiB
 * each of unused cached device and pinned buffers (CACHE_FREE_LIMIT,
 * src/cuda/resource_cache.c), 1 GiB of idle input buffers and 32 idle
 * decoder sessions (tools/vmaf_device_pool.h,
 * vmaf_nvdec.cpp), besides the reference cache (VMAFX_REFERENCE_CACHE_MIB). */
constexpr int DEFAULT_MAX_JOBS = 6;
/* A job starts only while the device has this much memory free, so a busy
 * card (other jobs, other users) makes jobs wait instead of failing. */
constexpr size_t MIN_FREE_DEVICE_BYTES = (size_t)1536 << 20;
constexpr int MEMORY_WAIT_SECONDS = 600;
constexpr int MEMORY_POLL_MS = 250;
/* How long a retired server keeps its name (and refuses jobs). */
constexpr int RETIRED_SECONDS = 6 * 3600;
/* Control request codes (a header with argc 0). */
/* Followed by the sender's generation; honoured only from a newer one. */
constexpr uint32_t CONTROL_DRAIN = 1;
constexpr uint32_t GENERATION = VMAF_SERVE_GENERATION;
constexpr int32_t STATUS_RETIRED = VMAF_SERVE_STATUS_RETIRED;
constexpr int32_t STATUS_NO_MEMORY = VMAF_SERVE_STATUS_NO_MEMORY;
constexpr int32_t STATUS_STALLED = VMAF_SERVE_STATUS_STALLED;
/* Server -> client: "still alive", never a status (statuses are >= 0). */
constexpr int32_t MESSAGE_HEARTBEAT = -1;
constexpr int CONNECT_RETRY_MS = 20;
constexpr int SERVER_START_TIMEOUT_MS = 30000;
constexpr uint32_t MAX_ARGV_BYTES = 1u << 20;
constexpr uint32_t MAX_ARGC = 4096;
/* A run has a reference and a distorted input; a few spare. */
constexpr size_t MAX_INPUTS = 4;
/* Descriptors a request may carry: its inputs and the client's directory. */
constexpr size_t MAX_PASSED_FDS = MAX_INPUTS + 1;
const std::string INPUT_TOKEN = "vmaf-serve-input:";
/* Larger than one 8-bit 1080p frame's luma, so a writer of whole frames
 * blocks far less often than with the default 64 KiB pipe. */
constexpr int INPUT_PIPE_BYTES = 1 << 20;
/* At most this much per splice(): one pipe's worth. */
constexpr size_t RELAY_CHUNK_BYTES = INPUT_PIPE_BYTES;
/* A waiting or progressing run tells its client this often that it lives. */
constexpr int HEARTBEAT_SECONDS = 5;
/* A running job whose inputs move no byte for this long is abandoned (status
 * 88). The longest legitimate gap is the producer's: the encoder's start-up
 * plus its first frame (lookahead included), or one frame of a slow anchor,
 * a few seconds at 1080p on a loaded machine. Three minutes is a wide margin
 * over that and still turns a deadlock into an error within minutes. */
constexpr int RUN_STALL_SECONDS = 180;
/* A client that hears nothing (no heartbeat, no status) from its server for
 * this long gives up (status 88): the server itself is wedged. Longer than
 * RUN_STALL_SECONDS plus a heartbeat, so a stalled run's own, clearer verdict
 * from the server arrives first. */
constexpr int CLIENT_STALL_SECONDS = 240;
/* A request arrives in one go; a client that stops half-way, or trickles it,
 * must not hold the accept loop: the whole request has this long. */
constexpr int REQUEST_TIMEOUT_SECONDS = 5;

/* Where a server publishes its state (`nceval gpu-status`). */
std::string server_status_path(const char *name)
{
    return std::string("/tmp/vmaf-serve-") + name + ".status";
}

std::string server_status_path(const std::string &name)
{
    return server_status_path(name.c_str());
}

/* Where a server writes the jobs' diagnostics (they share one stderr). */
std::string server_log_path(const char *name)
{
    return std::string("/tmp/vmaf-serve-") + name + ".log";
}

/* A status file in /tmp, truncated, for writing. Never through a symlink:
 * another user could plant one at the predictable name to have the server
 * write over a file of its owner. */
FILE *open_status_file(const std::string &path)
{
    const int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (fd < 0)
        return nullptr;
    FILE *f = fdopen(fd, "w");
    if (!f)
        close(fd);
    return f;
}

socklen_t socket_address(const char *name, sockaddr_un *addr)
{
    std::memset(addr, 0, sizeof(*addr));
    addr->sun_family = AF_UNIX;
    const size_t len = std::min(std::strlen(name), sizeof(addr->sun_path) - 2);
    std::memcpy(addr->sun_path + 1, name, len); /* sun_path[0] = 0: abstract */
    return (socklen_t)(offsetof(sockaddr_un, sun_path) + 1 + len);
}

bool write_all(int fd, const void *data, size_t len)
{
    const char *p = static_cast<const char *>(data);
    while (len) {
        const ssize_t n = write(fd, p, len);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        p += n;
        len -= (size_t)n;
    }
    return true;
}

bool read_all(int fd, void *data, size_t len)
{
    char *p = static_cast<char *>(data);
    while (len) {
        const ssize_t n = read(fd, p, len);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        p += n;
        len -= (size_t)n;
    }
    return true;
}

/* True when the other end of `fd` runs as our user. The name is abstract, so
 * any local user may bind or connect to it: a server serves only its own
 * user, and a client passes its inputs only to its own user's server. */
bool peer_is_own_user(int fd)
{
    ucred peer = {};
    socklen_t len = sizeof(peer);
    return getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &len) == 0 && peer.uid == geteuid();
}

/* Accepts the next connection from our own user; -1 if there was none or it
 * came from another user (closed). */
int accept_own_user(int listener)
{
    const int conn = accept4(listener, nullptr, nullptr, SOCK_CLOEXEC);
    if (conn < 0 || peer_is_own_user(conn))
        return conn;
    (void)std::fprintf(stderr, "vmaf --serve: refused a connection from another user\n");
    close(conn);
    return -1;
}

/* read_all() that gives up at `deadline`, however the bytes trickle in. */
bool read_all_by(int fd, void *data, size_t len, Clock::time_point deadline)
{
    char *p = static_cast<char *>(data);
    while (len) {
        const auto left =
            std::chrono::duration_cast<std::chrono::milliseconds>(deadline - Clock::now());
        if (left.count() <= 0)
            return false;
        pollfd pfd = {fd, POLLIN, 0};
        const int ready = poll(&pfd, 1, (int)left.count());
        if (ready < 0 && errno == EINTR)
            continue;
        if (ready <= 0)
            return false;
        const ssize_t n = read(fd, p, len);
        if (n < 0 && (errno == EINTR || errno == EAGAIN))
            continue;
        if (n <= 0)
            return false;
        p += n;
        len -= (size_t)n;
    }
    return true;
}

void close_fd(int *fd)
{
    if (*fd >= 0)
        close(*fd);
    *fd = -1;
}

/* ---- Server ----------------------------------------------------------------- */

struct Job {
    int conn = -1;
    std::vector<int> inputs;
    /* The client's working directory, or -1 (a client before generation 11:
     * the server's own). */
    int cwd = -1;
    std::vector<std::string> args;
    /* Who asked and for what, taken when the request arrives (`describe_job`): the
     * connection is closed early on a stall or disconnect, and the relays rewrite
     * passed inputs to /dev/fd/N, so neither can be read back at a failure. */
    ucred peer = {};
    std::string described;
};

/* What a connection asked for. */
enum class Request { Job, Drain, RefusedDrain, Invalid };

/* A control request's body. Drains are one way: only a newer generation
 * may retire this server. */
Request receive_control(int conn, uint32_t code, Clock::time_point deadline)
{
    if (code != CONTROL_DRAIN)
        return Request::Invalid;
    uint32_t generation = 0;
    if (!read_all_by(conn, &generation, sizeof(generation), deadline)) {
        (void)std::fprintf(stderr, "vmaf --serve: ignored a drain from a build without a "
                                   "generation (older than generation %u)\n",
                           GENERATION);
        return Request::RefusedDrain;
    }
    if (generation > GENERATION)
        return Request::Drain;
    (void)std::fprintf(stderr, "vmaf --serve: refused a drain from generation %u (ours: %u); "
                               "only a newer build may drain this one\n",
                       generation, GENERATION);
    return Request::RefusedDrain;
}

/* Header plus the passed descriptors. A header with argc 0 is a control
 * request whose code is in the second word. The whole request must arrive
 * within REQUEST_TIMEOUT_SECONDS: the header's receive is bounded by the
 * connection's SO_RCVTIMEO (set to it on accept), the rest by the deadline. */
Request receive_request(int conn, Job *job)
{
    const auto deadline = Clock::now() + std::chrono::seconds(REQUEST_TIMEOUT_SECONDS);
    uint32_t header[2] = {0, 0};
    alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int) * MAX_PASSED_FDS)];
    iovec iov = {header, sizeof(header)};
    msghdr msg = {};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = control;
    msg.msg_controllen = sizeof(control);
    const ssize_t got = recvmsg(conn, &msg, MSG_CMSG_CLOEXEC | MSG_WAITALL);
    for (cmsghdr *c = CMSG_FIRSTHDR(&msg); c; c = CMSG_NXTHDR(&msg, c)) {
        if (c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS)
            continue;
        const size_t count = (c->cmsg_len - CMSG_LEN(0)) / sizeof(int);
        for (size_t i = 0; i < count; i++) {
            int fd = -1;
            std::memcpy(&fd, CMSG_DATA(c) + i * sizeof(int), sizeof(int));
            job->inputs.push_back(fd);
        }
    }
    /* An input is a FIFO or a client's stdin, never a directory: a directory
     * passed last is the client's working directory. */
    struct stat last = {};
    if (!job->inputs.empty() && fstat(job->inputs.back(), &last) == 0 && S_ISDIR(last.st_mode)) {
        job->cwd = job->inputs.back();
        job->inputs.pop_back();
    }
    if (got != (ssize_t)sizeof(header) || (msg.msg_flags & MSG_CTRUNC))
        return Request::Invalid;
    const uint32_t argc = header[0];
    const uint32_t bytes = header[1];
    if (argc == 0)
        return receive_control(conn, bytes, deadline);
    if (argc > MAX_ARGC || bytes > MAX_ARGV_BYTES)
        return Request::Invalid;
    std::string blob(bytes, '\0');
    if (!read_all_by(conn, blob.data(), bytes, deadline))
        return Request::Invalid;
    for (size_t at = 0; at < blob.size() && job->args.size() < argc;) {
        const size_t end = blob.find('\0', at);
        if (end == std::string::npos)
            return Request::Invalid;
        job->args.emplace_back(blob, at, end - at);
        at = end + 1;
    }
    return job->args.size() == argc ? Request::Job : Request::Invalid;
}

void close_job_inputs(Job *job)
{
    for (int &fd : job->inputs)
        close_fd(&fd);
    close_fd(&job->cwd);
}

/* Moves the calling thread (a run's scorer) into the client's working
 * directory, so the run's relative paths (-o, --model path=, ...) mean what
 * they mean to the client. The thread first takes a working directory of its
 * own (unshare(CLONE_FS)): the server's other threads, and its other runs,
 * keep theirs. */
bool enter_client_directory(int cwd)
{
    if (cwd < 0)
        return true;
    if (unshare(CLONE_FS) != 0 || fchdir(cwd) != 0) {
        (void)std::fprintf(stderr, "vmaf --serve: cannot enter the client's directory: %s\n",
                           std::strerror(errno));
        return false;
    }
    return true;
}

void reply(int conn, int32_t status)
{
    (void)send(conn, &status, sizeof(status), MSG_NOSIGNAL);
    close(conn);
}

/* False once the client is gone. It sends nothing after its request, so a
 * readable socket means it hung up. */
bool client_alive(int conn)
{
    pollfd pfd = {conn, POLLIN | POLLRDHUP, 0};
    return poll(&pfd, 1, 0) == 0;
}

/* "Still alive" to a waiting client; false once it is gone. */
bool send_heartbeat(int conn)
{
    const int32_t message = MESSAGE_HEARTBEAT;
    return client_alive(conn) &&
           send(conn, &message, sizeof(message), MSG_NOSIGNAL | MSG_DONTWAIT) ==
               (ssize_t)sizeof(message);
}

/* Free device memory, from the already loaded driver: a job starts only
 * while the card has room for it (other jobs and other users included). */
class DeviceMemory {
  public:
    DeviceMemory()
    {
        void *cuda = dlopen("libcuda.so.1", RTLD_NOW);
        if (!cuda)
            return;
        auto sym = [&](const char *n) { return dlsym(cuda, n); };
        using Init = int (*)(unsigned);
        using DeviceGet = int (*)(int *, int);
        using Retain = int (*)(void **, int);
        const auto init = reinterpret_cast<Init>(sym("cuInit"));
        const auto device_get = reinterpret_cast<DeviceGet>(sym("cuDeviceGet"));
        const auto retain = reinterpret_cast<Retain>(sym("cuDevicePrimaryCtxRetain"));
        push_ = reinterpret_cast<Push>(sym("cuCtxPushCurrent_v2"));
        pop_ = reinterpret_cast<Pop>(sym("cuCtxPopCurrent_v2"));
        info_ = reinterpret_cast<Info>(sym("cuMemGetInfo_v2"));
        int device = 0;
        if (init && device_get && retain && push_ && pop_ && info_ && init(0) == 0 &&
            device_get(&device, 0) == 0 && retain(&ctx_, device) == 0)
            ok_ = true;
    }

    /* Free bytes on the device, or SIZE_MAX when unknown. */
    size_t free_bytes()
    {
        if (!ok_ || push_(ctx_) != 0)
            return SIZE_MAX;
        size_t free_bytes = 0;
        size_t total = 0;
        const int res = info_(&free_bytes, &total);
        void *popped = nullptr;
        (void)pop_(&popped);
        return res == 0 ? free_bytes : SIZE_MAX;
    }

  private:
    using Push = int (*)(void *);
    using Pop = int (*)(void **);
    using Info = int (*)(size_t *, size_t *);
    bool ok_ = false;
    void *ctx_ = nullptr;
    Push push_ = nullptr;
    Pop pop_ = nullptr;
    Info info_ = nullptr;
};

/* How a queued job's wait for a slot ended. */
enum class Admission { Run, Drained, ClientGone };

/* The server's state, also published as JSON in its status file for
 * `nceval gpu-status`. */
class ServerState {
  public:
    ServerState(const char *name, int max_jobs) : name_(name), max_jobs_(max_jobs)
    {
        started_ = std::time(nullptr);
        idle_since_ = started_;
        publish_locked();
    }

    /* A job was accepted; it waits for a slot on its own thread
     * (`begin_job`). Counted here, on the accepting thread, so the server
     * never looks idle while a job's thread is starting. */
    void enqueue()
    {
        const std::lock_guard<std::mutex> hold(lock_);
        waiting_++;
        publish_locked();
    }

    /* Waits for a slot, telling the client every HEARTBEAT_SECONDS that it
     * waits, and gives up when the server drains or the client is gone. */
    Admission begin_job(int conn)
    {
        std::unique_lock<std::mutex> hold(lock_);
        Admission admission = Admission::Run;
        auto beat = Clock::now();
        while (running_ >= max_jobs_ && !draining_) {
            (void)freed_.wait_until(hold, beat + std::chrono::seconds(HEARTBEAT_SECONDS));
            if (Clock::now() - beat < std::chrono::seconds(HEARTBEAT_SECONDS))
                continue;
            beat = Clock::now();
            if (!send_heartbeat(conn)) {
                admission = Admission::ClientGone;
                break;
            }
        }
        if (draining_)
            admission = Admission::Drained;
        waiting_--;
        if (admission == Admission::Run)
            running_++;
        publish_locked();
        return admission;
    }

    void end_job(bool ok)
    {
        {
            const std::lock_guard<std::mutex> hold(lock_);
            running_--;
            (ok ? done_ : failed_)++;
            if (running_ == 0)
                idle_since_ = std::time(nullptr);
            publish_locked();
        }
        freed_.notify_all();
    }

    void drain()
    {
        {
            const std::lock_guard<std::mutex> hold(lock_);
            draining_ = true;
            publish_locked();
        }
        freed_.notify_all();
    }

    bool draining()
    {
        const std::lock_guard<std::mutex> hold(lock_);
        return draining_;
    }

    int running()
    {
        const std::lock_guard<std::mutex> hold(lock_);
        return running_ + waiting_;
    }

    /* Every running job waits for device memory: nothing of the server is
     * scoring, so what it keeps is all idle. */
    bool none_scoring()
    {
        const std::lock_guard<std::mutex> hold(lock_);
        return running_ == memory_waits_;
    }

    void set_waiting_for_memory(int delta)
    {
        const std::lock_guard<std::mutex> hold(lock_);
        memory_waits_ += delta;
        publish_locked();
    }

    void count_stalled()
    {
        const std::lock_guard<std::mutex> hold(lock_);
        stalled_++;
        publish_locked();
    }

  private:
    void publish_locked()
    {
        const std::string path = server_status_path(name_);
        const std::string tmp = path + ".tmp";
        FILE *f = open_status_file(tmp);
        if (!f)
            return;
        char self[PATH_MAX] = {};
        (void)!readlink("/proc/self/exe", self, sizeof(self) - 1);
        (void)std::fprintf(f,
                           "{\"name\": \"%s\", \"pid\": %d, \"tool\": \"%s\", \"state\": \"%s\", "
                           "\"running\": %d, \"waiting\": %d, \"waiting_for_memory\": %d, "
                           "\"max_jobs\": %d, \"done\": %ld, \"failed\": %ld, \"stalled\": %ld, "
                           "\"started\": %ld, \"idle_since\": %ld, \"generation\": %u}\n",
                           name_.c_str(), (int)getpid(), self, draining_ ? "draining" : "serving",
                           running_, waiting_, memory_waits_, max_jobs_, done_, failed_, stalled_,
                           (long)started_, running_ ? 0L : (long)idle_since_, GENERATION);
        (void)std::fclose(f);
        (void)std::rename(tmp.c_str(), path.c_str());
    }

    std::string name_;
    int max_jobs_;
    std::mutex lock_;
    std::condition_variable freed_;
    int running_ = 0;
    int waiting_ = 0;
    int memory_waits_ = 0;
    long done_ = 0;
    long failed_ = 0;
    long stalled_ = 0;
    bool draining_ = false;
    std::time_t started_;
    std::time_t idle_since_;
};

/* How a wait before the run ended. */
enum class MemoryWait { Ready, TimedOut, ClientGone };

/* Waits until the device has MIN_FREE_DEVICE_BYTES free, with heartbeats. */
/* While runs wait for device memory and none is scoring, the server's own
 * idle holdings (reference cache, decoder sessions, input pools) are counted
 * as used by the device like anyone else's, and nothing releases them: the
 * idle release needs a server with no run, and waiting runs count. On a card
 * another process nearly fills, the runs then waited for memory the server
 * itself held (2026-12-16: every run of a 3-client server beside a process
 * leaving 2.5 GB free waited 600 s after the first batch). So the waiters
 * release everything not in use, one waiter at a time and at most once every
 * IDLE_RELEASE_SECONDS for the server; memory held by other processes is
 * still waited for. */
void release_for_waiting_runs(VmafServeIdleFn idle_fn, ServerState *state)
{
    static std::mutex releasing;
    static Clock::time_point next_release; /* guarded by `releasing` */
    if (!idle_fn || !state->none_scoring())
        return;
    const std::unique_lock<std::mutex> hold(releasing, std::try_to_lock);
    if (!hold.owns_lock() || Clock::now() < next_release)
        return; /* another waiter is releasing, or did lately */
    next_release = Clock::now() + std::chrono::seconds(IDLE_RELEASE_SECONDS);
    const bool released = idle_fn(true);
    (void)std::fprintf(stderr, "vmaf --serve: runs wait for device memory and none is scoring: "
                               "released the server's idle holdings%s\n",
                       released ? "" : " (incomplete: the context push failed)");
}

MemoryWait wait_for_memory(DeviceMemory *memory, ServerState *state, int conn,
                           VmafServeIdleFn idle_fn)
{
    if (memory->free_bytes() >= MIN_FREE_DEVICE_BYTES)
        return MemoryWait::Ready;
    state->set_waiting_for_memory(1);
    const auto deadline = Clock::now() + std::chrono::seconds(MEMORY_WAIT_SECONDS);
    auto beat = Clock::now();
    MemoryWait result = MemoryWait::TimedOut;
    while (Clock::now() < deadline) {
        release_for_waiting_runs(idle_fn, state);
        if (memory->free_bytes() >= MIN_FREE_DEVICE_BYTES) {
            result = MemoryWait::Ready;
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(MEMORY_POLL_MS));
        if (Clock::now() - beat >= std::chrono::seconds(HEARTBEAT_SECONDS)) {
            beat = Clock::now();
            if (!send_heartbeat(conn)) {
                result = MemoryWait::ClientGone;
                break;
            }
        }
    }
    state->set_waiting_for_memory(-1);
    return result;
}

/* One of the run's inputs, copied by splice() from the client's descriptor
 * into a pipe the scorer reads as /dev/fd/<read end>. */
struct RelayedInput {
    int source = -1;
    int pipe_read = -1;
    int pipe_write = -1;
    /* Waiting for room in the pipe (the scorer is behind), not for data. */
    bool want_room = false;
    bool ended = false;
};

/* Why a relay stopped. */
enum class RelayEnd { ScorerDone, ClientGone, Stalled, Failed };

/* Pipes for every passed input; the job's tokens become their read ends. */
bool start_relays(Job *job, std::vector<RelayedInput> *relays)
{
    for (int &source : job->inputs) {
        RelayedInput relay;
        int ends[2];
        if (pipe2(ends, O_CLOEXEC) != 0)
            return false;
        relay.pipe_read = ends[0];
        relay.pipe_write = ends[1];
        relay.source = source;
        source = -1; /* owned by the relay now */
        (void)fcntl(relay.pipe_write, F_SETPIPE_SZ, INPUT_PIPE_BYTES);
        (void)fcntl(relay.pipe_write, F_SETFL, O_NONBLOCK);
        (void)fcntl(relay.source, F_SETFL, fcntl(relay.source, F_GETFL) | O_NONBLOCK);
        relays->push_back(relay);
    }
    for (auto &arg : job->args) {
        if (arg.compare(0, INPUT_TOKEN.size(), INPUT_TOKEN) != 0)
            continue;
        const size_t index = std::strtoul(arg.c_str() + INPUT_TOKEN.size(), nullptr, 10);
        if (index >= relays->size())
            return false;
        arg = "/dev/fd/" + std::to_string((*relays)[index].pipe_read);
    }
    return true;
}

void close_relays(std::vector<RelayedInput> *relays)
{
    for (auto &relay : *relays) {
        close_fd(&relay.source);
        close_fd(&relay.pipe_read);
        close_fd(&relay.pipe_write);
    }
}

/* Moves what one input has into its pipe; false on an I/O error. */
bool relay_step(RelayedInput *relay, bool *progressed)
{
    if (relay->want_room) {
        relay->want_room = false; /* room appeared: try the input again */
        return true;
    }
    const ssize_t n = splice(relay->source, nullptr, relay->pipe_write, nullptr, RELAY_CHUNK_BYTES,
                             SPLICE_F_MOVE | SPLICE_F_NONBLOCK);
    if (n > 0) {
        *progressed = true;
    } else if (n == 0) {
        /* The input's writer closed it: the scorer sees the end once it has
         * read the pipe. */
        relay->ended = true;
        close_fd(&relay->pipe_write);
        close_fd(&relay->source);
    } else if (errno == EAGAIN) {
        /* The input had data (poll said so): the pipe is full. */
        relay->want_room = true;
    } else if (errno != EINTR) {
        return false;
    }
    return true;
}

/* Runs the relays until the scorer finishes (`scorer_done` readable), the
 * client goes, or no byte moves for RUN_STALL_SECONDS, heartbeating the
 * client while bytes move. Waiting for data and waiting for room are polled
 * separately, so a full pipe never spins. */
RelayEnd relay_inputs(int conn, int scorer_done, std::vector<RelayedInput> *relays)
{
    auto progress = Clock::now();
    auto beat = Clock::now();
    bool moved_since_beat = false;
    for (;;) {
        std::vector<pollfd> fds = {{scorer_done, POLLIN, 0}, {conn, POLLIN | POLLRDHUP, 0}};
        std::vector<RelayedInput *> polled;
        for (auto &relay : *relays) {
            if (relay.ended)
                continue;
            fds.push_back(relay.want_room ? pollfd{relay.pipe_write, POLLOUT, 0}
                                          : pollfd{relay.source, POLLIN, 0});
            polled.push_back(&relay);
        }
        const int ready = poll(fds.data(), fds.size(), HEARTBEAT_SECONDS * 1000);
        if (ready < 0 && errno != EINTR)
            return RelayEnd::Failed;
        if (fds[0].revents)
            return RelayEnd::ScorerDone;
        if (fds[1].revents)
            return RelayEnd::ClientGone;
        bool progressed = false;
        for (size_t i = 0; i < polled.size(); i++) {
            if (fds[i + 2].revents && !relay_step(polled[i], &progressed))
                return RelayEnd::Failed;
        }
        const auto now = Clock::now();
        /* Once every input has ended, only the scorer's own work is left. */
        const bool inputs_ended = polled.empty();
        if (progressed || inputs_ended) {
            progress = now;
            moved_since_beat = true;
        }
        if (now - progress > std::chrono::seconds(RUN_STALL_SECONDS))
            return RelayEnd::Stalled;
        if (moved_since_beat && now - beat >= std::chrono::seconds(HEARTBEAT_SECONDS)) {
            beat = now;
            moved_since_beat = false;
            if (!send_heartbeat(conn))
                return RelayEnd::ClientGone;
        }
    }
}

/* Runs the scorer on its own thread while this one relays its inputs. A run
 * that is abandoned (client gone, stalled) gets its inputs ended, so the
 * scorer stops at once and the slot is freed when it has. */
int32_t run_scorer(Job *job, VmafServeJobFn fn, ServerState *state, bool *answered,
                   std::string *why)
{
    std::vector<RelayedInput> relays;
    if (!start_relays(job, &relays)) {
        close_relays(&relays);
        (void)std::fprintf(stderr, "vmaf --serve: could not set up the run's inputs\n");
        *why = "its inputs could not be set up";
        return EXIT_FAILURE;
    }
    const int scorer_done = eventfd(0, EFD_CLOEXEC);
    if (scorer_done < 0) {
        close_relays(&relays);
        *why = std::string("no event descriptor for the scorer: ") + std::strerror(errno);
        return EXIT_FAILURE;
    }
    std::vector<char *> argv;
    for (auto &arg : job->args)
        argv.push_back(arg.data());
    argv.push_back(nullptr);
    std::atomic<int> status{EXIT_FAILURE};
    std::atomic<bool> abandoned{false};
    std::thread scorer([&] {
        if (enter_client_directory(job->cwd))
            status = fn((int)job->args.size(), argv.data(), &abandoned);
        const uint64_t one = 1;
        (void)!write(scorer_done, &one, sizeof(one));
    });
    const RelayEnd end = relay_inputs(job->conn, scorer_done, &relays);
    int32_t result = EXIT_FAILURE;
    if (end != RelayEnd::ScorerDone) {
        /* Before the answer, so the client's retry never races this run's report. */
        abandoned = true;
        /* End the scorer's inputs: it reads to their end and stops. */
        for (auto &relay : relays) {
            close_fd(&relay.pipe_write);
            close_fd(&relay.source);
        }
        if (end == RelayEnd::Stalled) {
            (void)std::fprintf(stderr,
                               "vmaf --serve: a run's inputs moved no byte for %d s; "
                               "abandoned (status %d)\n",
                               RUN_STALL_SECONDS, STATUS_STALLED);
            state->count_stalled();
            result = STATUS_STALLED;
            *why = "its inputs moved no byte for " + std::to_string(RUN_STALL_SECONDS) + " s";
        } else if (end == RelayEnd::ClientGone) {
            (void)std::fprintf(stderr, "vmaf --serve: a run's client went away; abandoned\n");
            *why = "its client went away";
        } else {
            (void)std::fprintf(stderr, "vmaf --serve: relaying a run's input failed: %s\n",
                               std::strerror(errno));
            *why = std::string("relaying its input failed: ") + std::strerror(errno);
        }
        /* Answer now: the client must not wait on a scorer we gave up on. */
        reply(job->conn, result);
        *answered = true;
    }
    scorer.join();
    close(scorer_done);
    close_relays(&relays);
    if (!*answered && status.load() != EXIT_SUCCESS)
        *why = "the scorer failed (its own message precedes this line)";
    return *answered ? result : status.load();
}

/* The client's credentials and the inputs a run names, while the connection and
 * the passed descriptors are still the request's own: a passed input (INPUT_TOKEN)
 * is named by the file its descriptor refers to. */
void describe_job(Job *job)
{
    socklen_t len = sizeof(job->peer);
    if (getsockopt(job->conn, SOL_SOCKET, SO_PEERCRED, &job->peer, &len) != 0)
        job->peer = {};
    std::string out;
    for (size_t i = 0; i + 1 < job->args.size(); i++) {
        const std::string &a = job->args[i];
        if (a != "-r" && a != "--reference" && a != "-d" && a != "--distorted" &&
            a != "--distorted-codec" && a != "--frame_cnt" && a != "-w" && a != "-h")
            continue;
        std::string value = job->args[i + 1];
        if (value.compare(0, INPUT_TOKEN.size(), INPUT_TOKEN) == 0) {
            const size_t index = std::strtoul(value.c_str() + INPUT_TOKEN.size(), nullptr, 10);
            char target[PATH_MAX] = {};
            const std::string link = "/proc/self/fd/" +
                                     std::to_string(index < job->inputs.size() ? job->inputs[index] : -1);
            if (readlink(link.c_str(), target, sizeof(target) - 1) > 0)
                value = target;
        }
        out += " " + a + " " + value;
    }
    job->described = out;
}

/* One line in the server log for every run that did not succeed: when, why, its
 * exit status, which client (pid, uid, taken when the request arrived) and the
 * inputs it named. The scorer's own messages share the log without a run's name,
 * so a failure is never anonymous only through this line (owner, 2026-12-11). */
void log_failed_job(const Job &job, int32_t status, const std::string &why)
{
    static std::atomic<unsigned long> failures{0};
    const std::time_t now = std::time(nullptr);
    std::tm local = {};
    char when[32] = {};
    if (localtime_r(&now, &local))
        (void)std::strftime(when, sizeof(when), "%Y-%m-%dT%H:%M:%S", &local);
    (void)std::fprintf(stderr,
                       "vmaf --serve: %s FAILED run #%lu: %s; exit status %d; client pid %d uid %d;"
                       "%s\n",
                       when, ++failures, why.c_str(), (int)status, (int)job.peer.pid,
                       (int)job.peer.uid, job.described.c_str());
}

void serve_job(Job job, VmafServeJobFn fn, VmafServeIdleFn idle_fn, ServerState *state,
               DeviceMemory *memory)
{
    describe_job(&job);
    const Admission admission = state->begin_job(job.conn);
    if (admission != Admission::Run) {
        close_job_inputs(&job);
        if (admission == Admission::Drained)
            reply(job.conn, STATUS_RETIRED);
        else
            close(job.conn);
        return;
    }
    int32_t status = STATUS_NO_MEMORY;
    bool answered = false;
    std::string why;
    const MemoryWait memory_wait = wait_for_memory(memory, state, job.conn, idle_fn);
    if (memory_wait == MemoryWait::Ready) {
        status = run_scorer(&job, fn, state, &answered, &why);
    } else if (memory_wait == MemoryWait::TimedOut) {
        (void)std::fprintf(stderr, "vmaf --serve: no %zu MiB of device memory free for %d s\n",
                           MIN_FREE_DEVICE_BYTES >> 20, MEMORY_WAIT_SECONDS);
        why = "no device memory came free";
    } else {
        status = EXIT_FAILURE;
        why = "its client went away while it waited for device memory";
    }
    if (status != EXIT_SUCCESS)
        log_failed_job(job, status, why);
    close_job_inputs(&job);
    if (!answered)
        reply(job.conn, status);
    state->end_job(status == EXIT_SUCCESS);
}

/* A retired server's last form: no CUDA, no memory. It keeps the name, so
 * clients of a build that is no longer the default fail with a clear
 * message instead of starting the old server again. */
int serve_retired(const char *name, int listener)
{
    (void)signal(SIGPIPE, SIG_IGN);
    const auto until = Clock::now() + std::chrono::seconds(RETIRED_SECONDS);
    const std::string status = server_status_path(name);
    if (FILE *f = open_status_file(status)) {
        (void)std::fprintf(f, "{\"name\": \"%s\", \"pid\": %d, \"state\": \"retired\", "
                           "\"generation\": %u}\n",
                           name, (int)getpid(), GENERATION);
        (void)std::fclose(f);
    }
    while (Clock::now() < until) {
        pollfd pfd = {listener, POLLIN, 0};
        if (poll(&pfd, 1, 1000) <= 0)
            continue;
        const int conn = accept_own_user(listener);
        if (conn < 0)
            continue;
        const timeval timeout = {REQUEST_TIMEOUT_SECONDS, 0};
        (void)setsockopt(conn, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        Job job;
        const Request request = receive_request(conn, &job);
        close_job_inputs(&job);
        if (request == Request::Job)
            reply(conn, STATUS_RETIRED);
        else
            close(conn);
    }
    (void)std::remove(status.c_str());
    return EXIT_SUCCESS;
}

/* Re-executes this server as its retired form on the same listening socket. */
[[noreturn]] void become_retired(const char *name, int listener)
{
    char self[PATH_MAX] = {};
    if (readlink("/proc/self/exe", self, sizeof(self) - 1) > 0) {
        (void)fcntl(listener, F_SETFD, 0); /* keep it across exec */
        const std::string fd = std::to_string(listener);
        execl(self, self, "--serve-retired", name, fd.c_str(), (char *)nullptr);
    }
    _exit(EXIT_FAILURE);
}

} // namespace

int vmaf_serve_retired_main(int argc, char *argv[])
{
    if (argc < 4)
        return EXIT_FAILURE;
    return serve_retired(argv[2], std::atoi(argv[3]));
}

int vmaf_serve_main(int argc, char *argv[], VmafServeJobFn job_fn, VmafServeStartFn start_fn,
                    VmafServeIdleFn idle_fn)
{
    if (argc < 3) {
        (void)fprintf(stderr, "usage: %s --serve NAME [IDLE_SECONDS [MAX_JOBS]]\n", argv[0]);
        return EXIT_FAILURE;
    }
    const char *name = argv[2];
    const int idle_seconds = argc > 3 ? std::atoi(argv[3]) : DEFAULT_IDLE_SECONDS;
    const int max_jobs = argc > 4 ? std::max(1, std::atoi(argv[4])) : DEFAULT_MAX_JOBS;
    (void)signal(SIGPIPE, SIG_IGN);
    /* Runs reuse each other's CUDA buffers, streams, events and modules
     * instead of creating and destroying them under the driver's context
     * locks (src/cuda/resource_cache.h). */
    (void)setenv("VMAFX_CUDA_RESOURCE_CACHE", "1", 0);

    const int listener = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    sockaddr_un addr;
    const socklen_t addr_len = socket_address(name, &addr);
    if (listener < 0 || bind(listener, (sockaddr *)&addr, addr_len) != 0) {
        /* Another server owns the name: it serves our clients. */
        return errno == EADDRINUSE ? EXIT_SUCCESS : EXIT_FAILURE;
    }
    if (listen(listener, 128) != 0)
        return EXIT_FAILURE;
    /* Only the owner of the name writes its log; never through a symlink
     * (open_status_file). */
    const int log_fd = open(server_log_path(name).c_str(),
                            O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (log_fd >= 0) {
        dup2(log_fd, STDOUT_FILENO);
        dup2(log_fd, STDERR_FILENO);
        close(log_fd);
    }
    if (start_fn)
        start_fn();
    DeviceMemory memory;
    ServerState state(name, max_jobs);

    auto idle_since = Clock::now(); /* the last job ended: governs the release and the exit */
    auto next_release = idle_since; /* a failed release is retried no earlier than this */
    bool released = true;           /* nothing kept yet */
    for (;;) {
        pollfd pfd = {listener, POLLIN, 0};
        const int ready = poll(&pfd, 1, 1000);
        if (ready < 0 && errno != EINTR)
            return EXIT_FAILURE;
        if (ready <= 0) {
            if (state.running() > 0) {
                idle_since = Clock::now();
                released = false;
            } else if (!released && idle_fn &&
                       Clock::now() - idle_since > std::chrono::seconds(IDLE_RELEASE_SECONDS) &&
                       Clock::now() >= next_release) {
                /* A server idle between passes gives the card back to its other
                 * users down to a bounded floor (2026-12-11: a server holding 21.6 GB
                 * starved them). */
                released = idle_fn(false);
                if (released) {
                    (void)std::fprintf(stderr, "vmaf --serve: idle for %d s: released the pools, "
                                               "decoder sessions and reference cache to their "
                                               "floor\n",
                                       IDLE_RELEASE_SECONDS);
                } else { /* retried later; the exit deadline still runs from the last job */
                    next_release = Clock::now() + std::chrono::seconds(IDLE_RELEASE_SECONDS);
                    (void)std::fprintf(stderr, "vmaf --serve: idle release incomplete; retrying "
                                               "in %d s\n",
                                       IDLE_RELEASE_SECONDS);
                }
            } else if (state.draining()) {
                become_retired(name, listener);
            } else if (Clock::now() - idle_since > std::chrono::seconds(idle_seconds)) {
                (void)std::remove(server_status_path(name).c_str());
                return EXIT_SUCCESS;
            }
            continue;
        }
        const int conn = accept_own_user(listener);
        if (conn < 0)
            continue;
        const timeval timeout = {REQUEST_TIMEOUT_SECONDS, 0};
        (void)setsockopt(conn, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        Job job;
        job.conn = conn;
        const Request request = receive_request(conn, &job);
        if (request != Request::Job) {
            close_job_inputs(&job);
            close(conn);
            if (request == Request::Drain)
                state.drain();
            continue;
        }
        /* The accept loop never waits for a slot: each job waits on its
         * own thread, heartbeating, so drain requests and dead clients are
         * seen while the server is full. */
        state.enqueue();
        idle_since = Clock::now();
        released = false; /* this job may fill the caches, however short it is */
        std::thread(serve_job, std::move(job), job_fn, idle_fn, &state, &memory).detach();
    }
}

/* ---- Client ----------------------------------------------------------------- */

namespace
{

/* connect_server(): nothing listens on the name. */
constexpr int NO_SERVER = -1;
/* connect_server(): another user's process holds the name. */
constexpr int FOREIGN_SERVER = -2;

/* A connection to our own user's server NAME, or NO_SERVER / FOREIGN_SERVER. */
int connect_server(const char *name)
{
    const int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return NO_SERVER;
    sockaddr_un addr;
    const socklen_t len = socket_address(name, &addr);
    if (connect(fd, (sockaddr *)&addr, len) != 0) {
        close(fd);
        return NO_SERVER;
    }
    if (!peer_is_own_user(fd)) {
        (void)fprintf(stderr, "vmaf: server \"%s\" belongs to another user; not used\n", name);
        close(fd);
        return FOREIGN_SERVER;
    }
    return fd;
}

/* Detached `vmaf --serve NAME`; the server sends its output to its log
 * (server_log_path) once it owns the name. */
void start_server(const char *self, const char *name)
{
    const pid_t pid = fork();
    if (pid != 0) {
        if (pid > 0)
            (void)waitpid(pid, nullptr, 0); /* reaps the intermediate child */
        return;
    }
    if (fork() != 0)
        _exit(0);
    (void)setsid();
    const int null_fd = open("/dev/null", O_RDWR);
    if (null_fd >= 0) {
        dup2(null_fd, STDIN_FILENO);
        dup2(null_fd, STDOUT_FILENO);
        dup2(null_fd, STDERR_FILENO);
    }
    execl(self, self, "--serve", name, (char *)nullptr);
    _exit(127);
}

/* input_descriptor(): the argument is not an input; pass it as it is. */
constexpr int NOT_AN_INPUT = -1;
/* input_descriptor(): the argument names a FIFO that could not be opened. */
constexpr int INPUT_OPEN_FAILED = -2;

/* The descriptor to pass for argument `arg`: /dev/stdin, or a FIFO opened
 * here without waiting for its writer (the server's relay waits for data
 * instead, and can give up); otherwise NOT_AN_INPUT or INPUT_OPEN_FAILED. */
int input_descriptor(const std::string &arg)
{
    if (arg == "/dev/stdin")
        return STDIN_FILENO;
    struct stat st = {};
    if (stat(arg.c_str(), &st) != 0 || !S_ISFIFO(st.st_mode))
        return NOT_AN_INPUT;
    const int fd = open(arg.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    return fd >= 0 ? fd : INPUT_OPEN_FAILED;
}

/* Sends the job: arguments with input tokens, the inputs as SCM_RIGHTS. */
bool send_job(int conn, int argc, char *argv[], const char *name)
{
    std::vector<int> inputs;
    std::vector<std::string> input_args;
    std::string blob = std::string(argv[0]) + '\0';
    for (int i = 3; i < argc; i++) {
        std::string arg = argv[i];
        const auto known = std::find(input_args.begin(), input_args.end(), arg);
        if (known != input_args.end()) {
            arg = INPUT_TOKEN + std::to_string(known - input_args.begin());
        } else if (inputs.size() < MAX_INPUTS) {
            const int fd = input_descriptor(arg);
            if (fd == INPUT_OPEN_FAILED) {
                (void)fprintf(stderr, "vmaf --via-server: cannot open input %s: %s\n", argv[i],
                              std::strerror(errno));
                return false;
            }
            if (fd != NOT_AN_INPUT) {
                inputs.push_back(fd);
                input_args.push_back(arg);
                arg = INPUT_TOKEN + std::to_string(inputs.size() - 1);
            }
        }
        blob += arg + '\0';
    }
    /* Our working directory, last: the server resolves the run's relative
     * paths against it. */
    const int cwd = open(".", O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (cwd < 0) {
        (void)fprintf(stderr, "vmaf --via-server: cannot open the working directory: %s\n",
                      std::strerror(errno));
        return false;
    }
    std::vector<int> passed = inputs;
    passed.push_back(cwd);
    const uint32_t header[2] = {(uint32_t)(argc - 2), (uint32_t)blob.size()};
    alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int) * MAX_PASSED_FDS)] = {};
    iovec iov = {const_cast<uint32_t *>(header), sizeof(header)};
    msghdr msg = {};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = control;
    msg.msg_controllen = CMSG_SPACE(sizeof(int) * passed.size());
    cmsghdr *c = CMSG_FIRSTHDR(&msg);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(sizeof(int) * passed.size());
    std::memcpy(CMSG_DATA(c), passed.data(), sizeof(int) * passed.size());
    const bool sent = sendmsg(conn, &msg, MSG_NOSIGNAL) == (ssize_t)sizeof(header) &&
                      write_all(conn, blob.data(), blob.size());
    /* The server holds its own copies; ours of the FIFOs and the directory
     * are not needed. */
    for (const int fd : passed) {
        if (fd != STDIN_FILENO)
            close(fd);
    }
    if (!sent)
        (void)fprintf(stderr, "vmaf --via-server: could not send the job to \"%s\"\n", name);
    return sent;
}

} // namespace

int vmaf_serve_client_main(int argc, char *argv[])
{
    if (argc < 3) {
        (void)fprintf(stderr, "usage: %s --via-server NAME <vmaf arguments>\n", argv[0]);
        return EXIT_FAILURE;
    }
    const char *name = argv[2];
    int conn = connect_server(name);
    if (conn == NO_SERVER) {
        char self[PATH_MAX] = {};
        if (readlink("/proc/self/exe", self, sizeof(self) - 1) <= 0) {
            (void)fprintf(stderr, "vmaf --via-server: cannot find this program's path\n");
            return EXIT_FAILURE;
        }
        start_server(self, name);
        for (int waited = 0; conn == NO_SERVER && waited < SERVER_START_TIMEOUT_MS;
             waited += CONNECT_RETRY_MS) {
            std::this_thread::sleep_for(std::chrono::milliseconds(CONNECT_RETRY_MS));
            conn = connect_server(name);
        }
        if (conn == NO_SERVER) {
            (void)fprintf(stderr, "vmaf --via-server: no server \"%s\" (see %s)\n", name,
                          server_log_path(name).c_str());
            return EXIT_FAILURE;
        }
    }
    if (conn < 0)
        return EXIT_FAILURE;
    if (!send_job(conn, argc, argv, name))
        return EXIT_FAILURE;

    /* Heartbeats while the run waits or progresses, then its status. Our
     * stdin stays open but unread: the server relays it. */
    int32_t status = EXIT_FAILURE;
    for (;;) {
        pollfd pfd = {conn, POLLIN, 0};
        const int ready = poll(&pfd, 1, CLIENT_STALL_SECONDS * 1000);
        if (ready < 0 && errno == EINTR)
            continue;
        if (ready == 0) {
            (void)fprintf(stderr,
                          "vmaf --via-server: server \"%s\" sent nothing for %d s (no heartbeat, "
                          "no result): it is wedged; run abandoned (see %s)\n",
                          name, CLIENT_STALL_SECONDS, server_log_path(name).c_str());
            return STATUS_STALLED;
        }
        int32_t message = EXIT_FAILURE;
        if (ready < 0 || !read_all(conn, &message, sizeof(message))) {
            (void)fprintf(stderr,
                          "vmaf --via-server: server \"%s\" ended during the job (see %s)\n", name,
                          server_log_path(name).c_str());
            return EXIT_FAILURE;
        }
        if (message != MESSAGE_HEARTBEAT) {
            status = message;
            break;
        }
    }
    close(conn);
    if (status == STATUS_RETIRED) {
        (void)fprintf(stderr,
                      "vmaf --via-server: server \"%s\" is retired: a newer VMAFx build is the "
                      "default; restart this run on the current nceval\n",
                      name);
        return status;
    }
    if (status == STATUS_NO_MEMORY) {
        (void)fprintf(stderr, "vmaf --via-server: the GPU had no free memory for this run for %d s\n",
                      MEMORY_WAIT_SECONDS);
        return status;
    }
    if (status == STATUS_STALLED) {
        (void)fprintf(stderr,
                      "vmaf --via-server: server \"%s\" abandoned the run: its inputs moved no "
                      "byte for %d s (a stalled producer or a deadlock; see %s)\n",
                      name, RUN_STALL_SECONDS, server_log_path(name).c_str());
        return status;
    }
    if (status != EXIT_SUCCESS) {
        (void)fprintf(stderr, "vmaf --via-server: the job failed (exit %d); its messages are in %s\n",
                      status, server_log_path(name).c_str());
    }
    return status;
}

int vmaf_serve_generation_main()
{
    (void)std::printf("%u\n", GENERATION);
    return EXIT_SUCCESS;
}

int vmaf_serve_drain_main(int argc, char *argv[])
{
    if (argc < 3) {
        (void)fprintf(stderr, "usage: %s --drain-server NAME\n", argv[0]);
        return EXIT_FAILURE;
    }
    const int conn = connect_server(argv[2]);
    if (conn < 0)
        return EXIT_FAILURE; /* no such server, or another user's */
    const uint32_t request[3] = {0, CONTROL_DRAIN, GENERATION};
    const bool sent = write_all(conn, request, sizeof(request));
    close(conn);
    return sent ? EXIT_SUCCESS : EXIT_FAILURE;
}
