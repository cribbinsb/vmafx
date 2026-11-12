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
#include <string>
#include <thread>
#include <vector>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

namespace
{

constexpr int DEFAULT_IDLE_SECONDS = 120;
/* Jobs scored at once; later ones wait for a free slot. Each live job holds
 * a few hundred MB of device memory at 720p, so this bounds the server's
 * share of the card whatever its clients do. */
constexpr int DEFAULT_MAX_JOBS = 8;
constexpr int CONNECT_RETRY_MS = 20;
constexpr int SERVER_START_TIMEOUT_MS = 30000;
constexpr uint32_t MAX_ARGV_BYTES = 1u << 20;
constexpr uint32_t MAX_ARGC = 4096;
/* Larger than one 8-bit 1080p frame's luma, so a writer of whole frames
 * blocks far less often than with the default 64 KiB pipe. */
constexpr int INPUT_PIPE_BYTES = 1 << 20;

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

/* Header plus the passed descriptor; false on a malformed request. */
bool receive_job(int conn, Job *job)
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
        return false;
    for (cmsghdr *c = CMSG_FIRSTHDR(&msg); c; c = CMSG_NXTHDR(&msg, c)) {
        if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS)
            std::memcpy(&job->input, CMSG_DATA(c), sizeof(int));
    }
    const uint32_t argc = header[0];
    const uint32_t bytes = header[1];
    if (argc == 0 || argc > MAX_ARGC || bytes > MAX_ARGV_BYTES)
        return false;
    std::string blob(bytes, '\0');
    if (!read_all(conn, blob.data(), bytes))
        return false;
    for (size_t at = 0; at < blob.size() && job->args.size() < argc;) {
        const size_t end = blob.find('\0', at);
        if (end == std::string::npos)
            return false;
        job->args.emplace_back(blob, at, end - at);
        at = end + 1;
    }
    return job->args.size() == argc;
}

/* Running jobs, and the wait for a free slot. */
struct JobSlots {
    std::mutex lock;
    std::condition_variable freed;
    int active = 0;

    void acquire(int max_jobs)
    {
        std::unique_lock<std::mutex> hold(lock);
        freed.wait(hold, [&] { return active < max_jobs; });
        active++;
    }
    void release()
    {
        {
            const std::lock_guard<std::mutex> hold(lock);
            active--;
        }
        freed.notify_one();
    }
    int running()
    {
        const std::lock_guard<std::mutex> hold(lock);
        return active;
    }
};

void run_job(Job job, VmafServeJobFn fn, JobSlots *slots)
{
    int status = EXIT_FAILURE;
    if (job.input >= 0) {
        (void)fcntl(job.input, F_SETPIPE_SZ, INPUT_PIPE_BYTES);
        const std::string input_path = "/dev/fd/" + std::to_string(job.input);
        for (auto &arg : job.args) {
            if (arg == "/dev/stdin")
                arg = input_path;
        }
    }
    std::vector<char *> argv;
    for (auto &arg : job.args)
        argv.push_back(arg.data());
    argv.push_back(nullptr);
    status = fn((int)job.args.size(), argv.data());
    if (job.input >= 0)
        close(job.input);
    const int32_t wire = status;
    (void)write_all(job.conn, &wire, sizeof(wire));
    close(job.conn);
    slots->release();
}

} // namespace

int vmaf_serve_main(int argc, char *argv[], VmafServeJobFn job_fn, VmafServeStartFn start_fn)
{
    if (argc < 3) {
        (void)fprintf(stderr, "usage: %s --serve NAME [IDLE_SECONDS [MAX_JOBS]]\n", argv[0]);
        return EXIT_FAILURE;
    }
    const int idle_seconds = argc > 3 ? std::atoi(argv[3]) : DEFAULT_IDLE_SECONDS;
    const int max_jobs = argc > 4 ? std::max(1, std::atoi(argv[4])) : DEFAULT_MAX_JOBS;
    (void)signal(SIGPIPE, SIG_IGN);
    /* Runs reuse each other's CUDA buffers, streams, events and modules
     * instead of creating and destroying them under the driver's context
     * locks (src/cuda/resource_cache.h). */
    (void)setenv("VMAFX_CUDA_RESOURCE_CACHE", "1", 0);

    const int listener = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    sockaddr_un addr;
    const socklen_t addr_len = socket_address(argv[2], &addr);
    if (listener < 0 || bind(listener, (sockaddr *)&addr, addr_len) != 0) {
        /* Another server owns the name: it serves our clients. */
        return errno == EADDRINUSE ? EXIT_SUCCESS : EXIT_FAILURE;
    }
    if (listen(listener, 128) != 0)
        return EXIT_FAILURE;
    /* Only the owner of the name writes its log, fresh for each server. */
    const int log_fd =
        open(server_log_path(argv[2]).c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
    if (log_fd >= 0) {
        dup2(log_fd, STDOUT_FILENO);
        dup2(log_fd, STDERR_FILENO);
        close(log_fd);
    }
    if (start_fn)
        start_fn();

    JobSlots slots;
    auto idle_since = std::chrono::steady_clock::now();
    for (;;) {
        pollfd pfd = {listener, POLLIN, 0};
        const int ready = poll(&pfd, 1, 1000);
        if (ready < 0 && errno != EINTR)
            return EXIT_FAILURE;
        if (ready <= 0) {
            if (slots.running() > 0) {
                idle_since = std::chrono::steady_clock::now();
            } else if (std::chrono::steady_clock::now() - idle_since >
                       std::chrono::seconds(idle_seconds)) {
                return EXIT_SUCCESS;
            }
            continue;
        }
        const int conn = accept4(listener, nullptr, nullptr, SOCK_CLOEXEC);
        if (conn < 0)
            continue;
        Job job;
        job.conn = conn;
        if (!receive_job(conn, &job)) {
            if (job.input >= 0)
                close(job.input);
            close(conn);
            continue;
        }
        slots.acquire(max_jobs);
        idle_since = std::chrono::steady_clock::now();
        std::thread(run_job, std::move(job), job_fn, &slots).detach();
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
    if (status != EXIT_SUCCESS) {
        (void)fprintf(stderr, "vmaf --via-server: the job failed (exit %d); its messages are in %s\n",
                      status, server_log_path(name).c_str());
    }
    return status;
}
