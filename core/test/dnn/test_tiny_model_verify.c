/**
 *  Copyright 2026 Lusoris
 *  SPDX-License-Identifier: EUPL-1.2
 *
 *  T6-9 / ADR-0211 — exercise the failure modes of
 *  vmaf_dnn_verify_signature() without requiring `cosign` on the test
 *  host. The function fails closed, so every "missing X" path returns a
 *  negative errno and short-circuits before posix_spawnp is reached.
 */

#include <errno.h>

/* NOLINTBEGIN(concurrency-mt-unsafe): this test's subject is how the library
 * resolves paths from the process environment, so it has to set and unset
 * variables. Each test binary is its own single-threaded process, and nothing
 * else reads the environment while it runs (ADR-0141). */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef _WIN32
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* Call the real parser initializer from the test target's interposer. */
#undef json_open_buffer
#include "pdjson.h"
#include "json_open_buffer_interposer.h"
#endif

#include "compat/crt_portable.h"
#include "compat/path_utf8.h"
#include "mu_table.h"
#include "test.h"

#include "dnn/model_loader.h"
#include "signer_fixtures.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe, and this file mirrors
 * the C spelling of the surface it exercises. ADR-1138. */

#ifndef TINY_VERIFY_UMASK_ONLY
#define TINY_VERIFY_UMASK_ONLY 0
#endif

#if !TINY_VERIFY_UMASK_ONLY
static char *test_verify_null_path(void)
{
    const int err = vmaf_dnn_verify_signature(NULL, NULL);
    mu_assert("NULL onnx path -> -EINVAL", err == -EINVAL);
    return NULL;
}
#endif

#ifndef _WIN32
#define TEST_BUFFER_256 256u
#define TEST_BUFFER_512 512u
#define TEST_BUFFER_4096 4096u

/* Set @p dir to @p mode via an open directory descriptor, falling back to
 * fchmodat when a restrictive caller umask (0400) left @p dir without owner
 * read so O_RDONLY fails with EACCES. */
static int set_directory_mode(const char *dir, mode_t mode)
{
    const int fd = openat(AT_FDCWD, dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0)
        return errno == EACCES ? fchmodat(AT_FDCWD, dir, mode, 0) : -1;
    const int result = fchmod(fd, mode);
    /* A successful close may change errno. Cleanup distinguishes ENOENT. */
    const int mode_errno = result != 0 ? errno : 0;
    const int closed = close(fd);
    if (closed != 0)
        return -1;
    if (result != 0)
        errno = mode_errno;
    return result;
}

/* Create a private scratch root and enforce mode 0700 under restrictive umasks. */
static int setup_scratch_dir(char *out_dir, size_t out_sz, const char *suffix)
{
    const int n = snprintf(out_dir, out_sz, "/tmp/vmaf_verify_%s_XXXXXX", suffix);
    if (n < 0 || (size_t)n >= out_sz)
        return -1;
    const char *made = mkdtemp(out_dir);
    if (!made)
        return -1;
    if (set_directory_mode(out_dir, S_IRWXU) == 0)
        return 0;
    const int removed = rmdir(out_dir);
    return removed == 0 ? -1 : -2;
}

/* Write `body` into <dir>/<name> with mode 0600, enforced against restrictive umasks. */
static int write_in_dir(const char *dir, const char *name, const char *body)
{
    char path[512];
    const int n = snprintf(path, sizeof(path), "%s/%s", dir, name);
    if (n < 0 || (size_t)n >= sizeof(path))
        return -1;
    const int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, S_IRUSR | S_IWUSR);
    if (fd < 0)
        return -1;
    const int chmod_rc = fchmod(fd, S_IRUSR | S_IWUSR);
    if (chmod_rc != 0) {
        const int saved = errno;
        const int close_rc = close(fd);
        return close_rc == 0 ? -saved : -errno;
    }
    FILE *f = fdopen(fd, "wb");
    if (!f) {
        /* POSIX leaves the descriptor open when fdopen() fails, so closing it here is required.
         * CI cppcheck (2.19 from apt) models fdopen as releasing fd, and close(fd) must stay its
         * own statement so the return expression does not name the released descriptor. */
        const int saved = errno;
        /* cppcheck-suppress doubleFree ; see the note above */
        const int close_rc = close(fd);
        return close_rc == 0 ? -saved : -errno;
    }
    const int wrote = fputs(body, f);
    const int closed = fclose(f);
    return wrote < 0 || closed != 0 ? -1 : 0;
}

/* The file may be absent after a partial fixture setup. */
static int cleanup_in_dir(const char *dir, const char *name)
{
    char path[512];
    const int n = snprintf(path, sizeof(path), "%s/%s", dir, name);
    if (n < 0 || (size_t)n >= (int)sizeof(path))
        return -ENAMETOOLONG;
    return unlink(path) == 0 || errno == ENOENT ? 0 : -errno;
}

enum spawn_expectation { NO_SPAWN, SPAWN_ONCE };

#if !TINY_VERIFY_UMASK_ONLY
static char *run_with_registry_body_with_buffers(const char *body, const char *onnx_path,
                                                 int expected_err, const char *suffix, char *dir,
                                                 char *path)
{
    mu_assert("create registry directory", setup_scratch_dir(dir, TEST_BUFFER_256, suffix) == 0);
    const int n = snprintf(path, TEST_BUFFER_512, "%s/registry.json", dir);
    char *msg = "registry path does not fit";
    if (n > 0 && (size_t)n < TEST_BUFFER_512) {
        msg = "write registry";
        if (!body || write_in_dir(dir, "registry.json", body) == 0) {
            const int err = vmaf_dnn_verify_signature(onnx_path, path);
            msg = err == expected_err ? NULL : "unexpected registry verification status";
        }
        mu_assert("remove fixture file", cleanup_in_dir(dir, "registry.json") == 0);
    }
    mu_assert("remove registry directory", rmdir(dir) == 0);
    return msg;
}

static char *run_with_registry_body(const char *body, const char *onnx_path, int expected_err,
                                    const char *suffix)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *result = "allocation failed";
    if (dir && path) {
        result =
            run_with_registry_body_with_buffers(body, onnx_path, expected_err, suffix, dir, path);
    }
    free(dir);
    free(path);
    return result;
}

static size_t fail_registry_allocation;

static int fail_next_allocation(void)
{
    if (!fail_registry_allocation)
        return 0;
    fail_registry_allocation--;
    return fail_registry_allocation == 0u;
}

static void *registry_malloc(size_t size)
{
    return fail_next_allocation() ? NULL : malloc(size);
}

static void *registry_realloc(void *ptr, size_t size)
{
    return fail_next_allocation() ? NULL : realloc(ptr, size);
}

void vmafx_test_json_open_buffer(json_stream *stream, const void *buffer, size_t size)
{
    json_open_buffer(stream, buffer, size);
    if (fail_registry_allocation) {
        const json_allocator allocator = {registry_malloc, registry_realloc, free};
        json_set_allocator(stream, &allocator);
    }
}

static char *test_verify_registry_allocation_failure(void)
{
    /* Initial stack, first key, then stack growth inside each json_skip(). */
    const char *root = "{\"extra\":[[[[]]]]}";
    const char *entry = "{\"models\":[{\"extra\":[[]]}]}";
    const struct {
        const char *body;
        size_t fail_at;
    } cases[] = {{root, 1u}, {root, 2u}, {root, 3u}, {entry, 3u}};
    for (size_t i = 0u; i < MU_TABLE_LEN(cases); i++) {
        fail_registry_allocation = cases[i].fail_at;
        char *msg = run_with_registry_body(cases[i].body, "x.onnx", -ENOMEM, "registry_oom");
        fail_registry_allocation = 0u;
        mu_assert_msg(msg);
    }
    return run_with_registry_body("{\"extra\":[}", "x.onnx", -EBADMSG, "registry_skip");
}

static char *test_verify_missing_registry(void)
{
    return run_with_registry_body(NULL, "/tmp/missing_reg.onnx", -ENOENT, "missing_reg");
}

static char *test_verify_no_matching_entry(void)
{
    const char *body = "{\"models\":[{\"id\":\"x\",\"onnx\":\"other.onnx\",\"sha256\":\"00\"}]}";
    return run_with_registry_body(body, "/tmp/unknown.onnx", -ENOENT, "no_entry");
}

static char *test_verify_missing_bundle(void)
{
    const char *body = "{\"models\":[{\"id\":\"y\",\"onnx\":\"y.onnx\",\"sha256\":\"00\","
                       "\"sigstore_bundle\":\"y.onnx.sigstore.json\"}]}";
    return run_with_registry_body(body, "/tmp/y.onnx", -ENOENT, "missing_bundle");
}

static char *run_custom_registry_case(const char *reg_body, int expected_err,
                                      enum spawn_expectation spawn);

static char *test_verify_ignores_next_objects_bundle(void)
{
    const char *body = "{\"models\":[{\"onnx\":\"x.onnx\"},"
                       "{\"sigstore_bundle\":\"x.onnx.sigstore.json\",\"onnx\":\"y.onnx\"}]}";
    return run_custom_registry_case(body, -ENOENT, NO_SPAWN);
}

static char *test_verify_whitespace_to_end(void)
{
    return run_with_registry_body("{\"models\":[{\"onnx\": \t\n  ", "x.onnx", -EBADMSG,
                                  "whitespace");
}

static char *test_verify_escaped_registry_names_accepted(void)
{
    const char *body = "{\"models\":[{\"id\":\"x\",\"onnx\":\"x\\u002eonnx\","
                       "\"sigstore_bundle\":\"x\\u002eonnx\\u002esigstore\\u002ejson\","
                       "\"sha256\":\"00\"}]}";
    return run_custom_registry_case(body, 0, SPAWN_ONCE);
}

static char *test_verify_ignores_root_object_fields(void)
{
    const char *body = "{\"onnx\":\"x.onnx\",\"sigstore_bundle\":\"x.onnx.sigstore.json\"}";
    return run_custom_registry_case(body, -ENOENT, NO_SPAWN);
}

/* Root-level onnx and sigstore_bundle keys are skipped whatever their value
 * type, before and after models; only direct models entries are read. */
static char *test_verify_ignores_root_non_string_fields(void)
{
    const char *body = "{\"onnx\":3,\"models\":[{\"id\":\"x\",\"onnx\":\"x.onnx\","
                       "\"sigstore_bundle\":\"x.onnx.sigstore.json\",\"sha256\":\"00\"}],"
                       "\"sigstore_bundle\":{\"onnx\":\"x.onnx\"}}";
    return run_custom_registry_case(body, 0, SPAWN_ONCE);
}

static char *test_verify_ignores_nested_entry_object(void)
{
    const char *body = "{\"models\":[{\"nested\":{\"onnx\":\"x.onnx\","
                       "\"sigstore_bundle\":\"x.onnx.sigstore.json\"}}]}";
    return run_custom_registry_case(body, -ENOENT, NO_SPAWN);
}

static char *test_verify_truncated_after_match_rejected(void)
{
    const char *body =
        "{\"models\":[{\"onnx\":\"x.onnx\",\"sigstore_bundle\":\"x.onnx.sigstore.json\"}";
    return run_custom_registry_case(body, -EBADMSG, NO_SPAWN);
}

static char *test_verify_entry_without_bundle(void)
{
    const char *body = "{\"models\":[{\"id\":\"z\",\"onnx\":\"z.onnx\",\"sha256\":\"00\"}]}";
    return run_with_registry_body(body, "/tmp/z.onnx", -ENOENT, "no_field");
}

static char *test_verify_default_registry_missing(void)
{
    char dir[256];
    mu_assert("setup scratch dir", setup_scratch_dir(dir, sizeof(dir), "defreg") == 0);
    mu_assert("write onnx", write_in_dir(dir, "model.onnx", "fake") == 0);

    char onnx_path[512];
    const int n = snprintf(onnx_path, sizeof(onnx_path), "%s/model.onnx", dir);
    mu_assert("snprintf onnx_path", n > 0 && (size_t)n < sizeof(onnx_path));

    const int err = vmaf_dnn_verify_signature(onnx_path, NULL);
    /* fopen() of the missing default registry returns -ENOENT. */
    mu_assert("default registry missing -> -ENOENT", err == -ENOENT);

    mu_assert("remove fixture file", cleanup_in_dir(dir, "model.onnx") == 0);
    (void)rmdir(dir);
    return NULL;
}

static char *test_verify_default_registry_no_slash_in_onnx(void)
{
    const int err = vmaf_dnn_verify_signature("nonexistent.onnx", NULL);
    /* Whatever cwd resolves "model/tiny/registry.json" to, it must not
     * exist for an absolute-no-slash test argument run from the meson
     * test harness. Accept any negative errno that means "not found". */
    mu_assert("no-slash onnx + missing default reg -> negative", err < 0);
    return NULL;
}
#endif /* !TINY_VERIFY_UMASK_ONLY */

struct stub_tools {
    char *cat_path;
    char *stat_path;
    const char *missing;
};

static void copy_bytes_terminated(char *dst, const char *src, size_t len)
{
    for (size_t i = 0u; i < len; i++)
        dst[i] = src[i];
    dst[len] = '\0';
}

static int executable_tool_abs(const char *cand, char *out)
{
    struct stat st;
    if (strchr(cand, '\'') != NULL || fstatat(AT_FDCWD, cand, &st, 0) != 0 || !S_ISREG(st.st_mode))
        return 0;
    if (faccessat(AT_FDCWD, cand, X_OK, 0) != 0)
        return 0;
    if (cand[0] == '/') {
        const size_t n = strnlen(cand, PATH_MAX);
        if (n == PATH_MAX)
            return 0;
        copy_bytes_terminated(out, cand, n);
        return 1;
    }
    if (vmaf_fullpath_utf8(cand, out, PATH_MAX) == NULL || strchr(out, '\'') != NULL)
        return 0;
    return 1;
}

static int probe_tool_segment(const char *seg, size_t seg_len, const char *name, size_t name_len,
                              char *cand, char *out)
{
    if (seg_len == 0u || seg_len + 1u + name_len >= PATH_MAX)
        return 0;
    copy_bytes_terminated(cand, seg, seg_len);
    cand[seg_len] = '/';
    // SAFETY: seg_len + 1u + name_len < PATH_MAX, the capacity of cand.
    copy_bytes_terminated(cand + seg_len + 1u, name, name_len);
    return executable_tool_abs(cand, out);
}

static int scan_path_for_tool(const char *path_env, size_t len, const char *name, size_t name_len,
                              char *cand, char *out)
{
    size_t offset = 0u;
    for (size_t step = 0u; offset < len && step < VMAF_DNN_COSIGN_PATH_MAX; step++) {
        // SAFETY: offset < len, within path_env.
        const char *seg = path_env + offset;
        const char *colon = memchr(seg, ':', len - offset);
        // SAFETY: a non-NULL colon lies within [seg, seg + len - offset).
        const size_t seg_len = colon ? (size_t)(colon - seg) : len - offset;
        if (probe_tool_segment(seg, seg_len, name, name_len, cand, out))
            return 1;
        offset += seg_len + 1u;
    }
    return 0;
}

static int resolve_tool_on_path(const char *path_env, const char *name, char **resolved)
{
    *resolved = NULL;
    if (!path_env || path_env[0] == '\0')
        return 0;
    char *cand = calloc(PATH_MAX, 1u);
    char *out = calloc(PATH_MAX, 1u);
    if (!cand || !out) {
        free(cand);
        free(out);
        return -ENOMEM;
    }
    const size_t len = strnlen(path_env, VMAF_DNN_COSIGN_PATH_MAX);
    const size_t name_len = strnlen(name, TEST_BUFFER_256);
    const int found = scan_path_for_tool(path_env, len, name, name_len, cand, out);
    free(cand);
    if (found) {
        *resolved = out;
    } else {
        free(out);
    }
    return found;
}

static void free_stub_tools(struct stub_tools *tools)
{
    free(tools->cat_path);
    free(tools->stat_path);
    tools->cat_path = NULL;
    tools->stat_path = NULL;
}

static int resolve_stub_tools(struct stub_tools *tools)
{
    *tools = (struct stub_tools){0};
    const char *path_env = vmaf_getenv_portable("PATH");
    const int got_cat = resolve_tool_on_path(path_env, "cat", &tools->cat_path);
    if (got_cat < 0)
        return got_cat;
    const int got_stat = resolve_tool_on_path(path_env, "stat", &tools->stat_path);
    if (got_stat < 0) {
        free_stub_tools(tools);
        return got_stat;
    }
    if (!got_cat) {
        tools->missing = "cat";
    } else if (!got_stat) {
        tools->missing = "stat";
    }
    return 0;
}

static char *skip_missing_stub_tool(const char *tool)
{
    if (fprintf(stderr, "skipped: %s not found\n", tool) < 0)
        return "write skip line";
    mu_skipped = 1;
    return NULL;
}

static int format_fake_cosign_script(FILE *f, const char *dir, const struct stub_tools *tools,
                                     int exit_code)
{
    if (tools->missing) {
        return fprintf(f, "#!/bin/sh\numask 077\nprintf 1 >> '%s/invoked' || exit 2\nexit %d\n",
                       dir, exit_code);
    }
    return fprintf(
        f,
        "#!/bin/sh\n"
        "umask 077\n"
        "printf 1 >> '%s/invoked' || exit 2\n"
        "printf '%%s\\n' \"$@\" > '%s/argv.txt' || exit 2\n"
        "p=\n"
        "for arg in \"$@\"; do case \"$arg\" in --bundle=*) p=${arg#--bundle=};; esac; done\n"
        "d=${p%%/*}\n"
        "('%s' -c '%%a' \"$d\" 2>/dev/null || '%s' -f '%%Lp' \"$d\") > '%s/mode.txt' || exit 2\n"
        "'%s' \"$p\" > '%s/seen.bundle' || exit 2\n"
        "exit %d\n",
        dir, dir, tools->stat_path, tools->stat_path, dir, tools->cat_path, dir, exit_code);
}

/* Build a fake `cosign` shell script under <dir>/cosign that writes its
 * arguments, one per line, to <dir>/argv.txt and exits `exit_code`. Used to
 * exercise the posix_spawnp + waitpid paths without requiring the real
 * Sigstore toolchain. Mode 0700 (owner read/write/exec; CodeQL-clean).
 * The script sets umask 077 first: cosign inherits the process umask, and
 * when meson test `test_tiny_model_verify_umask` sets umask 0400 the records
 * the script writes would lose the owner read bit the checks need. The
 * loader's bundle copy keeps the mode the loader set, which the script must
 * still read. */
static int write_fake_cosign(const char *dir, const struct stub_tools *tools, int exit_code)
{
    char *path = calloc(TEST_BUFFER_512, 1u);
    if (!path)
        return -1;
    const int n = snprintf(path, TEST_BUFFER_512, "%s/cosign", dir);
    const int fd = (n > 0 && (size_t)n < TEST_BUFFER_512) ?
                       openat(AT_FDCWD, path, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC,
                              S_IRUSR | S_IWUSR | S_IXUSR) :
                       -1;
    free(path);
    if (fd < 0)
        return -1;
    const int chmod_rc = fchmod(fd, S_IRUSR | S_IWUSR | S_IXUSR);
    if (chmod_rc != 0) {
        const int saved = errno;
        const int close_rc = close(fd);
        return close_rc == 0 ? -saved : -errno;
    }
    FILE *f = fdopen(fd, "w");
    if (!f) {
        /* POSIX leaves the descriptor open when fdopen() fails, so closing it here is required.
         * CI cppcheck (2.19 from apt) models fdopen as releasing fd, and close(fd) must stay its
         * own statement so the return expression does not name the released descriptor. */
        const int saved = errno;
        /* cppcheck-suppress doubleFree ; see the note above */
        const int close_rc = close(fd);
        return close_rc == 0 ? -saved : -errno;
    }
    const int wrote = format_fake_cosign_script(f, dir, tools, exit_code);
    const int closed = fclose(f);
    return wrote < 0 || closed != 0 ? -1 : 0;
}

struct cosign_case {
    const char *bundle;
    const char *registry_name;
    int exit_code;
    int expected_err;
    enum spawn_expectation spawn;
};

#define TEST_BUNDLE_TARGET "k.onnx.sigstore.target"

static const char k_bundle_name[] = "k.onnx.sigstore.json";
static const struct cosign_case valid_signer = {k_bundle_tag, k_bundle_name, 0, 0, SPAWN_ONCE};

static char *stage_fake_cosign_files(const char *dir, const char *reg_body, const char *onnx_name,
                                     const char *bundle_name, const char *bundle_body,
                                     int exit_code, const char **missing_tool)
{
    struct stub_tools tools = {0};
    mu_assert("resolve stub tools", resolve_stub_tools(&tools) == 0);
    if (missing_tool)
        *missing_tool = tools.missing;
    const int wrote_cosign = write_fake_cosign(dir, &tools, exit_code);
    free_stub_tools(&tools);
    mu_assert("write registry", write_in_dir(dir, "registry.json", reg_body) == 0);
    mu_assert("write bundle", write_in_dir(dir, bundle_name, bundle_body) == 0);
    mu_assert("write onnx", write_in_dir(dir, onnx_name, "fake") == 0);
    mu_assert("write fake cosign", wrote_cosign == 0);
    return NULL;
}

static char *setup_fake_cosign_fixture_ex(const char *dir, const struct cosign_case *tc,
                                          const char **missing_tool)
{
    char *reg_body = calloc(TEST_BUFFER_256, 1u);
    if (!reg_body)
        return "allocation failed";
    const int n = snprintf(reg_body, TEST_BUFFER_256,
                           "{\"models\":[{\"id\":\"k\",\"sigstore_bundle\":\"%s\","
                           "\"onnx\":\"k.onnx\",\"sha256\":\"00\"}]}",
                           tc->registry_name);
    char *result = (n > 0 && (size_t)n < TEST_BUFFER_256) ?
                       stage_fake_cosign_files(dir, reg_body, "k.onnx", k_bundle_name, tc->bundle,
                                               tc->exit_code, missing_tool) :
                       "registry fits";
    free(reg_body);
    return result;
}

#if !TINY_VERIFY_UMASK_ONLY
static char *setup_fake_cosign_fixture(const char *dir, const struct cosign_case *tc)
{
    return setup_fake_cosign_fixture_ex(dir, tc, NULL);
}
#endif

static FILE *open_read_stream(const char *path)
{
    int fd = openat(AT_FDCWD, path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return NULL;
    FILE *stream = fdopen(fd, "rb");
    if (!stream && close(fd) != 0)
        return NULL;
    return stream;
}

static char *read_record(const char *path, char *out, size_t out_sz)
{
    FILE *f = open_read_stream(path);
    mu_assert("open cosign record", f != NULL);
    memset(out, 0, out_sz);
    const size_t len = fread(out, 1u, out_sz, f);
    const int failed = ferror(f);
    const int closed = fclose(f);
    mu_assert("read cosign record", !failed && closed == 0);
    mu_assert("cosign record fits", len < out_sz);
    return NULL;
}

static char *read_recorded_argv_with_buffers(const char *dir, char *out, char *path)
{
    const int n = snprintf(path, TEST_BUFFER_512, "%s/argv.txt", dir);
    mu_assert("argv path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    return read_record(path, out, TEST_BUFFER_4096);
}

static char *read_recorded_argv(const char *dir, char *out)
{
    char *path = calloc(TEST_BUFFER_512, 1u);
    if (!path)
        return "allocation failed";
    char *result = read_recorded_argv_with_buffers(dir, out, path);
    free(path);
    return result;
}

static int confirmed_absence(int lookup_rc, int lookup_errno)
{
    return lookup_rc < 0 && lookup_errno == ENOENT;
}

static char *check_invocation(const char *dir, enum spawn_expectation expected, char *path,
                              char *record)
{
    const int n = snprintf(path, TEST_BUFFER_512, "%s/invoked", dir);
    mu_assert("invocation record path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    struct stat st;
    const int rc = lstat(path, &st);
    if (expected == NO_SPAWN) {
        mu_assert("cosign invocation record must be absent", confirmed_absence(rc, errno));
        return NULL;
    }
    mu_assert("cosign invocation record exists", rc == 0 && S_ISREG(st.st_mode));
    char *msg = read_record(path, record, sizeof("1"));
    if (msg)
        return msg;
    mu_assert("cosign invoked exactly once", strcmp(record, "1") == 0);
    return NULL;
}

#if !TINY_VERIFY_UMASK_ONLY
static char *test_rejection_detects_invocation_with_buffers(char *dir, char *path, char *record)
{
    mu_assert("create private root", setup_scratch_dir(dir, TEST_BUFFER_256, "invoked") == 0);
    const int wrote = write_in_dir(dir, "invoked", "1");
    char *unexpected = check_invocation(dir, NO_SPAWN, path, record);
    mu_assert("remove fixture file", cleanup_in_dir(dir, "invoked") == 0);
    mu_assert("remove private root", rmdir(dir) == 0);
    mu_assert("plant invocation record", wrote == 0);
    mu_assert("unexpected invocation must fail", unexpected != NULL);
    return NULL;
}

static char *test_rejection_detects_invocation(void)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *result = "allocation failed";
    if (dir && path && record)
        result = test_rejection_detects_invocation_with_buffers(dir, path, record);
    free(dir);
    free(path);
    free(record);
    return result;
}

static char *test_cleanup_requires_enoent(void)
{
    mu_assert("ENOENT confirms absence", confirmed_absence(-1, ENOENT));
    mu_assert("EACCES cannot confirm absence", !confirmed_absence(-1, EACCES));
    mu_assert("existing path with stale ENOENT", !confirmed_absence(0, ENOENT));
    return NULL;
}
#endif /* !TINY_VERIFY_UMASK_ONLY */

static char *assert_copy_path_removed(char *copy_path)
{
    struct stat st;
    const int copy_rc = lstat(copy_path, &st);
    mu_assert("copy removed", confirmed_absence(copy_rc, errno));
    char *slash = strrchr(copy_path, '/');
    mu_assert("directory path", slash != NULL);
    *slash = '\0';
    const int dir_rc = lstat(copy_path, &st);
    mu_assert("directory removed", confirmed_absence(dir_rc, errno));
    return NULL;
}

static char *check_private_copy_removed_with_buffers(const char *dir, char *argv_seen, char *path)
{
    char *msg = read_recorded_argv(dir, argv_seen);
    if (msg)
        return msg;
    const char *arg = strstr(argv_seen, "--bundle=");
    mu_assert("bundle argument recorded", arg != NULL);
    // SAFETY: arg points to the matched "--bundle=" literal in argv_seen.
    const char *copy = arg + (sizeof("--bundle=") - 1u);
    const char *end = strchr(copy, '\n');
    mu_assert("bundle argument ends", end != NULL);
    // SAFETY: end was found by strchr starting at copy, so copy <= end in argv_seen.
    int n = snprintf(path, TEST_BUFFER_512, "%.*s", (int)(end - copy), copy);
    mu_assert("copy path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    mu_assert("different bundle path", strstr(path, "k.onnx.sigstore.json") == NULL);
    mu_assert("different bundle path", strstr(path, ".sigstore.json") == NULL);
    return assert_copy_path_removed(path);
}

static char *check_private_copy_removed(const char *dir, char *argv_out)
{
    char *argv_seen = argv_out ? argv_out : calloc(TEST_BUFFER_4096, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *result = "allocation failed";
    if (argv_seen && path)
        result = check_private_copy_removed_with_buffers(dir, argv_seen, path);
    if (!argv_out)
        free(argv_seen);
    free(path);
    return result;
}

static int streams_equal(FILE *a, FILE *b, char *buf_a, char *buf_b)
{
    const size_t max_chunks = (VMAF_DNN_SIGNATURE_JSON_MAX / TEST_BUFFER_4096) + 2u;
    for (size_t chunk = 0u; chunk < max_chunks; chunk++) {
        const size_t na = fread(buf_a, 1u, TEST_BUFFER_4096, a);
        const size_t nb = fread(buf_b, 1u, TEST_BUFFER_4096, b);
        if (ferror(a) || ferror(b) || na != nb)
            return 0;
        if (na > 0u && memcmp(buf_a, buf_b, na) != 0)
            return 0;
        if (na < TEST_BUFFER_4096)
            return feof(a) && feof(b);
    }
    return 0;
}

static int bundle_files_equal(const char *seen_path, const char *expected_path)
{
    FILE *seen = open_read_stream(seen_path);
    if (!seen)
        return 0;
    FILE *expected = open_read_stream(expected_path);
    char *buf_a = expected ? calloc(TEST_BUFFER_4096, 1u) : NULL;
    char *buf_b = expected ? calloc(TEST_BUFFER_4096, 1u) : NULL;
    const int eq = (buf_a && buf_b) ? streams_equal(seen, expected, buf_a, buf_b) : 0;
    free(buf_a);
    free(buf_b);
    const int closed_expected = expected ? fclose(expected) : 0;
    const int closed_seen = fclose(seen);
    return eq && closed_seen == 0 && closed_expected == 0;
}

#if !TINY_VERIFY_UMASK_ONLY
static char *check_bundle_compare_files(const char *dir, char *a, char *b)
{
    const int an = snprintf(a, TEST_BUFFER_512, "%s/a.bin", dir);
    const int bn = snprintf(b, TEST_BUFFER_512, "%s/b.bin", dir);
    mu_assert("compare paths fit",
              an > 0 && (size_t)an < TEST_BUFFER_512 && bn > 0 && (size_t)bn < TEST_BUFFER_512);
    mu_assert("write first compare file", write_in_dir(dir, "a.bin", "abcd") == 0);
    mu_assert("write mismatch compare file", write_in_dir(dir, "b.bin", "abce") == 0);
    mu_assert("identical file matches", bundle_files_equal(a, a));
    mu_assert("differing byte fails", !bundle_files_equal(a, b));
    mu_assert("write shorter compare file", write_in_dir(dir, "b.bin", "abc") == 0);
    mu_assert("differing length fails", !bundle_files_equal(a, b));
    return NULL;
}

static char *test_bundle_files_equal_rejects_mismatch(void)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *a = calloc(TEST_BUFFER_512, 1u);
    char *b = calloc(TEST_BUFFER_512, 1u);
    char *msg = "allocation failed";
    if (dir && a && b) {
        msg = "create compare root";
        if (setup_scratch_dir(dir, TEST_BUFFER_256, "cmp") == 0) {
            msg = check_bundle_compare_files(dir, a, b);
            const int ca = cleanup_in_dir(dir, "a.bin");
            const int cb = cleanup_in_dir(dir, "b.bin");
            if (ca != 0 || cb != 0 || rmdir(dir) != 0)
                msg = "clean up compare root";
        }
    }
    free(b);
    free(a);
    free(dir);
    return msg;
}
#endif /* !TINY_VERIFY_UMASK_ONLY */

static char *assert_bytes_observed(const char *dir, const char *bundle_name, char *seen_path,
                                   char *expected_path)
{
    const int sn = snprintf(seen_path, TEST_BUFFER_512, "%s/seen.bundle", dir);
    mu_assert("seen bundle path fits", sn > 0 && (size_t)sn < TEST_BUFFER_512);
    const int en = snprintf(expected_path, TEST_BUFFER_512, "%s/%s", dir, bundle_name);
    mu_assert("expected bundle path fits", en > 0 && (size_t)en < TEST_BUFFER_512);
    mu_assert("checked bytes passed to cosign", bundle_files_equal(seen_path, expected_path));
    return NULL;
}

static char *check_copy_observation_with_buffers(const char *dir, const char *bundle_name,
                                                 char *observation, char *mode_path,
                                                 char *expected_path, char *argv_out)
{
    int mn = snprintf(mode_path, TEST_BUFFER_512, "%s/mode.txt", dir);
    mu_assert("mode path fits", mn > 0 && (size_t)mn < TEST_BUFFER_512);
    FILE *mode_file = open_read_stream(mode_path);
    mu_assert("private directory observed", mode_file != NULL);
    const int got_line = fgets(observation, TEST_BUFFER_512, mode_file) != NULL;
    const int close_rc = fclose(mode_file);
    mu_assert("mode recorded", got_line);
    mu_assert("close mode", close_rc == 0);
    mu_assert("private directory mode", strcmp(observation, "700\n") == 0);
    char *msg = check_private_copy_removed(dir, argv_out);
    return msg ? msg : assert_bytes_observed(dir, bundle_name, mode_path, expected_path);
}

static char *check_copy_observation_named(const char *dir, const char *bundle_name, char *argv_out)
{
    char *observation = calloc(TEST_BUFFER_512, 1u);
    char *mode_path = calloc(TEST_BUFFER_512, 1u);
    char *expected_path = calloc(TEST_BUFFER_512, 1u);
    char *result = (observation && mode_path && expected_path) ?
                       check_copy_observation_with_buffers(dir, bundle_name, observation, mode_path,
                                                           expected_path, argv_out) :
                       "allocation failed";
    free(expected_path);
    free(mode_path);
    free(observation);
    return result;
}

static char *check_copy_observation(const char *dir, char *argv_out)
{
    return check_copy_observation_named(dir, k_bundle_name, argv_out);
}

static int cleanup_fake_cosign_fixture(const char *dir)
{
    static const char *const files[] = {
        "registry.json",    k_bundle_name, "x.onnx.sigstore.json",
        TEST_BUNDLE_TARGET, "k.onnx",      "x.onnx",
        "cosign",           "invoked",     "argv.txt",
        "mode.txt",         "seen.bundle",
    };
    int err = 0;
    for (size_t i = 0u; i < MU_TABLE_LEN(files); i++) {
        const int rc = cleanup_in_dir(dir, files[i]);
        if (err == 0)
            err = rc;
    }
    if (rmdir(dir) != 0 && err == 0)
        err = -errno;
    return err;
}

static int save_env(const char *name, char **saved)
{
    const char *value = vmaf_getenv_portable(name);
    *saved = value ? VMAF_STRDUP(value) : NULL;
    return value && !*saved ? -ENOMEM : 0;
}

static int restore_env(const char *name, char *saved)
{
    const int rc = saved ? setenv(name, saved, 1) : unsetenv(name);
    free(saved);
    return rc;
}

static char *verify_named_on_path_with_buffers(const char *dir, const char *onnx_name,
                                               const char *search_path, int *status,
                                               char *onnx_path, char *reg_path)
{
    const int n = snprintf(onnx_path, TEST_BUFFER_512, "%s/%s", dir, onnx_name);
    if (n <= 0 || (size_t)n >= TEST_BUFFER_512)
        return "snprintf onnx_path";
    const int rn = snprintf(reg_path, TEST_BUFFER_512, "%s/registry.json", dir);
    if (rn <= 0 || (size_t)rn >= TEST_BUFFER_512)
        return "snprintf reg_path";

    char *path_save = NULL;
    if (save_env("PATH", &path_save) != 0)
        return "save PATH";
    if (setenv("PATH", search_path, 1) != 0) {
        free(path_save);
        return "setenv PATH override";
    }
    *status = vmaf_dnn_verify_signature(onnx_path, reg_path);
    const int restored = restore_env("PATH", path_save);
    mu_assert("restore PATH", restored == 0);
    return NULL;
}

static char *verify_named_on_path(const char *dir, const char *onnx_name, const char *search_path,
                                  int *status)
{
    char *onnx_path = calloc(TEST_BUFFER_512, 1u);
    char *reg_path = calloc(TEST_BUFFER_512, 1u);
    char *msg = (onnx_path && reg_path) ?
                    verify_named_on_path_with_buffers(dir, onnx_name, search_path, status,
                                                      onnx_path, reg_path) :
                    "allocation failed";
    free(reg_path);
    free(onnx_path);
    return msg;
}

static char *verify_on_path(const char *dir, const char *search_path, int *status)
{
    return verify_named_on_path(dir, "k.onnx", search_path, status);
}

#if !TINY_VERIFY_UMASK_ONLY
static char *check_fake_cosign_outcome(const char *dir, const struct cosign_case *tc,
                                       char *argv_out, char *path, char *record)
{
    int err = 0;
    mu_assert_msg(verify_on_path(dir, dir, &err));
    mu_assert_msg(check_invocation(dir, tc->spawn, path, record));
    if (tc->spawn == SPAWN_ONCE)
        mu_assert_msg(check_copy_observation(dir, argv_out));
    mu_assert("verify_signature returned expected status", err == tc->expected_err);
    return NULL;
}

static char *run_with_fake_cosign_current_tmpdir_with_buffers(const struct cosign_case *tc,
                                                              char *argv_out, char *dir, char *path,
                                                              char *record)
{
    mu_assert("create fake cosign directory",
              setup_scratch_dir(dir, TEST_BUFFER_256, "cosign") == 0);
    const char *missing = NULL;
    char *msg = setup_fake_cosign_fixture_ex(dir, tc, &missing);
    const int need_skip = !msg && tc->spawn == SPAWN_ONCE && missing != NULL;
    if (!msg && !need_skip)
        msg = check_fake_cosign_outcome(dir, tc, argv_out, path, record);

    const int removed = cleanup_fake_cosign_fixture(dir);
    mu_assert("remove fake cosign fixture", removed == 0);
    return need_skip ? skip_missing_stub_tool(missing) : msg;
}

static char *run_with_fake_cosign_current_tmpdir(const struct cosign_case *tc, char *argv_out)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *result = "allocation failed";
    if (dir && path && record)
        result = run_with_fake_cosign_current_tmpdir_with_buffers(tc, argv_out, dir, path, record);
    free(dir);
    free(path);
    free(record);
    return result;
}

static char *run_with_fake_cosign(const struct cosign_case *tc, char *argv_out)
{
    char *tmpdir_save = NULL;
    mu_assert("save TMPDIR", save_env("TMPDIR", &tmpdir_save) == 0);
    /* Use the fixture's parent, which is also the loader's default. */
    if (setenv("TMPDIR", "/tmp", 1) != 0) {
        free(tmpdir_save);
        return "set TMPDIR";
    }
    char *msg = run_with_fake_cosign_current_tmpdir(tc, argv_out);
    const int restored = restore_env("TMPDIR", tmpdir_save);
    mu_assert("restore TMPDIR", restored == 0);
    return msg;
}

static char *test_verify_copy_uses_private_directory(void)
{
    return run_with_fake_cosign(&valid_signer, NULL);
}

static char *test_verify_cosign_success(void)
{
    /* The fixture puts sigstore_bundle before onnx. Verification reaches the stub. */
    return run_with_fake_cosign(&valid_signer, NULL);
}

static char *test_verify_cosign_nonzero_exit(void)
{
    /* Fake cosign exits 1 -> verify_signature() returns -EPROTO.
     * Exercises the same locate/spawn/wait path plus the failure tail
     * in run_cosign_verify(). */
    const struct cosign_case tc = {k_bundle_tag, k_bundle_name, 1, -EPROTO, SPAWN_ONCE};
    return run_with_fake_cosign(&tc, NULL);
}

/* ADR-2985: the bundle's certificate must carry the vidiko owner ID and name
 * its supply-chain workflow exactly. A cosign that accepts everything (the
 * stub exits 0) must not make these pass. */
static char *test_verify_wrong_owner_rejected(void)
{
    const struct cosign_case tc = {k_bundle_wrong_owner, k_bundle_name, 0, -EPROTO, NO_SPAWN};
    return run_with_fake_cosign(&tc, NULL);
}

/* The owner ID of the account that held the repository before the move. */
static char *test_verify_previous_owner_rejected(void)
{
    const struct cosign_case tc = {k_bundle_previous_owner, k_bundle_name, 0, -EPROTO, NO_SPAWN};
    return run_with_fake_cosign(&tc, NULL);
}

static char *test_verify_prefix_identity_rejected(void)
{
    const struct cosign_case tc = {k_bundle_prefix, k_bundle_name, 0, -EPROTO, NO_SPAWN};
    return run_with_fake_cosign(&tc, NULL);
}

static char *test_verify_suffix_identity_rejected(void)
{
    const struct cosign_case tc = {k_bundle_suffix, k_bundle_name, 0, -EPROTO, NO_SPAWN};
    return run_with_fake_cosign(&tc, NULL);
}

/* cosign gets the anchored identity regexp and a private copy of the bundle
 * that was checked, which is gone once verification returns. */
static char *test_verify_cosign_gets_anchored_identity_with_buffers(char *argv_seen,
                                                                    char *copy_path)
{
    const int skipped_before = mu_skipped;
    mu_skipped = 0;
    char *msg = run_with_fake_cosign(&valid_signer, argv_seen);
    const int did_skip = mu_skipped;
    mu_skipped = mu_skipped || skipped_before;
    if (msg || did_skip)
        return msg;
    mu_assert("anchored identity regexp",
              strstr(argv_seen, "\n^https://github\\.com/vidiko/vmafx/\\.github/workflows/"
                                "supply-chain\\.yml@refs/(heads/master|tags/"
                                "v[0-9][0-9A-Za-z.+-]*)$\n") != NULL);
    const char *bundle_arg = strstr(argv_seen, "--bundle=");
    mu_assert("cosign got --bundle", bundle_arg != NULL);
    // SAFETY: bundle_arg points to the matched "--bundle=" literal in argv_seen.
    const char *copy = bundle_arg + (sizeof("--bundle=") - 1u);
    const char *eol = strchr(copy, '\n');
    mu_assert("bundle argument ends", eol != NULL);
    // SAFETY: eol was found by strchr starting at copy, so copy <= eol in argv_seen.
    const int n = snprintf(copy_path, TEST_BUFFER_512, "%.*s", (int)(eol - copy), copy);
    mu_assert("snprintf copy path", n > 0 && (size_t)n < TEST_BUFFER_512);
    mu_assert("private copy, not the registry's bundle", strstr(copy_path, "vmafx-bundle-"));
    return assert_copy_path_removed(copy_path);
}

static char *test_verify_cosign_gets_anchored_identity(void)
{
    char *argv_seen = calloc(TEST_BUFFER_4096, 1u);
    char *copy_path = calloc(TEST_BUFFER_512, 1u);
    if (!argv_seen || !copy_path) {
        free(argv_seen);
        free(copy_path);
        return "allocation failed";
    }
    char *result = test_verify_cosign_gets_anchored_identity_with_buffers(argv_seen, copy_path);
    free(argv_seen);
    free(copy_path);
    return result;
}

static char *check_invalid_tmpdir(const char *value, int expected_err)
{
    char *saved = NULL;
    mu_assert("save TMPDIR", save_env("TMPDIR", &saved) == 0);
    if (setenv("TMPDIR", value, 1) != 0) {
        free(saved);
        return "set TMPDIR";
    }
    const struct cosign_case tc = {k_bundle_tag, k_bundle_name, 0, expected_err, NO_SPAWN};
    char *msg = run_with_fake_cosign_current_tmpdir(&tc, NULL);
    const int restored = restore_env("TMPDIR", saved);
    mu_assert("restore TMPDIR", restored == 0);
    return msg;
}

static char *test_tmpdir_requires_absolute_path(void)
{
    return check_invalid_tmpdir(".", -EINVAL);
}

static char *test_tmpdir_requires_directory(void)
{
    return check_invalid_tmpdir("/dev/null", -EINVAL);
}

/* All writable directories stay below a private scratch root, including the
 * symlink target. A fixture may fail after creating any subset of these paths. */
static char *check_shared_tree(int root_fd, const char *root, const char *relative, char *path)
{
    mu_assert("create shared directory", mkdirat(root_fd, "shared", S_IRWXU) == 0);
    mu_assert("create private child", mkdirat(root_fd, "shared/private", S_IRWXU) == 0);
    mu_assert("link to private child", symlinkat("shared/private", root_fd, "link") == 0);
    mu_assert("make shared parent 0777 without sticky", fchmodat(root_fd, "shared", 0777, 0) == 0);
    const int n = snprintf(path, TEST_BUFFER_256, "%s/%s", root, relative);
    mu_assert("TMPDIR path fits", n > 0 && (size_t)n < TEST_BUFFER_256);
    return check_invalid_tmpdir(path, -EACCES);
}

static int remove_fixture_at(int root_fd, const char *name, int flags)
{
    const int rc = unlinkat(root_fd, name, flags);
    return rc == 0 || confirmed_absence(rc, errno);
}

static char *check_shared_tmpdir_with_buffers(const char *relative, char *root, char *path)
{
    mu_assert("create private root", setup_scratch_dir(root, TEST_BUFFER_256, "shared") == 0);
    const int fd = openat(AT_FDCWD, root, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    char *msg = "open private root";
    if (fd >= 0) {
        msg = check_shared_tree(fd, root, relative, path);
        const int link_ok = remove_fixture_at(fd, "link", 0);
        const int child_ok = remove_fixture_at(fd, "shared/private", AT_REMOVEDIR);
        const int shared_ok = remove_fixture_at(fd, "shared", AT_REMOVEDIR);
        const int close_rc = close(fd);
        if (!link_ok || !child_ok || !shared_ok || close_rc != 0)
            msg = "clean up shared directory fixture";
    }
    mu_assert("remove private root", rmdir(root) == 0);
    return msg;
}

static char *check_shared_tmpdir(const char *relative)
{
    char *root = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_256, 1u);
    char *result = "allocation failed";
    if (root && path)
        result = check_shared_tmpdir_with_buffers(relative, root, path);
    free(root);
    free(path);
    return result;
}

static char *test_tmpdir_rejects_unprotected_shared_directory(void)
{
    return check_shared_tmpdir("shared");
}

static char *check_unwritable_tmpdir_with_mode(char *dir, int (*mode_fn)(const char *, mode_t))
{
    if (geteuid() == 0)
        return NULL;
    mu_assert("create temporary directory",
              setup_scratch_dir(dir, TEST_BUFFER_256, "unwritable") == 0);
    char *msg = "remove write permission";
    int chmod_rc = 0;
    if (mode_fn(dir, S_IRUSR | S_IXUSR) == 0) {
        msg = check_invalid_tmpdir(dir, -EACCES);
        chmod_rc = mode_fn(dir, S_IRWXU);
    }
    const int remove_rc = rmdir(dir);
    if (chmod_rc != 0 && !msg)
        msg = "restore permissions";
    if (remove_rc != 0 && !msg)
        msg = "remove test directory";
    return msg;
}

static char *test_tmpdir_requires_writable_directory_with_buffer(char *dir)
{
    return check_unwritable_tmpdir_with_mode(dir, set_directory_mode);
}

static char *test_tmpdir_requires_writable_directory(void)
{
    if (geteuid() == 0)
        return NULL;
    char *dir = calloc(TEST_BUFFER_256, 1u);
    if (!dir)
        return "allocation failed";
    char *result = test_tmpdir_requires_writable_directory_with_buffer(dir);
    free(dir);
    return result;
}

static char *check_valid_tmpdir_with_buffer(const char *value, char *saved)
{
    const char *old = vmaf_getenv_portable("TMPDIR");
    const int had_old = old != NULL;
    const int n = snprintf(saved, TEST_BUFFER_4096, "%s", old ? old : "");
    mu_assert("save TMPDIR", n >= 0 && (size_t)n < TEST_BUFFER_4096);
    mu_assert("set TMPDIR", setenv("TMPDIR", value, 1) == 0);
    char *msg = run_with_fake_cosign_current_tmpdir(&valid_signer, NULL);
    const int restored = had_old ? setenv("TMPDIR", saved, 1) : unsetenv("TMPDIR");
    mu_assert("restore TMPDIR", restored == 0);
    return msg;
}

static char *check_valid_tmpdir(const char *value)
{
    char *saved = calloc(TEST_BUFFER_4096, 1u);
    if (!saved)
        return "allocation failed";
    char *result = check_valid_tmpdir_with_buffer(value, saved);
    free(saved);
    return result;
}

static char *test_tmpdir_accepts_sticky_shared_tmp(void)
{
    return check_valid_tmpdir("/tmp");
}

static char *stage_private_child_dir(const char *parent, char *child, size_t child_cap,
                                     int (*mode_fn)(const char *, mode_t), int *made_child)
{
    const mode_t mode_0755 =
        (mode_t)S_IRWXU | (mode_t)S_IRGRP | (mode_t)S_IXGRP | (mode_t)S_IROTH | (mode_t)S_IXOTH;
    if (mode_fn(parent, mode_0755) != 0)
        return "set parent 0755";
    /* Measure before writing: a short buffer is refused, never truncated. The length
     * check is one the compiler folds, so a small constant cap leaves no truncating
     * write behind for -Wformat-truncation (gcc 15, -O3, no LTO). The measure stops
     * at the cap: a parent without a terminator inside it is refused as too long. */
    if (strnlen(parent, child_cap) + sizeof("/private") > child_cap)
        return "child path fits";
    const int cn = snprintf(child, child_cap, "%s/private", parent);
    if (cn <= 0 || (size_t)cn >= child_cap)
        return "child path written";
    if (mkdir(child, S_IRWXU) != 0)
        return "create child directory";
    *made_child = 1;
    if (mode_fn(child, S_IRWXU) != 0)
        return "set child 0700";
    return NULL;
}

static char *check_private_under_0755_with_mode(char *parent, char *child, size_t child_cap,
                                                int (*mode_fn)(const char *, mode_t))
{
    mu_assert("create parent directory",
              setup_scratch_dir(parent, TEST_BUFFER_256, "parent0755") == 0);
    int made_child = 0;
    char *msg = stage_private_child_dir(parent, child, child_cap, mode_fn, &made_child);
    if (!msg)
        msg = check_valid_tmpdir(child);
    const int rm_child = made_child ? rmdir(child) : 0;
    const int rm_parent = rmdir(parent);
    if (rm_child != 0 && !msg)
        msg = "remove child directory";
    if (rm_parent != 0 && !msg)
        msg = "remove parent directory";
    return msg;
}

/* The child path buffer at its boundary: the path plus its terminator exactly is
 * accepted, and one byte less is refused before anything is written to it. */
static char *check_child_path_boundary(char *parent, char *child)
{
    const size_t exact = strnlen(parent, TEST_BUFFER_256) + sizeof("/private");
    int short_made = 0;
    child[0] = '\0';
    const char *short_msg =
        stage_private_child_dir(parent, child, exact - 1u, set_directory_mode, &short_made);
    const char first = child[0];
    const int short_removed = short_made ? rmdir(child) : 0;
    mu_assert("one byte short is refused",
              short_msg != NULL && strcmp(short_msg, "child path fits") == 0);
    mu_assert("one byte short writes nothing",
              first == '\0' && short_made == 0 && short_removed == 0);
    int made = 0;
    const char *msg = stage_private_child_dir(parent, child, exact, set_directory_mode, &made);
    const size_t written = strnlen(child, exact);
    const int removed = made ? rmdir(child) : 0;
    mu_assert("exact size is accepted", msg == NULL && made == 1 && removed == 0);
    mu_assert("exact size holds the whole path", written + 1u == exact);
    return NULL;
}

static char *test_child_path_buffer_boundary(void)
{
    char *parent = calloc(TEST_BUFFER_256, 1u);
    char *child = calloc(TEST_BUFFER_512, 1u);
    char *msg = "allocation failed";
    int rm_parent = 0;
    if (parent && child) {
        const int created = setup_scratch_dir(parent, TEST_BUFFER_256, "boundary") == 0;
        msg = created ? check_child_path_boundary(parent, child) : "create parent directory";
        if (created)
            rm_parent = rmdir(parent);
    }
    free(child);
    free(parent);
    if (rm_parent != 0 && !msg)
        msg = "remove parent directory";
    return msg;
}

static char *test_tmpdir_accepts_private_under_0755_with_buffers(char *parent, char *child)
{
    return check_private_under_0755_with_mode(parent, child, TEST_BUFFER_512, set_directory_mode);
}

static int g_fail_mode_on_call = 0;
static int g_mode_call_count = 0;

static int injected_directory_mode(const char *dir, mode_t mode)
{
    g_mode_call_count++;
    if (g_mode_call_count == g_fail_mode_on_call)
        return -1;
    return set_directory_mode(dir, mode);
}

static int scrub_if_present(const char *path)
{
    if (!path || path[0] == '\0')
        return 0;
    /* No separate existence check: the mode change reports a missing path itself. */
    if (set_directory_mode(path, S_IRWXU) != 0)
        return errno == ENOENT ? 0 : -1;
    if (rmdir(path) != 0)
        return -1;
    return 1;
}

static char *check_tmpdir_parent_setup_cleanup(char *parent, char *child)
{
    if (geteuid() != 0) {
        g_mode_call_count = 0;
        g_fail_mode_on_call = 1;
        char *msg = check_unwritable_tmpdir_with_mode(parent, injected_directory_mode);
        const int leaked = scrub_if_present(parent);
        mu_assert("unwritable setup failure reported", msg != NULL);
        mu_assert("unwritable setup failure removed directory", leaked == 0);
    }
    g_mode_call_count = 0;
    g_fail_mode_on_call = 1;
    char *msg =
        check_private_under_0755_with_mode(parent, child, TEST_BUFFER_512, injected_directory_mode);
    const int leaked_parent = scrub_if_present(parent);
    mu_assert("parent mode failure reported", msg != NULL);
    mu_assert("parent mode failure removed parent", leaked_parent == 0);
    return NULL;
}

static char *check_tmpdir_child_setup_cleanup(char *parent, char *child)
{
    parent[0] = '\0';
    child[0] = '\0';
    char *msg = check_private_under_0755_with_mode(parent, child, 4u, set_directory_mode);
    int leaked_parent = scrub_if_present(parent);
    mu_assert("short child buffer failure reported", msg != NULL);
    mu_assert("short child buffer removed parent", leaked_parent == 0);

    parent[0] = '\0';
    child[0] = '\0';
    g_mode_call_count = 0;
    g_fail_mode_on_call = 2;
    msg =
        check_private_under_0755_with_mode(parent, child, TEST_BUFFER_512, injected_directory_mode);
    const int leaked_child = scrub_if_present(child);
    leaked_parent = scrub_if_present(parent);
    mu_assert("child mode failure reported", msg != NULL);
    mu_assert("child mode failure removed child and parent",
              leaked_child == 0 && leaked_parent == 0);
    return NULL;
}

static char *check_tmpdir_setup_cleanup_cases(char *parent, char *child)
{
    char *msg = check_tmpdir_parent_setup_cleanup(parent, child);
    return msg ? msg : check_tmpdir_child_setup_cleanup(parent, child);
}

static char *test_tmpdir_setup_failure_cleans_up_directories(void)
{
    char *parent = calloc(TEST_BUFFER_256, 1u);
    char *child = calloc(TEST_BUFFER_512, 1u);
    char *msg =
        (parent && child) ? check_tmpdir_setup_cleanup_cases(parent, child) : "allocation failed";
    free(child);
    free(parent);
    return msg;
}

static char *test_tmpdir_accepts_private_dir_under_0755_parent(void)
{
    char *parent = calloc(TEST_BUFFER_256, 1u);
    char *child = calloc(TEST_BUFFER_512, 1u);
    if (!parent || !child) {
        free(parent);
        free(child);
        return "allocation failed";
    }
    char *result = test_tmpdir_accepts_private_under_0755_with_buffers(parent, child);
    free(parent);
    free(child);
    return result;
}

static char *test_tmpdir_rejects_unprotected_shared_ancestor(void)
{
    return check_shared_tmpdir("shared/private");
}

static char *test_tmpdir_mode_rule(void)
{
    enum { me = 1000, other = 1001 };
    static const struct {
        uid_t owner;
        mode_t mode;
        uid_t euid;
        int private_only;
        int expected;
        char *message;
    } cases[] = {
        {0, 01777, me, 0, 0, "root sticky shared ok"},
        {me, 0755, me, 0, 0, "own 0755 ok"},
        {0, 0755, 0, 0, 0, "root euid ok"},
        {other, 0755, me, 0, -EACCES, "other owner refused"},
        {other, 01777, me, 0, -EACCES, "other owner sticky refused"},
        {0, 0777, me, 0, -EACCES, "root 0777 without sticky refused"},
        {me, 0770, me, 0, -EACCES, "own 0770 refused"},
        {me, 0700, me, 1, 0, "private 0700 ok"},
        {me, 0740, me, 1, -EACCES, "private group read refused"},
        {0, 0700, me, 1, -EACCES, "private root owner refused"},
    };
    for (size_t i = 0; i < MU_TABLE_LEN(cases); i++) {
        const int result = vmaf_dnn_temp_dir_mode_ok(cases[i].owner, cases[i].mode, cases[i].euid,
                                                     cases[i].private_only);
        mu_assert(cases[i].message, result == cases[i].expected);
    }
    return NULL;
}

static char *test_tmpdir_rejects_symlink_into_shared_parent(void)
{
    return check_shared_tmpdir("link");
}

static char *check_other_owner(const char *dir, int *skip_errno)
{
    const int fd = openat(AT_FDCWD, dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    mu_assert("open temporary directory", fd >= 0);
    const int rc = fchown(fd, (uid_t)65534, (gid_t)-1);
    const int chown_errno = errno;
    mu_assert("close temporary directory", close(fd) == 0);
    if (rc == 0)
        return check_invalid_tmpdir(dir, -EACCES);
    if (chown_errno == EINVAL || chown_errno == EPERM) {
        *skip_errno = chown_errno;
        return NULL;
    }
    return "hand directory to another user";
}

static char *test_tmpdir_rejects_other_owner_with_buffers(char *root, char *dir)
{
    mu_assert("create private root", setup_scratch_dir(root, TEST_BUFFER_256, "otherowner") == 0);
    const int n = snprintf(dir, TEST_BUFFER_256, "%s/other", root);
    int skip_errno = 0;
    char *msg = "create other-owner directory";
    if (n > 0 && (size_t)n < TEST_BUFFER_256 && mkdir(dir, S_IRWXU) == 0) {
        msg = check_other_owner(dir, &skip_errno);
        if (rmdir(dir) != 0) {
            skip_errno = 0;
            msg = "remove other-owner directory";
        }
    }
    mu_assert("remove private root", rmdir(root) == 0);
    if (skip_errno != 0) {
        const int printed = fprintf(stderr,
                                    "SKIP fchown to UID 65534: %s; "
                                    "test_tmpdir_mode_rule covers the owner rule\n",
                                    strerror(skip_errno));
        if (printed < 0)
            return "write owner skip reason";
    }
    return msg;
}

static char *test_tmpdir_rejects_other_owner(void)
{
    if (geteuid() != 0)
        return NULL;
    char *root = calloc(TEST_BUFFER_256, 1u);
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *result = "allocation failed";
    if (root && dir)
        result = test_tmpdir_rejects_other_owner_with_buffers(root, dir);
    free(root);
    free(dir);
    return result;
}

/* NULL searches the scratch directory after removing its cosign executable. */
static char *verify_cosign_search(const char *search_path, int expected)
{
    char dir[256];
    mu_assert("setup scratch dir", setup_scratch_dir(dir, sizeof(dir), "search") == 0);
    char *msg = setup_fake_cosign_fixture(dir, &valid_signer);
    if (!msg && cleanup_in_dir(dir, "cosign") != 0)
        msg = "remove cosign";
    int status = 0;
    if (!msg)
        msg = verify_on_path(dir, search_path ? search_path : dir, &status);
    mu_assert("remove search fixture", cleanup_fake_cosign_fixture(dir) == 0);
    if (msg)
        return msg;
    mu_assert("unexpected cosign search status", status == expected);
    return NULL;
}

static char *test_verify_cosign_not_on_path(void)
{
    return verify_cosign_search(NULL, -EACCES);
}

static char *test_verify_cosign_path_empty_string(void)
{
    return verify_cosign_search("", -EACCES);
}

static char *test_verify_cosign_path_too_long(void)
{
    char *path = calloc(VMAF_DNN_COSIGN_PATH_MAX + 2u, 1u);
    if (!path)
        return "allocation failed";
    for (size_t i = 0u; i <= VMAF_DNN_COSIGN_PATH_MAX; i++)
        path[i] = ':';
    char *msg = verify_cosign_search(path, -ENAMETOOLONG);
    free(path);
    return msg;
}
#endif /* !TINY_VERIFY_UMASK_ONLY */

static char *enter_tmp_env(char **saved)
{
    if (save_env("TMPDIR", saved) != 0)
        return "save TMPDIR";
    if (setenv("TMPDIR", "/tmp", 1) != 0) {
        free(*saved);
        *saved = NULL;
        return "set TMPDIR";
    }
    return NULL;
}

static char *leave_tmp_env(char *saved, char *msg)
{
    const int restored = restore_env("TMPDIR", saved);
    return restored != 0 ? "restore TMPDIR" : msg;
}

#if !TINY_VERIFY_UMASK_ONLY
static char *build_prefixed_cosign_path(const char *dir, size_t dir_len, char lead, size_t lead_len)
{
    const size_t total = lead_len + 1u + dir_len;
    char *path = calloc(total + 1u, 1u);
    if (!path)
        return NULL;
    for (size_t i = 0u; i < lead_len; i++)
        path[i] = lead;
    path[lead_len] = ':';
    for (size_t i = 0u; i < dir_len; i++)
        path[lead_len + 1u + i] = dir[i];
    return path;
}

static char *make_cosign_test_path(const char *dir, char lead, size_t fixed_lead_len)
{
    _Static_assert(VMAF_DNN_COSIGN_PATH_MAX > TEST_BUFFER_256,
                   "cosign PATH limit must exceed scratch dir buffer");
    const size_t dir_len = strnlen(dir, TEST_BUFFER_256);
    if (dir_len == 0u || dir_len >= TEST_BUFFER_256)
        return NULL;
    if (fixed_lead_len != 0u)
        return build_prefixed_cosign_path(dir, dir_len, lead, fixed_lead_len);
    const size_t lead_len = VMAF_DNN_COSIGN_PATH_MAX - dir_len - 1u;
    return build_prefixed_cosign_path(dir, dir_len, lead, lead_len);
}

static char *check_cosign_found_on_path(const char *dir, const char *search_path, char *path,
                                        char *record)
{
    int status = 0;
    mu_assert_msg(verify_on_path(dir, search_path, &status));
    mu_assert_msg(check_invocation(dir, SPAWN_ONCE, path, record));
    mu_assert_msg(check_copy_observation(dir, NULL));
    mu_assert("unexpected cosign found status", status == 0);
    return NULL;
}

static char *build_and_check_cosign_found(const char *dir, char lead, size_t fixed_lead_len,
                                          char *path, char *record)
{
    char *search_path = make_cosign_test_path(dir, lead, fixed_lead_len);
    if (!search_path)
        return "build cosign search PATH";
    char *msg = check_cosign_found_on_path(dir, search_path, path, record);
    free(search_path);
    return msg;
}

static char *run_cosign_found_in_dir(char lead, size_t fixed_lead_len, char *dir, char *path,
                                     char *record)
{
    mu_assert("setup scratch dir", setup_scratch_dir(dir, TEST_BUFFER_256, "found") == 0);
    const char *missing = NULL;
    char *msg = setup_fake_cosign_fixture_ex(dir, &valid_signer, &missing);
    const int need_skip = !msg && missing != NULL;
    if (!msg && !need_skip)
        msg = build_and_check_cosign_found(dir, lead, fixed_lead_len, path, record);
    mu_assert("remove found fixture", cleanup_fake_cosign_fixture(dir) == 0);
    return need_skip ? skip_missing_stub_tool(missing) : msg;
}

static char *verify_cosign_found_prefixed(char lead, size_t fixed_lead_len)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = (dir && path && record) ?
                    run_cosign_found_in_dir(lead, fixed_lead_len, dir, path, record) :
                    "allocation failed";
    free(record);
    free(path);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}

static char *test_verify_cosign_path_at_max_searches(void)
{
    return verify_cosign_found_prefixed(':', 0u);
}

static char *test_verify_cosign_skips_overlong_segment(void)
{
    return verify_cosign_found_prefixed('a', (size_t)PATH_MAX);
}

static char *test_verify_malformed_onnx_no_colon(void)
{
    /* `"onnx"` key with no ':' after it -> -ENOENT (read_entry_string). */
    const char *body = "{\"models\":[{\"onnx\" \"x.onnx\"}]}";
    return run_with_registry_body(body, "/tmp/x.onnx", -ENOENT, "mal_nocolon.json");
}

static char *test_verify_malformed_onnx_no_open_quote(void)
{
    /* `"onnx":` followed by a non-quoted token -> -EBADMSG (read_entry_string). */
    const char *body = "{\"models\":[{\"onnx\": x.onnx}]}";
    return run_with_registry_body(body, "/tmp/x.onnx", -EBADMSG, "mal_noopen.json");
}

static char *test_verify_malformed_onnx_no_close_quote(void)
{
    /* `"onnx": "value` with no closing quote -> -EBADMSG (read_entry_string). */
    const char *body = "{\"models\":[{\"onnx\": \"x.onnx";
    return run_with_registry_body(body, "/tmp/x.onnx", -EBADMSG, "mal_noclose.json");
}

static char *test_verify_malformed_bundle_no_colon(void)
{
    /* Matching entry but `"sigstore_bundle"` key has no ':' -> -EBADMSG
     * (read_registry_string). Construct the value string carefully so that
     * the malformed-key fragment occurs *before* the next entry. */
    const char *body = "{\"models\":[{\"id\":\"x\",\"onnx\":\"m.onnx\",\"sigstore_bundle\""
                       " \"m.bundle\"}]}";
    return run_with_registry_body(body, "/tmp/m.onnx", -EBADMSG, "mal_bcolon.json");
}

static char *test_verify_malformed_bundle_no_open_quote(void)
{
    /* `"sigstore_bundle":` followed by a non-quoted token -> -EBADMSG
     * (read_registry_string). */
    const char *body = "{\"models\":[{\"id\":\"x\",\"onnx\":\"m.onnx\",\"sigstore_bundle\":"
                       " m.bundle}]}";
    return run_with_registry_body(body, "/tmp/m.onnx", -EBADMSG, "mal_bopen.json");
}

static char *test_verify_malformed_bundle_no_close_quote(void)
{
    /* `"sigstore_bundle": "value` with no closing quote -> -EBADMSG
     * (read_registry_string). The terminator file body is intentionally
     * truncated. */
    const char *body = "{\"models\":[{\"id\":\"x\",\"onnx\":\"m.onnx\",\"sigstore_bundle\":"
                       " \"m.bundle";
    return run_with_registry_body(body, "/tmp/m.onnx", -EBADMSG, "mal_bclose.json");
}

static char *setup_bundle_dir_fixture(const char *dir, char *onnx, char *bundle, const char *name)
{
    const char *registry = "{\"models\":[{\"onnx\":\"d.onnx\","
                           "\"sigstore_bundle\":\"d.onnx.sigstore.json\"}]}";
    int n = snprintf(onnx, TEST_BUFFER_512, "%s/d.onnx", dir);
    mu_assert("ONNX path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    n = snprintf(bundle, TEST_BUFFER_512, "%s/%s", dir, name);
    mu_assert("bundle path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    mu_assert("write registry", write_in_dir(dir, "registry.json", registry) == 0);
    mu_assert("create directory at bundle path", mkdir(bundle, S_IRWXU) == 0);
    return NULL;
}

static char *run_bundle_dir_fixture(char *dir, char *onnx, char *bundle, const char *name)
{
    mu_assert("create private root", setup_scratch_dir(dir, TEST_BUFFER_256, "bundle_isdir") == 0);
    char *msg = setup_bundle_dir_fixture(dir, onnx, bundle, name);
    const int err = msg ? 0 : vmaf_dnn_verify_signature(onnx, NULL);
    /* A failed write can leave a partial registry. mkdir is the last setup step. */
    const int removed_file = cleanup_in_dir(dir, "registry.json");
    const int removed_bundle = msg ? 0 : rmdir(bundle);
    const int removed_root = rmdir(dir);
    mu_assert("remove fixture", removed_file == 0 && removed_bundle == 0 && removed_root == 0);
    mu_assert_msg(msg);
    mu_assert("bundle is directory -> -EINVAL", err == -EINVAL);
    return NULL;
}

static char *test_verify_bundle_is_directory_with_buffers(char *dir, char *onnx, char *bundle)
{
    /* Collide with the registry to fail mkdir after the file was written. */
    char *msg = run_bundle_dir_fixture(dir, onnx, bundle, "registry.json");
    mu_assert("mkdir collision reported",
              msg && strcmp(msg, "create directory at bundle path") == 0);
    struct stat st;
    const int rc = lstat(dir, &st);
    mu_assert("no scratch root after mkdir failure", confirmed_absence(rc, errno));
    return run_bundle_dir_fixture(dir, onnx, bundle, "d.onnx.sigstore.json");
}

static char *check_fifo_bundle(const char *dir, char *path, char *record)
{
    const int n = snprintf(path, TEST_BUFFER_512, "%s/%s", dir, k_bundle_name);
    mu_assert("bundle path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    mu_assert("remove regular fixture bundle", unlink(path) == 0);
    if (mkfifo(path, S_IRUSR | S_IWUSR) != 0) {
        if (errno != ENOSYS && errno != EOPNOTSUPP)
            return "create FIFO";
        return fprintf(stderr, "SKIP FIFO: mkfifo unavailable on fixture filesystem\n") < 0 ?
                   "write FIFO skip reason" :
                   NULL;
    }
    int status = 0;
    mu_assert_msg(verify_on_path(dir, dir, &status));
    mu_assert_msg(check_invocation(dir, NO_SPAWN, path, record));
    mu_assert("FIFO -> -EINVAL", status == -EINVAL);
    return NULL;
}

static char *test_verify_fifo_bundle(void)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = "allocation failed";
    if (dir && path && record) {
        msg = "create private root";
        if (setup_scratch_dir(dir, TEST_BUFFER_256, "fifo") == 0) {
            msg = setup_fake_cosign_fixture(dir, &valid_signer);
            if (!msg)
                msg = check_fifo_bundle(dir, path, record);
            if (cleanup_fake_cosign_fixture(dir) != 0)
                msg = "remove FIFO fixture";
        }
    }
    free(record);
    free(path);
    free(dir);
    return msg;
}
#else
/* Prove meson test `test_tiny_model_verify_umask` set umask 0400 before verifying:
 * a 0600 file created in @p dir must land with mode bits 0200 (S_IWUSR). */
static char *probe_restrictive_umask(const char *dir, char *path)
{
    const int n = snprintf(path, TEST_BUFFER_512, "%s/umask.probe", dir);
    mu_assert("umask probe path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    const int fd =
        openat(AT_FDCWD, path, O_CREAT | O_WRONLY | O_EXCL | O_CLOEXEC, S_IRUSR | S_IWUSR);
    mu_assert("create umask probe file", fd >= 0);
    struct stat st = {0};
    const int stat_rc = fstat(fd, &st);
    const int close_rc = close(fd);
    const int unlink_rc = unlink(path);
    mu_assert("stat umask probe file", stat_rc == 0);
    mu_assert("close umask probe file", close_rc == 0);
    mu_assert("unlink umask probe file", unlink_rc == 0);
    const mode_t mode_mask = (mode_t)S_ISUID | (mode_t)S_ISGID | (mode_t)S_ISVTX | (mode_t)S_IRWXU |
                             (mode_t)S_IRWXG | (mode_t)S_IRWXO;
    mu_assert("probe file mode must be 0200 under expected umask 0400",
              (st.st_mode & mode_mask) == (mode_t)S_IWUSR);
    return NULL;
}

/* Verify cosign spawn, private-copy mode 0700, byte identity, and exit status. */
static char *check_umask_outcome(const char *dir, char *path, char *record)
{
    int status = 0;
    char *msg = verify_on_path(dir, dir, &status);
    mu_assert_msg(msg);
    mu_assert_msg(check_invocation(dir, SPAWN_ONCE, path, record));
    mu_assert_msg(check_copy_observation(dir, NULL));
    mu_assert("restrictive umask status", status == 0);
    return NULL;
}

static char *run_umask_staged(const char *dir, char *path, char *record)
{
    char *msg = probe_restrictive_umask(dir, path);
    const char *missing = NULL;
    if (!msg)
        msg = setup_fake_cosign_fixture_ex(dir, &valid_signer, &missing);
    const int need_skip = !msg && missing != NULL;
    if (!msg && !need_skip)
        msg = check_umask_outcome(dir, path, record);
    const int cleaned = cleanup_fake_cosign_fixture(dir);
    if (cleaned != 0 && !msg)
        msg = "remove umask fixture";
    if (msg)
        return msg;
    return need_skip ? skip_missing_stub_tool(missing) : NULL;
}

/* Stage and verify the Sigstore fixture in @p dir after proving umask 0400 is active. */
static char *run_umask_in_dir(char *dir, char *path, char *record)
{
    if (setup_scratch_dir(dir, TEST_BUFFER_256, "umask") != 0)
        return "create private root";
    return run_umask_staged(dir, path, record);
}

static char *check_umask_cleanup_beats_skip(char *dir, char *path, char *record)
{
    if (setup_scratch_dir(dir, TEST_BUFFER_256, "umask_err") != 0)
        return "create private root";
    if (write_in_dir(dir, "pinned", "1") != 0) {
        const int rm_rc = rmdir(dir);
        return rm_rc == 0 ? "plant pinned file" : "clean failed umask root";
    }
    char *path_save = NULL;
    if (save_env("PATH", &path_save) != 0)
        return "save PATH";
    char *msg = "set empty PATH";
    int skipped = 0;
    if (setenv("PATH", "", 1) == 0) {
        const int prev_skip = mu_skipped;
        mu_skipped = 0;
        msg = run_umask_staged(dir, path, record);
        skipped = mu_skipped;
        mu_skipped = prev_skip;
    }
    const int restored = restore_env("PATH", path_save);
    const int unlinked = cleanup_in_dir(dir, "pinned");
    const int removed = rmdir(dir);
    mu_assert("restore PATH", restored == 0);
    mu_assert("remove planted file", unlinked == 0 && removed == 0);
    mu_assert("cleanup error must not mark test skipped", skipped == 0);
    mu_assert("cleanup error returned", msg != NULL && strcmp(msg, "remove umask fixture") == 0);
    return NULL;
}

static char *test_umask_cleanup_failure_beats_missing_tool_skip(void)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg =
        (dir && path && record) ? check_umask_cleanup_beats_skip(dir, path, record) : "alloc";
    free(record);
    free(path);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}

/* Exercise vmaf_dnn_verify_signature() under the umask 0400 wrapper of
 * meson test `test_tiny_model_verify_umask`. */
static char *test_verify_restrictive_umask_accepted(void)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = (dir && path && record) ? run_umask_in_dir(dir, path, record) : "allocation failed";
    free(record);
    free(path);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}
#endif

#if !TINY_VERIFY_UMASK_ONLY
static char *test_verify_bundle_is_directory(void)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *onnx = calloc(TEST_BUFFER_512, 1u);
    char *bundle = calloc(TEST_BUFFER_512, 1u);
    char *result = "allocation failed";
    if (dir && onnx && bundle)
        result = test_verify_bundle_is_directory_with_buffers(dir, onnx, bundle);
    free(dir);
    free(onnx);
    free(bundle);
    return result;
}

static char *plant_symlinked_bundle(const char *dir, char *path, char *target)
{
    int n = snprintf(path, TEST_BUFFER_512, "%s/%s", dir, k_bundle_name);
    mu_assert("bundle path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    n = snprintf(target, TEST_BUFFER_512, "%s/%s", dir, TEST_BUNDLE_TARGET);
    mu_assert("bundle target path fits", n > 0 && (size_t)n < TEST_BUFFER_512);
    mu_assert("rename regular fixture bundle", rename(path, target) == 0);
    mu_assert("plant bundle symlink", symlink(TEST_BUNDLE_TARGET, path) == 0);
    return NULL;
}

static char *check_symlinked_bundle(const char *dir, char *path, char *target, char *record)
{
    mu_assert_msg(plant_symlinked_bundle(dir, path, target));
    int status = 0;
    mu_assert_msg(verify_on_path(dir, dir, &status));
    mu_assert_msg(check_invocation(dir, NO_SPAWN, path, record));
    mu_assert("symlinked bundle -> -EINVAL", status == -EINVAL);
    return NULL;
}

static char *run_symlinked_bundle_in_dir(char *dir, char *path, char *target, char *record)
{
    if (setup_scratch_dir(dir, TEST_BUFFER_256, "symlink") != 0)
        return "create private root";
    char *msg = setup_fake_cosign_fixture(dir, &valid_signer);
    if (!msg)
        msg = check_symlinked_bundle(dir, path, target, record);
    if (cleanup_fake_cosign_fixture(dir) != 0)
        msg = "remove symlinked bundle fixture";
    return msg;
}

static char *test_verify_symlinked_bundle_rejected(void)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *target = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = (dir && path && target && record) ?
                    run_symlinked_bundle_in_dir(dir, path, target, record) :
                    "allocation failed";
    free(record);
    free(target);
    free(path);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}

static int fill_space_padded(char *buf, size_t len, const char *prefix)
{
    size_t i = 0u;
    for (; i < len && prefix[i] != '\0'; i++)
        buf[i] = prefix[i];
    if (prefix[i] != '\0')
        return -1;
    for (; i < len; i++)
        buf[i] = ' ';
    return 0;
}

static int write_exact_file(const char *path, const char *buf, size_t len)
{
    const int fd =
        openat(AT_FDCWD, path, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, S_IRUSR | S_IWUSR);
    if (fd < 0)
        return -1;
    const ssize_t wrote = write(fd, buf, len);
    const int closed = close(fd);
    if (wrote < 0 || (size_t)wrote != len || closed != 0)
        return -1;
    return 0;
}

static int write_padded_in_dir(const char *dir, const char *name, const char *prefix, size_t len)
{
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *buf = calloc(len, 1u);
    int rc = -1;
    if (path && buf && fill_space_padded(buf, len, prefix) == 0) {
        const int n = snprintf(path, TEST_BUFFER_512, "%s/%s", dir, name);
        if (n > 0 && (size_t)n < TEST_BUFFER_512)
            rc = write_exact_file(path, buf, len);
    }
    free(buf);
    free(path);
    return rc;
}

static char *check_padded_outcome(const char *dir, enum spawn_expectation spawn, int expected_err,
                                  char *path, char *record)
{
    int status = 0;
    mu_assert_msg(verify_on_path(dir, dir, &status));
    mu_assert_msg(check_invocation(dir, spawn, path, record));
    if (spawn == SPAWN_ONCE)
        mu_assert_msg(check_copy_observation(dir, NULL));
    mu_assert("unexpected padded verification status", status == expected_err);
    return NULL;
}

static char *write_and_check_padded(const char *dir, const char *target_file, const char *prefix,
                                    size_t len, enum spawn_expectation spawn, int expected_err,
                                    char *path, char *record)
{
    if (write_padded_in_dir(dir, target_file, prefix, len) != 0)
        return "write padded JSON fixture";
    return check_padded_outcome(dir, spawn, expected_err, path, record);
}

static char *run_padded_fixture_in_dir(const char *target_file, const char *prefix, size_t len,
                                       enum spawn_expectation spawn, int expected_err, char *dir,
                                       char *path, char *record)
{
    if (setup_scratch_dir(dir, TEST_BUFFER_256, "cap") != 0)
        return "create padded fixture dir";
    const char *missing = NULL;
    char *msg = setup_fake_cosign_fixture_ex(dir, &valid_signer, &missing);
    const int need_skip = !msg && spawn == SPAWN_ONCE && missing != NULL;
    if (!msg && !need_skip) {
        msg = write_and_check_padded(dir, target_file, prefix, len, spawn, expected_err, path,
                                     record);
    }
    if (cleanup_fake_cosign_fixture(dir) != 0)
        return "remove padded fixture";
    return need_skip ? skip_missing_stub_tool(missing) : msg;
}

static char *run_padded_fixture(const char *target_file, const char *prefix, size_t len,
                                enum spawn_expectation spawn, int expected_err)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = (dir && path && record) ?
                    run_padded_fixture_in_dir(target_file, prefix, len, spawn, expected_err, dir,
                                              path, record) :
                    "allocation failed";
    free(record);
    free(path);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}

static char *test_verify_bundle_over_cap_rejected(void)
{
    return run_padded_fixture(k_bundle_name, k_bundle_tag, VMAF_DNN_SIGNATURE_JSON_MAX + 1u,
                              NO_SPAWN, -EFBIG);
}

static char *test_verify_bundle_at_cap_accepted(void)
{
    return run_padded_fixture(k_bundle_name, k_bundle_tag, VMAF_DNN_SIGNATURE_JSON_MAX, SPAWN_ONCE,
                              0);
}

static char *test_verify_registry_over_cap_rejected(void)
{
    const char *reg = "{\"models\":[{\"id\":\"k\",\"sigstore_bundle\":\"k.onnx.sigstore.json\","
                      "\"onnx\":\"k.onnx\",\"sha256\":\"00\"}]}";
    return run_padded_fixture("registry.json", reg, VMAF_DNN_SIGNATURE_JSON_MAX + 1u, NO_SPAWN,
                              -EFBIG);
}

static char *test_verify_rejects_mismatched_bundle_name(void)
{
    static const char *const names[] = {
        "other.onnx.sigstore.json",
        "sub/k.onnx.sigstore.json",
        "../k.onnx.sigstore.json",
    };
    for (size_t i = 0u; i < MU_TABLE_LEN(names); i++) {
        const struct cosign_case tc = {k_bundle_tag, names[i], 0, -EINVAL, NO_SPAWN};
        char *msg = run_with_fake_cosign(&tc, NULL);
        if (msg)
            return msg;
    }
    return NULL;
}

static char *test_verify_bundle_rejects_absolute_path(void)
{
    const char *body = "{\"models\":[{\"id\":\"m\",\"onnx\":\"m.onnx\",\"sha256\":\"00\","
                       "\"sigstore_bundle\":\"/tmp/m.onnx.sigstore.json\"}]}";
    return run_with_registry_body(body, "/tmp/m.onnx", -EINVAL, "abs_bundle.json");
}

static char *test_verify_bundle_suffix_overflow_with_buffers(char *rel, char *body)
{
    /* The ONNX basename fits, but the derived name needs PATH_MAX + 1 bytes. */
    const size_t stem_len = PATH_MAX - sizeof(".onnx.sigstore.json") + 1u;
    memset(rel, 'a', stem_len);
    const size_t remaining = PATH_MAX - stem_len;
    // SAFETY: stem_len is below PATH_MAX, with remaining bytes available in rel.
    const int suffix_len = snprintf(rel + stem_len, remaining, ".onnx");
    mu_assert("ONNX suffix fits", suffix_len >= 0 && (size_t)suffix_len < remaining);
    const size_t cap = (size_t)PATH_MAX * 3u;
    const int n = snprintf(
        body, cap, "{\"models\":[{\"onnx\":\"%s\",\"sigstore_bundle\":\"%s.sigstore.json\"}]}", rel,
        rel);
    mu_assert("registry body fits", n > 0 && (size_t)n < cap);
    return run_with_registry_body(body, rel, -ENAMETOOLONG, "long_bundle.json");
}

static char *test_verify_bundle_suffix_overflow(void)
{
    char *rel = calloc(PATH_MAX, 1u);
    char *body = calloc((size_t)PATH_MAX * 3u, 1u);
    if (!rel || !body) {
        free(rel);
        free(body);
        return "allocation failed";
    }
    char *result = test_verify_bundle_suffix_overflow_with_buffers(rel, body);
    free(rel);
    free(body);
    return result;
}

static char *check_registry_join_overflow(char *dir, char *path)
{
    mu_assert("create private root", setup_scratch_dir(dir, TEST_BUFFER_256, "long_join") == 0);
    const char *body =
        "{\"models\":[{\"onnx\":\"x.onnx\",\"sigstore_bundle\":\"x.onnx.sigstore.json\"}]}";
    char *msg = "write registry";
    if (write_in_dir(dir, "r", body) == 0) {
        /* Redundant slashes keep both leaf names short enough for the filesystem. */
        const int n = snprintf(path, PATH_MAX, "%s", dir);
        msg = "registry path too long";
        if (n > 0 && (size_t)n < PATH_MAX - 2u) {
            for (size_t i = (size_t)n; i < PATH_MAX - 2u; i++)
                path[i] = '/';
            path[PATH_MAX - 2u] = 'r';
            path[PATH_MAX - 1u] = '\0';
            const int err = vmaf_dnn_verify_signature("x.onnx", path);
            msg = err == -ENAMETOOLONG ? NULL : "directory plus derived name must overflow";
        }
    }
    mu_assert("remove registry", cleanup_in_dir(dir, "r") == 0);
    mu_assert("remove private root", rmdir(dir) == 0);
    return msg;
}

static char *test_verify_bundle_join_overflow(void)
{
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(PATH_MAX, 1u);
    char *msg = dir && path ? check_registry_join_overflow(dir, path) : "allocation failed";
    free(path);
    free(dir);
    return msg;
}

static void noop_sigusr1_handler(int sig)
{
    (void)sig;
}

static pid_t wait_helper_pid(pid_t pid, int options)
{
    int status = 0;
    for (unsigned i = 0u; i < 4096u; i++) {
        const pid_t result = waitpid(pid, &status, options);
        if (result >= 0 || errno != EINTR)
            return result;
    }
    return -1;
}

/* 0 if already reaped, 1 if cleanup found a child, -1 on cleanup error. */
static int cleanup_sleeper(pid_t child)
{
    if (child <= 0)
        return -1;
    const pid_t result = wait_helper_pid(child, WNOHANG);
    if (result < 0)
        return errno == ECHILD ? 0 : -1;
    if (result != 0)
        return 1;
    if (kill(child, SIGKILL) != 0 && errno != ESRCH)
        return -1;
    return wait_helper_pid(child, 0) == child ? 1 : -1;
}

static char *test_sleeper_cleanup_detects_unreaped_child(void)
{
    const pid_t child = fork();
    if (child == 0)
        _exit(0);
    mu_assert("fork unreaped child", child > 0);
    mu_assert("cleanup detects an unreaped child", cleanup_sleeper(child) == 1);
    mu_assert("cleanup recognizes an already reaped child", cleanup_sleeper(child) == 0);
    return NULL;
}

static char *test_sleeper_cleanup_kills_running_child(void)
{
    const pid_t child = fork();
    if (child == 0) {
        /* pause() returns only after a caught signal, so the child runs until
         * the cleanup kills it: the SIGKILL branch is always taken. */
        _exit(pause() < 0 ? 0 : 1);
    }
    mu_assert("fork running child", child > 0);
    mu_assert("cleanup kills and reaps a running child", cleanup_sleeper(child) == 1);
    mu_assert("cleanup recognizes the killed child as reaped", cleanup_sleeper(child) == 0);
    return NULL;
}

static int set_fd_nonblock(int fd)
{
    const int flags = fcntl(fd, F_GETFL);
    if (flags < 0)
        return -1;
    const unsigned next_flags = (unsigned)flags | (unsigned)O_NONBLOCK;
    return fcntl(fd, F_SETFL, (int)next_flags) < 0 ? -1 : 0;
}

/* Returns poll()'s result for input on fd: above 0 once a byte or end-of-file is
 * waiting, 0 on timeout, -1 on error. A probe instead of read() keeps the
 * byte-sized pipe checks free of flawfinder's buffer findings. */
static int pipe_input_ready(int fd, int timeout_ms)
{
    struct pollfd probe = {.fd = fd, .events = POLLIN, .revents = 0};
    return poll(&probe, 1u, timeout_ms);
}

/* Waits up to 30 s for the ready byte; returns 1 once at least one byte is
 * readable, 0 on end-of-file without a byte, a timeout or an error. */
static int wait_pipe_byte(int fd)
{
    int ready = -1;
    for (unsigned i = 0u; i < 64u; i++) {
        ready = pipe_input_ready(fd, 30000);
        if (ready >= 0 || errno != EINTR)
            break;
    }
    int waiting = 0;
    if (ready <= 0 || ioctl(fd, FIONREAD, &waiting) != 0)
        return 0;
    return waiting >= 1 ? 1 : 0;
}

static void run_wait_sleeper_child(int ready_write_fd, int hold_read_fd)
{
    if (set_fd_nonblock(hold_read_fd) != 0)
        _exit(2);
    if (write(ready_write_fd, "1", 1u) != 1 || close(ready_write_fd) != 0)
        _exit(2);
    for (unsigned step = 0u; step < 400u; step++) {
        if (pipe_input_ready(hold_read_fd, 0) != 0)
            break;
        const struct timespec pause = {0, 10000000L};
        if (nanosleep(&pause, NULL) != 0 && errno != EINTR)
            break;
    }
    if (close(hold_read_fd) != 0)
        _exit(2);
    _exit(0);
}

static void run_pipe_eintr_sender(pid_t parent_pid, int ready_read_fd, int stop_read_fd)
{
    const int got_byte = wait_pipe_byte(ready_read_fd);
    if (close(ready_read_fd) != 0 || got_byte != 1)
        _exit(2);
    if (set_fd_nonblock(stop_read_fd) != 0)
        _exit(2);
    for (unsigned step = 0u; step < 4000u; step++) {
        if (pipe_input_ready(stop_read_fd, 0) != 0)
            break;
        if (kill(parent_pid, SIGUSR1) != 0)
            break;
        const struct timespec pause = {0, 500000L};
        if (nanosleep(&pause, NULL) != 0 && errno != EINTR)
            break;
    }
    if (close(stop_read_fd) != 0)
        _exit(2);
    _exit(0);
}

/* Calls vmaf_dnn_cosign_wait() and sets @p mask_kept to 1 when the calling
 * thread's signal mask holds the same probe signals afterwards. The reap phase
 * blocks every catchable signal and must restore the caller's mask. */
static int cosign_wait_keeping_mask(pid_t child, int *mask_kept)
{
    static const int probes[] = {SIGUSR1, SIGUSR2, SIGALRM, SIGTERM, SIGINT, SIGCHLD};
    sigset_t before;
    sigset_t after;
    *mask_kept = 0;
    if (sigprocmask(SIG_BLOCK, NULL, &before) != 0)
        return -EIO;
    const int rc = vmaf_dnn_cosign_wait(child);
    if (sigprocmask(SIG_BLOCK, NULL, &after) != 0)
        return rc;
    int same = 1;
    for (size_t i = 0u; i < sizeof(probes) / sizeof(probes[0]); i++)
        same = same && sigismember(&before, probes[i]) == sigismember(&after, probes[i]);
    *mask_kept = same;
    return rc;
}

/* Each process keeps two ends of the three pipes. Attempt all four closes. */
static int close_unused_ends(int a, int b, int c, int d)
{
    const int first = close(a);
    const int second = close(b);
    const int third = close(c);
    const int fourth = close(d);
    return first == 0 && second == 0 && third == 0 && fourth == 0;
}

static char *check_wait_result(pid_t child, pid_t sender, int stop_fd, int hold_fd, int closed)
{
    int mask_kept = 0;
    const int wait_rc = closed ? cosign_wait_keeping_mask(child, &mask_kept) : -EIO;
    const int closed_stop = close(stop_fd);
    const pid_t reaped_sender = wait_helper_pid(sender, 0);
    const int leaked = cleanup_sleeper(child);
    const int closed_hold = close(hold_fd);
    mu_assert("wait helper pipe cleanup", closed && closed_stop == 0 && closed_hold == 0);
    mu_assert("reap wait helpers", reaped_sender == sender && leaked >= 0);
    mu_assert("cosign wait returns -EINTR at retry cap", wait_rc == -EINTR);
    mu_assert("cosign child reaped before vmaf_dnn_cosign_wait returns", leaked == 0);
    mu_assert("caller signal mask restored after the reap", mask_kept);
    return NULL;
}

/* The SIGUSR1 sender keeps firing until stop_pipe closes, which happens only
 * after vmaf_dnn_cosign_wait() returns, so it interrupts both the bounded wait
 * and the reap that follows it. */
static char *drive_cosign_wait_eintr(int *ready_pipe, int *hold_pipe, int *stop_pipe)
{
    const pid_t self = getpid();
    const pid_t child = fork();
    if (child < 0)
        return "fork sleeper child";
    if (child == 0) {
        if (!close_unused_ends(ready_pipe[0], hold_pipe[1], stop_pipe[0], stop_pipe[1]))
            _exit(2);
        run_wait_sleeper_child(ready_pipe[1], hold_pipe[0]);
    }
    const pid_t sender = fork();
    if (sender < 0) {
        return cleanup_sleeper(child) < 0 ? "reap sleeper after fork failure" : "fork sender child";
    }
    if (sender == 0) {
        if (!close_unused_ends(ready_pipe[1], hold_pipe[0], hold_pipe[1], stop_pipe[1]))
            _exit(2);
        run_pipe_eintr_sender(self, ready_pipe[0], stop_pipe[0]);
    }
    const int closed = close_unused_ends(ready_pipe[0], ready_pipe[1], hold_pipe[0], stop_pipe[0]);
    return check_wait_result(child, sender, stop_pipe[1], hold_pipe[1], closed);
}

static char *open_and_drive_wait_pipes(void)
{
    int ready_pipe[2] = {-1, -1};
    int hold_pipe[2] = {-1, -1};
    int stop_pipe[2] = {-1, -1};
    if (pipe(ready_pipe) != 0)
        return "open ready pipe";
    if (pipe(hold_pipe) != 0) {
        const int c0 = close(ready_pipe[0]);
        const int c1 = close(ready_pipe[1]);
        return (c0 == 0 && c1 == 0) ? "open hold pipe" : "close ready pipe";
    }
    if (pipe(stop_pipe) != 0) {
        const int closed = (close(hold_pipe[0]) == 0) + (close(hold_pipe[1]) == 0) +
                           (close(ready_pipe[0]) == 0) + (close(ready_pipe[1]) == 0);
        return closed == 4 ? "open stop pipe" : "close wait pipes";
    }
    return drive_cosign_wait_eintr(ready_pipe, hold_pipe, stop_pipe);
}

static char *test_cosign_wait_reaps_child_on_eintr_cap(void)
{
    struct sigaction sa = {0};
    struct sigaction old_sa = {0};
    sa.sa_handler = noop_sigusr1_handler;
    if (sigemptyset(&sa.sa_mask) != 0 || sigaction(SIGUSR1, &sa, &old_sa) != 0)
        return "install SIGUSR1 handler";
    sigset_t usr1_mask;
    sigset_t old_mask;
    char *msg = "unblock SIGUSR1";
    if (sigemptyset(&usr1_mask) == 0 && sigaddset(&usr1_mask, SIGUSR1) == 0 &&
        sigprocmask(SIG_UNBLOCK, &usr1_mask, &old_mask) == 0) {
        msg = open_and_drive_wait_pipes();
        if (sigprocmask(SIG_SETMASK, &old_mask, NULL) != 0)
            msg = "restore SIGUSR1 signal mask";
    }
    if (sigaction(SIGUSR1, &old_sa, NULL) != 0)
        return "restore SIGUSR1 handler";
    return msg;
}

/* A sibling of @p other is not its parent: terminating it must send nothing. */
static void run_foreign_terminate_child(pid_t other)
{
    _exit(vmaf_dnn_cosign_terminate(other) == -EINTR ? 0 : 1);
}

/* Live until the write end of @p gate closes, then exit 0; exit 1 after a minute.
 * POLLIN is requested although nothing is written: macOS watches a descriptor
 * only for requested events, so with none its poll() misses the hang-up. */
static void run_gated_bystander(const int gate[2])
{
    struct pollfd hangup = {.fd = gate[0], .events = POLLIN, .revents = 0};
    const int released =
        close(gate[1]) == 0 && poll(&hangup, 1, 60000) == 1 && (hangup.revents & POLLHUP) != 0;
    _exit(released ? 0 : 1);
}

/* The bystander is released only after the call and its exit status is awaited:
 * a signal sent to it shows there even when it was still pending. */
static char *test_cosign_terminate_spares_foreign_process(void)
{
    int gate[2] = {-1, -1};
    mu_assert("create the bystander gate", pipe(gate) == 0);
    const pid_t bystander = fork();
    if (bystander == 0)
        run_gated_bystander(gate);
    const pid_t caller = bystander > 0 ? fork() : -1;
    if (caller == 0)
        run_foreign_terminate_child(bystander);
    int called = 0;
    const int call_reaped = caller > 0 && waitpid(caller, &called, 0) == caller;
    const int released = close(gate[1]) == 0;
    int spared = 0;
    const int reaped = bystander > 0 && waitpid(bystander, &spared, 0) == bystander;
    const int closed = close(gate[0]) == 0;
    mu_assert("run the foreign terminate call", call_reaped && WIFEXITED(called));
    mu_assert("foreign terminate returns -EINTR", WEXITSTATUS(called) == 0);
    mu_assert("release and reap the bystander", released && reaped && closed);
    mu_assert("a process that is not a child gets no signal",
              WIFEXITED(spared) && WEXITSTATUS(spared) == 0);
    return NULL;
}

static char *test_cosign_wait_exit_outcomes(void)
{
    const pid_t ok_child = fork();
    mu_assert("fork ok child", ok_child >= 0);
    if (ok_child == 0)
        _exit(0);
    mu_assert("zero exit returns 0", vmaf_dnn_cosign_wait(ok_child) == 0);

    const pid_t fail_child = fork();
    mu_assert("fork failing child", fail_child >= 0);
    if (fail_child == 0)
        _exit(1);
    mu_assert("nonzero exit returns -EPROTO", vmaf_dnn_cosign_wait(fail_child) == -EPROTO);
    return NULL;
}

static char *check_custom_registry_outcome(const char *dir, int expected_err,
                                           enum spawn_expectation spawn, char *path, char *record)
{
    int status = 0;
    mu_assert_msg(verify_named_on_path(dir, "x.onnx", dir, &status));
    mu_assert_msg(check_invocation(dir, spawn, path, record));
    if (spawn == SPAWN_ONCE)
        mu_assert_msg(check_copy_observation_named(dir, "x.onnx.sigstore.json", NULL));
    mu_assert("unexpected custom registry verification status", status == expected_err);
    return NULL;
}

static char *run_custom_registry_in_dir(const char *reg_body, int expected_err,
                                        enum spawn_expectation spawn, char *dir, char *path,
                                        char *record)
{
    if (setup_scratch_dir(dir, TEST_BUFFER_256, "custom_reg") != 0)
        return "create custom registry directory";
    const char *missing = NULL;
    char *msg = stage_fake_cosign_files(dir, reg_body, "x.onnx", "x.onnx.sigstore.json",
                                        k_bundle_tag, 0, &missing);
    const int need_skip = !msg && spawn == SPAWN_ONCE && missing != NULL;
    if (!msg && !need_skip)
        msg = check_custom_registry_outcome(dir, expected_err, spawn, path, record);
    if (cleanup_fake_cosign_fixture(dir) != 0)
        return "remove custom registry fixture";
    return need_skip ? skip_missing_stub_tool(missing) : msg;
}

static char *run_custom_registry_case(const char *reg_body, int expected_err,
                                      enum spawn_expectation spawn)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = (dir && path && record) ?
                    run_custom_registry_in_dir(reg_body, expected_err, spawn, dir, path, record) :
                    "allocation failed";
    free(record);
    free(path);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}

/* Verify with a registry path that is a basename in the working directory
 * @p dir. Every later test runs relative to the caller's working directory, so
 * restoring it is checked. */
static char *verify_basename_registry(const char *dir, char *cwd_save, int *status)
{
    mu_assert("getcwd", getcwd(cwd_save, TEST_BUFFER_4096) != NULL);
    char *path_save = NULL;
    mu_assert("save PATH", save_env("PATH", &path_save) == 0);
    const int entered = setenv("PATH", dir, 1) == 0 && chdir(dir) == 0;
    if (entered)
        *status = vmaf_dnn_verify_signature("/tmp/x.onnx", "registry.json");
    const int cwd_restored = chdir(cwd_save);
    const int path_restored = restore_env("PATH", path_save);
    mu_assert("restore cwd", cwd_restored == 0);
    mu_assert("restore PATH", path_restored == 0);
    mu_assert("enter the registry directory", entered);
    return NULL;
}

static char *check_basename_registry(const char *dir, char *cwd_save, char *path, char *record)
{
    int status = -1;
    mu_assert_msg(verify_basename_registry(dir, cwd_save, &status));
    mu_assert_msg(check_invocation(dir, SPAWN_ONCE, path, record));
    mu_assert_msg(check_copy_observation_named(dir, "x.onnx.sigstore.json", NULL));
    mu_assert("basename registry is opened and its bundle verified", status == 0);
    return NULL;
}

static char *run_basename_registry_in_dir(char *dir, char *cwd_save, char *path, char *record)
{
    static const char body[] = "{\"models\":[{\"id\":\"x\",\"onnx\":\"x.onnx\",\"sha256\":\"00\","
                               "\"sigstore_bundle\":\"x.onnx.sigstore.json\"}]}";
    if (setup_scratch_dir(dir, TEST_BUFFER_256, "noslash") != 0)
        return "create basename registry directory";
    const char *missing = NULL;
    char *msg = stage_fake_cosign_files(dir, body, "x.onnx", "x.onnx.sigstore.json", k_bundle_tag,
                                        0, &missing);
    if (!msg && !missing)
        msg = check_basename_registry(dir, cwd_save, path, record);
    if (cleanup_fake_cosign_fixture(dir) != 0)
        return "remove basename registry fixture";
    return !msg && missing ? skip_missing_stub_tool(missing) : msg;
}

static char *test_verify_registry_no_slash_in_path(void)
{
    char *tmpdir_save = NULL;
    mu_assert_msg(enter_tmp_env(&tmpdir_save));
    char *dir = calloc(TEST_BUFFER_256, 1u);
    char *cwd_save = calloc(TEST_BUFFER_4096, 1u);
    char *path = calloc(TEST_BUFFER_512, 1u);
    char *record = calloc(1u, sizeof("1"));
    char *msg = (dir && cwd_save && path && record) ?
                    run_basename_registry_in_dir(dir, cwd_save, path, record) :
                    "allocation failed";
    free(record);
    free(path);
    free(cwd_save);
    free(dir);
    return leave_tmp_env(tmpdir_save, msg);
}
#endif /* !TINY_VERIFY_UMASK_ONLY */
#endif /* !_WIN32 */

#if !TINY_VERIFY_UMASK_ONLY
#ifdef _WIN32
static char *test_verify_fifo_bundle(void)
{
    return fprintf(stderr, "SKIP FIFO: Windows lacks mkfifo\n") < 0 ? "write FIFO skip reason" :
                                                                      NULL;
}

static char *test_verify_windows_returns_enosys(void)
{
    const int err = vmaf_dnn_verify_signature("C:\\fake.onnx", NULL);
    mu_assert("Windows path -> -ENOSYS", err == -ENOSYS);
    return NULL;
}
#endif

static const MuTest common_tests[] = {
    MU_TEST(test_verify_null_path),
    MU_TEST(test_verify_fifo_bundle),
};

#ifndef _WIN32
static const MuTest platform_tests[] = {
    MU_TEST(test_cosign_wait_exit_outcomes),
    MU_TEST(test_sleeper_cleanup_kills_running_child),
    MU_TEST(test_sleeper_cleanup_detects_unreaped_child),
    MU_TEST(test_cosign_wait_reaps_child_on_eintr_cap),
    MU_TEST(test_cosign_terminate_spares_foreign_process),
    MU_TEST(test_tmpdir_setup_failure_cleans_up_directories),
    MU_TEST(test_child_path_buffer_boundary),
    MU_TEST(test_verify_missing_registry),
    MU_TEST(test_verify_registry_allocation_failure),
    MU_TEST(test_verify_no_matching_entry),
    MU_TEST(test_verify_missing_bundle),
    MU_TEST(test_verify_entry_without_bundle),
    MU_TEST(test_verify_ignores_next_objects_bundle),
    MU_TEST(test_verify_whitespace_to_end),
    MU_TEST(test_verify_escaped_registry_names_accepted),
    MU_TEST(test_verify_ignores_root_object_fields),
    MU_TEST(test_verify_ignores_root_non_string_fields),
    MU_TEST(test_verify_ignores_nested_entry_object),
    MU_TEST(test_verify_truncated_after_match_rejected),
    MU_TEST(test_verify_default_registry_missing),
    MU_TEST(test_verify_default_registry_no_slash_in_onnx),
    MU_TEST(test_verify_registry_no_slash_in_path),
    MU_TEST(test_verify_bundle_is_directory),
    MU_TEST(test_verify_symlinked_bundle_rejected),
    MU_TEST(test_verify_bundle_over_cap_rejected),
    MU_TEST(test_verify_bundle_at_cap_accepted),
    MU_TEST(test_verify_registry_over_cap_rejected),
    MU_TEST(test_verify_malformed_onnx_no_colon),
    MU_TEST(test_verify_malformed_onnx_no_open_quote),
    MU_TEST(test_verify_malformed_onnx_no_close_quote),
    MU_TEST(test_verify_malformed_bundle_no_colon),
    MU_TEST(test_verify_malformed_bundle_no_open_quote),
    MU_TEST(test_verify_malformed_bundle_no_close_quote),
    MU_TEST(test_verify_cosign_path_empty_string),
    MU_TEST(test_verify_cosign_not_on_path),
    MU_TEST(test_verify_cosign_path_too_long),
    MU_TEST(test_verify_cosign_path_at_max_searches),
    MU_TEST(test_verify_cosign_skips_overlong_segment),
    MU_TEST(test_rejection_detects_invocation),
    MU_TEST(test_cleanup_requires_enoent),
    MU_TEST(test_bundle_files_equal_rejects_mismatch),
    MU_TEST(test_verify_copy_uses_private_directory),
    MU_TEST(test_verify_cosign_success),
    MU_TEST(test_verify_cosign_nonzero_exit),
    MU_TEST(test_verify_wrong_owner_rejected),
    MU_TEST(test_verify_previous_owner_rejected),
    MU_TEST(test_verify_prefix_identity_rejected),
    MU_TEST(test_verify_suffix_identity_rejected),
    MU_TEST(test_verify_cosign_gets_anchored_identity),
    MU_TEST(test_tmpdir_requires_absolute_path),
    MU_TEST(test_tmpdir_requires_directory),
    MU_TEST(test_tmpdir_requires_writable_directory),
    MU_TEST(test_tmpdir_rejects_unprotected_shared_directory),
    MU_TEST(test_tmpdir_accepts_sticky_shared_tmp),
    MU_TEST(test_tmpdir_accepts_private_dir_under_0755_parent),
    MU_TEST(test_tmpdir_rejects_unprotected_shared_ancestor),
    MU_TEST(test_tmpdir_mode_rule),
    MU_TEST(test_tmpdir_rejects_symlink_into_shared_parent),
    MU_TEST(test_tmpdir_rejects_other_owner),
    MU_TEST(test_verify_rejects_mismatched_bundle_name),
    MU_TEST(test_verify_bundle_rejects_absolute_path),
    MU_TEST(test_verify_bundle_suffix_overflow),
    MU_TEST(test_verify_bundle_join_overflow),
};
#else
static const MuTest platform_tests[] = {
    MU_TEST(test_verify_windows_returns_enosys),
};
#endif
#endif /* !TINY_VERIFY_UMASK_ONLY */

/* Run tiny model verification tests and return the first failure message, or NULL on success. */
char *run_tests(void)
{
#if TINY_VERIFY_UMASK_ONLY
#ifdef _WIN32
    mu_skipped = 1;
    return NULL;
#else
    mu_run_test(test_umask_cleanup_failure_beats_missing_tool_skip);
    mu_run_test(test_verify_restrictive_umask_accepted);
    return NULL;
#endif
#else
    char *msg = mu_run_table(common_tests, MU_TABLE_LEN(common_tests));
    if (msg)
        return msg;
    return mu_run_table(platform_tests, MU_TABLE_LEN(platform_tests));
#endif
}

/* NOLINTEND(modernize-use-nullptr) */

/* NOLINTEND(concurrency-mt-unsafe) */
