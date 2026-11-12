/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * Shared scoring server for the vmaf CLI; see vmaf_serve.h.
 *
 * Wire format on an abstract AF_UNIX stream socket ("\0" + NAME):
 *   client -> server: uint32 argc, uint32 bytes, then `bytes` of argv strings,
 *                     each NUL-terminated; the client's stdin travels as one
 *                     SCM_RIGHTS descriptor on the header message.
 *   server -> client: int32 exit status when the job has finished.
 *   A header with argc 0 is a control request: the second word is its code
 *   (1: drain), with no reply.
 * The server substitutes "/dev/fd/<received fd>" for every "/dev/stdin" in
 * argv. An abstract name needs no file and disappears with the server.
 */
#include "vmaf_serve.h"

#include <algorithm>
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
#include <signal.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

namespace
{

constexpr int DEFAULT_IDLE_SECONDS = 60;
/* Jobs scored at once; later ones wait for a free slot. A server holds
 * ~0.5 GB plus ~0.2 GB per live 720p job (~0.4 GB at 1080p) and at most
 * 1 GiB of unused cached buffers (src/cuda/resource_cache.h): with 6 jobs
 * at most ~4 GB, whatever its clients do. */
constexpr int DEFAULT_MAX_JOBS = 6;
/* A job starts only while the device has this much memory free, so a busy
 * card (other jobs, other users) makes jobs wait instead of failing. */
constexpr size_t MIN_FREE_DEVICE_BYTES = (size_t)1536 << 20;
constexpr int MEMORY_WAIT_SECONDS = 600;
constexpr int MEMORY_POLL_MS = 250;
/* How long a retired server keeps its name (and refuses jobs). */
constexpr int RETIRED_SECONDS = 6 * 3600;
/* Control request codes (a header with argc 0). */
constexpr uint32_t CONTROL_DRAIN = 1;
constexpr int32_t STATUS_RETIRED = VMAF_SERVE_STATUS_RETIRED;
constexpr int32_t STATUS_NO_MEMORY = VMAF_SERVE_STATUS_NO_MEMORY;
constexpr int CONNECT_RETRY_MS = 20;
constexpr int SERVER_START_TIMEOUT_MS = 30000;
constexpr uint32_t MAX_ARGV_BYTES = 1u << 20;
constexpr uint32_t MAX_ARGC = 4096;
/* Larger than one 8-bit 1080p frame's luma, so a writer of whole frames
 * blocks far less often than with the default 64 KiB pipe. */
constexpr int INPUT_PIPE_BYTES = 1 << 20;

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

/* ---- Server ----------------------------------------------------------------- */

struct Job {
    int conn = -1;
    int input = -1;
    std::vector<std::string> args;
};

/* What a connection asked for. */
enum class Request { Job, Drain, Invalid };

/* Header plus the passed descriptor. A header with argc 0 is a control
 * request whose code is in the second word. */
Request receive_request(int conn, Job *job)
{
    uint32_t header[2] = {0, 0};
    alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int))];
    iovec iov = {header, sizeof(header)};
    msghdr msg = {};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = control;
    msg.msg_controllen = sizeof(control);
    if (recvmsg(conn, &msg, MSG_CMSG_CLOEXEC | MSG_WAITALL) != (ssize_t)sizeof(header))
        return Request::Invalid;
    for (cmsghdr *c = CMSG_FIRSTHDR(&msg); c; c = CMSG_NXTHDR(&msg, c)) {
        if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS)
            std::memcpy(&job->input, CMSG_DATA(c), sizeof(int));
    }
    const uint32_t argc = header[0];
    const uint32_t bytes = header[1];
    if (argc == 0)
        return bytes == CONTROL_DRAIN ? Request::Drain : Request::Invalid;
    if (argc > MAX_ARGC || bytes > MAX_ARGV_BYTES)
        return Request::Invalid;
    std::string blob(bytes, '\0');
    if (!read_all(conn, blob.data(), bytes))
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

void reply(int conn, int32_t status)
{
    (void)write_all(conn, &status, sizeof(status));
    close(conn);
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

    /* Waits for a slot; false when the server drains instead. */
    bool begin_job()
    {
        std::unique_lock<std::mutex> hold(lock_);
        waiting_++;
        publish_locked();
        freed_.wait(hold, [&] { return running_ < max_jobs_ || draining_; });
        waiting_--;
        if (draining_) {
            publish_locked();
            return false;
        }
        running_++;
        publish_locked();
        return true;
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

    void set_waiting_for_memory(int delta)
    {
        const std::lock_guard<std::mutex> hold(lock_);
        memory_waits_ += delta;
        publish_locked();
    }

  private:
    void publish_locked()
    {
        const std::string path = server_status_path(name_);
        const std::string tmp = path + ".tmp";
        FILE *f = std::fopen(tmp.c_str(), "w");
        if (!f)
            return;
        char self[PATH_MAX] = {};
        (void)!readlink("/proc/self/exe", self, sizeof(self) - 1);
        (void)std::fprintf(f,
                           "{\"name\": \"%s\", \"pid\": %d, \"tool\": \"%s\", \"state\": \"%s\", "
                           "\"running\": %d, \"waiting\": %d, \"waiting_for_memory\": %d, "
                           "\"max_jobs\": %d, \"done\": %ld, \"failed\": %ld, \"started\": %ld, "
                           "\"idle_since\": %ld}\n",
                           name_.c_str(), (int)getpid(), self, draining_ ? "draining" : "serving",
                           running_, waiting_, memory_waits_, max_jobs_, done_, failed_,
                           (long)started_, running_ ? 0L : (long)idle_since_);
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
    bool draining_ = false;
    std::time_t started_;
    std::time_t idle_since_;
};

/* Waits until the device has MIN_FREE_DEVICE_BYTES free; false on timeout. */
bool wait_for_memory(DeviceMemory *memory, ServerState *state)
{
    if (memory->free_bytes() >= MIN_FREE_DEVICE_BYTES)
        return true;
    state->set_waiting_for_memory(1);
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(MEMORY_WAIT_SECONDS);
    bool ok = false;
    while (!ok && std::chrono::steady_clock::now() < deadline) {
        std::this_thread::sleep_for(std::chrono::milliseconds(MEMORY_POLL_MS));
        ok = memory->free_bytes() >= MIN_FREE_DEVICE_BYTES;
    }
    state->set_waiting_for_memory(-1);
    return ok;
}

void run_job(Job job, VmafServeJobFn fn, ServerState *state, DeviceMemory *memory)
{
    if (job.input >= 0) {
        (void)fcntl(job.input, F_SETPIPE_SZ, INPUT_PIPE_BYTES);
        const std::string input_path = "/dev/fd/" + std::to_string(job.input);
        for (auto &arg : job.args) {
            if (arg == "/dev/stdin")
                arg = input_path;
        }
    }
    int status = STATUS_NO_MEMORY;
    if (wait_for_memory(memory, state)) {
        std::vector<char *> argv;
        for (auto &arg : job.args)
            argv.push_back(arg.data());
        argv.push_back(nullptr);
        status = fn((int)job.args.size(), argv.data());
    } else {
        (void)std::fprintf(stderr, "vmaf --serve: no %zu MiB of device memory free for %d s\n",
                           MIN_FREE_DEVICE_BYTES >> 20, MEMORY_WAIT_SECONDS);
    }
    if (job.input >= 0)
        close(job.input);
    reply(job.conn, status);
    state->end_job(status == EXIT_SUCCESS);
}

/* A retired server's last form: no CUDA, no memory. It keeps the name, so
 * clients of a build that is no longer the default fail with a clear
 * message instead of starting the old server again. */
int serve_retired(const char *name, int listener)
{
    (void)signal(SIGPIPE, SIG_IGN);
    const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(RETIRED_SECONDS);
    const std::string status = server_status_path(name);
    if (FILE *f = std::fopen(status.c_str(), "w")) {
        (void)std::fprintf(f, "{\"name\": \"%s\", \"pid\": %d, \"state\": \"retired\"}\n", name,
                           (int)getpid());
        (void)std::fclose(f);
    }
    while (std::chrono::steady_clock::now() < until) {
        pollfd pfd = {listener, POLLIN, 0};
        if (poll(&pfd, 1, 1000) <= 0)
            continue;
        const int conn = accept4(listener, nullptr, nullptr, SOCK_CLOEXEC);
        if (conn < 0)
            continue;
        Job job;
        const Request request = receive_request(conn, &job);
        if (job.input >= 0)
            close(job.input);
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

int vmaf_serve_main(int argc, char *argv[], VmafServeJobFn job_fn, VmafServeStartFn start_fn)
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
    /* Only the owner of the name writes its log. */
    const int log_fd =
        open(server_log_path(name).c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
    if (log_fd >= 0) {
        dup2(log_fd, STDOUT_FILENO);
        dup2(log_fd, STDERR_FILENO);
        close(log_fd);
    }
    if (start_fn)
        start_fn();
    DeviceMemory memory;
    ServerState state(name, max_jobs);

    auto idle_since = std::chrono::steady_clock::now();
    for (;;) {
        pollfd pfd = {listener, POLLIN, 0};
        const int ready = poll(&pfd, 1, 1000);
        if (ready < 0 && errno != EINTR)
            return EXIT_FAILURE;
        if (ready <= 0) {
            if (state.running() > 0) {
                idle_since = std::chrono::steady_clock::now();
            } else if (state.draining()) {
                become_retired(name, listener);
            } else if (std::chrono::steady_clock::now() - idle_since >
                       std::chrono::seconds(idle_seconds)) {
                (void)std::remove(server_status_path(name).c_str());
                return EXIT_SUCCESS;
            }
            continue;
        }
        const int conn = accept4(listener, nullptr, nullptr, SOCK_CLOEXEC);
        if (conn < 0)
            continue;
        Job job;
        job.conn = conn;
        const Request request = receive_request(conn, &job);
        if (request != Request::Job) {
            if (job.input >= 0)
                close(job.input);
            close(conn);
            if (request == Request::Drain)
                state.drain();
            continue;
        }
        if (!state.begin_job()) {
            if (job.input >= 0)
                close(job.input);
            reply(conn, STATUS_RETIRED);
            continue;
        }
        idle_since = std::chrono::steady_clock::now();
        std::thread(run_job, std::move(job), job_fn, &state, &memory).detach();
    }
}

/* ---- Client ----------------------------------------------------------------- */

namespace
{

int connect_server(const char *name)
{
    const int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return -1;
    sockaddr_un addr;
    const socklen_t len = socket_address(name, &addr);
    if (connect(fd, (sockaddr *)&addr, len) == 0)
        return fd;
    close(fd);
    return -1;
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

} // namespace

int vmaf_serve_client_main(int argc, char *argv[])
{
    if (argc < 3) {
        (void)fprintf(stderr, "usage: %s --via-server NAME <vmaf arguments>\n", argv[0]);
        return EXIT_FAILURE;
    }
    const char *name = argv[2];
    int conn = connect_server(name);
    if (conn < 0) {
        char self[PATH_MAX] = {};
        if (readlink("/proc/self/exe", self, sizeof(self) - 1) <= 0) {
            (void)fprintf(stderr, "vmaf --via-server: cannot find this program's path\n");
            return EXIT_FAILURE;
        }
        start_server(self, name);
        for (int waited = 0; conn < 0 && waited < SERVER_START_TIMEOUT_MS;
             waited += CONNECT_RETRY_MS) {
            std::this_thread::sleep_for(std::chrono::milliseconds(CONNECT_RETRY_MS));
            conn = connect_server(name);
        }
        if (conn < 0) {
            (void)fprintf(stderr, "vmaf --via-server: no server \"%s\" (see %s)\n", name,
                          server_log_path(name).c_str());
            return EXIT_FAILURE;
        }
    }

    /* The job's argv is ours minus "--via-server NAME". */
    std::string blob = std::string(argv[0]) + '\0';
    for (int i = 3; i < argc; i++)
        blob += std::string(argv[i]) + '\0';
    const uint32_t header[2] = {(uint32_t)(argc - 2), (uint32_t)blob.size()};

    const int input = STDIN_FILENO;
    alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int))] = {};
    iovec iov = {const_cast<uint32_t *>(header), sizeof(header)};
    msghdr msg = {};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = control;
    msg.msg_controllen = sizeof(control);
    cmsghdr *c = CMSG_FIRSTHDR(&msg);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(sizeof(int));
    std::memcpy(CMSG_DATA(c), &input, sizeof(int));
    if (sendmsg(conn, &msg, MSG_NOSIGNAL) != (ssize_t)sizeof(header) ||
        !write_all(conn, blob.data(), blob.size())) {
        (void)fprintf(stderr, "vmaf --via-server: could not send the job to \"%s\"\n", name);
        return EXIT_FAILURE;
    }
    /* The server reads our stdin from its own descriptor; ours stays open
     * but unread until the job's status arrives. */
    int32_t status = EXIT_FAILURE;
    if (!read_all(conn, &status, sizeof(status))) {
        (void)fprintf(stderr, "vmaf --via-server: server \"%s\" ended during the job (see %s)\n",
                      name, server_log_path(name).c_str());
        return EXIT_FAILURE;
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
    if (status != EXIT_SUCCESS) {
        (void)fprintf(stderr, "vmaf --via-server: the job failed (exit %d); its messages are in %s\n",
                      status, server_log_path(name).c_str());
    }
    return status;
}

int vmaf_serve_drain_main(int argc, char *argv[])
{
    if (argc < 3) {
        (void)fprintf(stderr, "usage: %s --drain-server NAME\n", argv[0]);
        return EXIT_FAILURE;
    }
    const int conn = connect_server(argv[2]);
    if (conn < 0)
        return EXIT_FAILURE; /* no such server */
    const uint32_t header[2] = {0, CONTROL_DRAIN};
    const bool sent = write_all(conn, header, sizeof(header));
    close(conn);
    return sent ? EXIT_SUCCESS : EXIT_FAILURE;
}
