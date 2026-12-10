/*
 * fwdiag.c — 六槽滤光轮换片 / 接班诊断 Linux ELF 台架样例
 *
 * 一个可执行文件, 原有五个交班子命令:
 *
 *   fwdiag init    --shm /fwdiag-<id> [--start-slot 5] [--slots 6]
 *                    创建并初始化 POSIX 共享状态 (含进程共享健壮互斥锁)。
 *   fwdiag bench   --shm /fwdiag-<id> [--move-ms 700]
 *                    滤片轮台架: 收令 -> 运动 -> 到位更新编码器; 走完所有已收指令。
 *   fwdiag old     --shm /fwdiag-<id> --scenario <normal|exit-before-command|
 *                                                  exit-after-receive>
 *                    前任驱动: 持有 handover 健壮锁交班; 异常场景下持锁 _exit。
 *   fwdiag new     --shm /fwdiag-<id> --mode <wait|poll> [--wait-timeout-ms N]
 *                    接班驱动: 取锁并如实记录 pthread_mutex_lock 返回值;
 *                    EOWNERDEAD 后 pthread_mutex_consistent, 依据指令台账决定
 *                    补发一条或跟随在途指令; wait 等到位 / poll 先报转动中。
 *   fwdiag status  --shm /fwdiag-<id>
 *                    读取台架终态快照 (单行 JSON)。
 *   fwdiag unlink  --shm /fwdiag-<id>
 *                    删除共享内存对象。
 *
 * 新增的“采光 / 换片争用”子命令 (独立 shm 布局, 原接口不受影响):
 *
 *   fwdiag sample-init   --shm NAME [--start-slot 5] [--slots 6] [--step-ms 200]
 *                        --mode read-priority|sealed --swap-at-ms 60
 *                        --limit-ms 400
 *                        --probe <arrive_ms>:<exposure_ms> [--probe ...]
 *   fwdiag sample-bench  --shm NAME
 *   fwdiag sample-probe  --shm NAME --probe-id N
 *   fwdiag sample-swap   --shm NAME
 *   fwdiag sample-start  --shm NAME      (全部进程 ready 后统一起跑并设 t0)
 *   fwdiag sample-status --shm NAME
 *
 * 轮体“到位槽”由 POSIX 进程共享读写锁保护:
 *   - 探头整段曝光持有读锁 => 同槽并行曝光, 转动中无法开拍,
 *     每路首尾必然读到同一到位槽;
 *   - 换片进程以写锁独占 => 读优先模式下新探头可不断插队, 把换片拖到
 *     时限 (ETIMEDOUT, 不发令); 封口模式先挡住新探头, 等在途曝光收拍、
 *     新槽到位后让它们并行开拍; 一旦超时则暂缓探头立即回原槽,
 *     与仍在途的曝光并行。
 *
 * 编译: make
 * 链接: gcc -O2 -Wall -Wextra -pthread c/fwdiag.c -o bin/fwdiag
 *
 * 约定: 每次试验使用全新的 shm 名, 因此各次试验互不污染。
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <stdarg.h>
#include <errno.h>
#include <unistd.h>
#include <fcntl.h>
#include <time.h>
#include <signal.h>
#include <pthread.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>

#define FW_SLOTS_DEFAULT   6
#define FW_MAX_CMDS        16
#define FW_MAGIC           0x46574431u  /* "FWD1" */
#define FW_VERSION         1u

/* 指令生命周期 */
enum { CMD_QUEUED = 1, CMD_RECEIVED = 2, CMD_DONE = 3 };
/* 轮体相位 */
enum { PHASE_IDLE = 0, PHASE_MOVING = 1, PHASE_SETTLED = 2 };

#define OLD_EXIT_BEFORE_SEND   30   /* 模拟前任在发令前持锁崩溃 */
#define OLD_EXIT_AFTER_RECV    31   /* 模拟前任在台架收令后、到位前持锁崩溃 */
#define NEW_EXIT_TIMEOUT       6
#define USAGE_EXIT             2

typedef struct {
    uint32_t seq;
    int      from_slot;
    int      to_slot;
    int      state;                 /* CMD_* */
    uint64_t issued_ms;
    uint64_t recv_ms;
    uint64_t done_ms;
} fw_cmd_t;

/*
 * 全部进程共享的状态, 放在 shm_open + mmap 的共享页里。
 *
 * handover : 两任驱动之间的交班锁 —— PTHREAD_PROCESS_SHARED +
 *            PTHREAD_MUTEX_ROBUST, 正是被测对象 (取锁返回 0 / EOWNERDEAD)。
 * state    : 普通进程共享互斥锁, 保护轮体状态与指令台账 (数据面)。
 * cmd_cv   : 驱动 -> 台架, 有新指令入队。
 * recv_cv  : 台架 -> 前任, 台架已实收。
 * done_cv  : 台架 -> 接班, 某条指令已走完、编码器更新。
 */
typedef struct {
    uint32_t magic;
    uint32_t version;
    int      slots;
    int      start_slot;
    int      encoder_slot;          /* 编码器最近一次到位读数 */
    int      target_slot;           /* 当前/最近目标槽 */
    int      phase;                 /* PHASE_* */

    uint32_t next_seq;
    uint32_t cmd_issued;            /* 驱动入队条数 */
    uint32_t bench_received;        /* 台架实收条数 */
    uint32_t bench_completed;       /* 台架走完条数 */

    uint32_t old_pid;
    uint32_t new_pid;
    int      old_lock_ret;          /* 前任 pthread_mutex_lock 实际返回 */
    int      new_lock_ret;          /* 接班 pthread_mutex_lock 实际返回 */
    int      new_consistent_called; /* 是否调用 pthread_mutex_consistent */
    int      new_consistent_ret;

    int      bench_stop;
    uint64_t created_ms;

    pthread_mutex_t handover;
    pthread_mutex_t state;
    pthread_cond_t  cmd_cv;
    pthread_cond_t  recv_cv;
    pthread_cond_t  done_cv;

    fw_cmd_t cmds[FW_MAX_CMDS];
} fw_shm_t;

/* ---------------- 小工具 ---------------- */

static uint64_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)(ts.tv_nsec / 1000000L);
}

static void emit_json(const char *s)
{
    fputs(s, stdout);
    fputc('\n', stdout);
    fflush(stdout);
}

typedef struct {
    char *p;
    size_t left;
} jb_t;

static void jb_init(jb_t *b, char *buf, size_t n)
{
    b->p = buf;
    b->left = n;
    if (n) buf[0] = '\0';
}

static void jb_add(jb_t *b, const char *fmt, ...)
{
    if (b->left == 0) return;
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(b->p, b->left, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    if ((size_t)n >= b->left) {
        b->p += b->left;
        b->left = 0;
    } else {
        b->p += n;
        b->left -= (size_t)n;
    }
}

static const char *arg_value(int argc, char **argv, const char *key,
                             const char *def)
{
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], key) == 0) {
            if (i + 1 < argc) return argv[i + 1];
            return def;
        }
    }
    return def;
}

static int arg_has(int argc, char **argv, const char *key)
{
    for (int i = 1; i < argc; i++)
        if (strcmp(argv[i], key) == 0) return 1;
    return 0;
}

static const char *state_name(int st)
{
    switch (st) {
    case CMD_QUEUED:   return "queued";
    case CMD_RECEIVED:  return "received";
    case CMD_DONE:      return "done";
    default:            return "free";
    }
}

static const char *phase_name(int ph)
{
    switch (ph) {
    case PHASE_MOVING:   return "moving";
    case PHASE_SETTLED:  return "settled";
    default:             return "idle";
    }
}

static const char *errno_name(int e)
{
    if (e == 0) return "OK";
    if (e == EOWNERDEAD) return "EOWNERDEAD";
    if (e == ENOTRECOVERABLE) return "ENOTRECOVERABLE";
    if (e == ETIMEDOUT) return "ETIMEDOUT";
    return strerror(e);
}

/* ---------------- 共享内存 ---------------- */

static fw_shm_t *map_shm(const char *name, int create)
{
    int flags = O_RDWR | (create ? O_CREAT : 0);
    int fd = shm_open(name, flags, 0666);
    if (fd < 0) {
        fprintf(stderr, "fwdiag: shm_open(%s): %s\n", name, strerror(errno));
        return NULL;
    }
    if (create) {
        if (ftruncate(fd, (off_t)sizeof(fw_shm_t)) != 0) {
            fprintf(stderr, "fwdiag: ftruncate: %s\n", strerror(errno));
            close(fd);
            return NULL;
        }
    }
    void *mem = mmap(NULL, sizeof(fw_shm_t), PROT_READ | PROT_WRITE,
                     MAP_SHARED, fd, 0);
    int saved = errno;
    close(fd);
    if (mem == MAP_FAILED) {
        fprintf(stderr, "fwdiag: mmap(%s): %s\n", name, strerror(saved));
        return NULL;
    }
    return (fw_shm_t *)mem;
}

/* 在持有 s->state 锁时把指令台账写成 JSON 数组片段 */
static void append_commands_json(jb_t *jb, const fw_shm_t *s)
{
    jb_add(jb, "[");
    int first = 1;
    for (int i = 0; i < FW_MAX_CMDS; i++) {
        const fw_cmd_t *c = &s->cmds[i];
        if (c->seq == 0) continue;
        if (!first) jb_add(jb, ",");
        first = 0;
        jb_add(jb,
               "{\"seq\":%u,\"from_slot\":%d,\"to_slot\":%d,"
               "\"state\":\"%s\",\"issued_ms\":%llu,\"recv_ms\":%llu,"
               "\"done_ms\":%llu}",
               c->seq, c->from_slot, c->to_slot, state_name(c->state),
               (unsigned long long)c->issued_ms,
               (unsigned long long)c->recv_ms,
               (unsigned long long)c->done_ms);
    }
    jb_add(jb, "]");
}

/* ---------------- init / unlink / status / version ---------------- */

static int cmd_init(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag init: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    int start_slot = atoi(arg_value(argc, argv, "--start-slot", "5"));
    int slots = atoi(arg_value(argc, argv, "--slots", "6"));
    if (slots < 2 || slots > 128) slots = FW_SLOTS_DEFAULT;
    if (start_slot < 0 || start_slot >= slots) start_slot = 0;

    fw_shm_t *s = map_shm(name, 1);
    if (!s) return 1;

    /* 全新一页 (ftruncate 本就清零, 这里显式保证) */
    memset(s, 0, sizeof(*s));

    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_setpshared(&ma, PTHREAD_PROCESS_SHARED);
    pthread_mutexattr_setrobust(&ma, PTHREAD_MUTEX_ROBUST);
    int rc = pthread_mutex_init(&s->handover, &ma);
    pthread_mutexattr_destroy(&ma);
    if (rc != 0) {
        fprintf(stderr, "fwdiag: handover mutex init: %s\n", strerror(rc));
        return 1;
    }

    pthread_mutexattr_t ms;
    pthread_mutexattr_init(&ms);
    pthread_mutexattr_setpshared(&ms, PTHREAD_PROCESS_SHARED);
    rc = pthread_mutex_init(&s->state, &ms);
    pthread_mutexattr_destroy(&ms);
    if (rc != 0) {
        fprintf(stderr, "fwdiag: state mutex init: %s\n", strerror(rc));
        return 1;
    }

    pthread_condattr_t ca;
    pthread_condattr_init(&ca);
    pthread_condattr_setpshared(&ca, PTHREAD_PROCESS_SHARED);
    pthread_cond_init(&s->cmd_cv, &ca);
    pthread_cond_init(&s->recv_cv, &ca);
    pthread_cond_init(&s->done_cv, &ca);
    pthread_condattr_destroy(&ca);

    s->magic = FW_MAGIC;
    s->version = FW_VERSION;
    s->slots = slots;
    s->start_slot = start_slot;
    s->encoder_slot = start_slot;   /* 中断后编码器仍指原槽 */
    s->target_slot = -1;
    s->phase = PHASE_IDLE;
    s->created_ms = now_ms();

    char buf[1024];
    jb_t jb;
    jb_init(&jb, buf, sizeof(buf));
    jb_add(&jb,
           "{\"ok\":true,\"command\":\"init\",\"shm\":\"%s\","
           "\"sizeof_shm\":%zu,\"slots\":%d,\"start_slot\":%d,"
           "\"encoder_slot\":%d,\"robust_mutex\":\"PTHREAD_PROCESS_SHARED+"
           "PTHREAD_MUTEX_ROBUST\"}",
           name, sizeof(fw_shm_t), slots, start_slot, start_slot);
    emit_json(buf);
    return 0;
}

static int cmd_unlink(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag unlink: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    int rc = shm_unlink(name);
    char buf[256];
    jb_t jb;
    jb_init(&jb, buf, sizeof(buf));
    jb_add(&jb, "{\"ok\":true,\"command\":\"unlink\",\"shm\":\"%s\","
                "\"unlinked\":%s",
           name, rc == 0 ? "true" : "false");
    if (rc != 0 && errno != ENOENT)
        jb_add(&jb, ",\"error\":\"%s\"", strerror(errno));
    jb_add(&jb, "}");
    emit_json(buf);
    return 0;
}

static int cmd_status(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag status: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    fw_shm_t *s = map_shm(name, 0);
    if (!s) return 1;
    if (s->magic != FW_MAGIC) {
        fprintf(stderr, "fwdiag status: bad magic (not initialized?)\n");
        return 1;
    }

    char buf[8192];
    jb_t jb;
    jb_init(&jb, buf, sizeof(buf));

    pthread_mutex_lock(&s->state);
    jb_add(&jb,
           "{\"ok\":true,\"command\":\"status\",\"slots\":%d,"
           "\"start_slot\":%d,\"encoder_slot\":%d,\"target_slot\":%d,"
           "\"phase\":\"%s\",\"cmd_issued\":%u,\"bench_received\":%u,"
           "\"bench_completed\":%u,\"handover\":{\"old_pid\":%u,"
           "\"new_pid\":%u,\"old_lock_return\":%d,\"old_lock_return_name\":"
           "\"%s\",\"new_lock_return\":%d,\"new_lock_return_name\":\"%s\","
           "\"new_consistent_called\":%d},\"commands\":",
           s->slots, s->start_slot, s->encoder_slot, s->target_slot,
           phase_name(s->phase), s->cmd_issued, s->bench_received,
           s->bench_completed, s->old_pid, s->new_pid,
           s->old_lock_ret, errno_name(s->old_lock_ret),
           s->new_lock_ret, errno_name(s->new_lock_ret),
           s->new_consistent_called);
    append_commands_json(&jb, s);
    jb_add(&jb, "}");
    pthread_mutex_unlock(&s->state);

    emit_json(buf);
    return 0;
}

static int cmd_version(void)
{
    printf("fwdiag %u.%u (filter-wheel handover diagnostic ELF sample)\n",
           FW_VERSION, 0u);
    printf("EOWNERDEAD=%d (Linux)\n", EOWNERDEAD);
    return 0;
}

static void usage(FILE *out)
{
    fprintf(out,
        "usage: fwdiag <init|bench|old|new|status|unlink|version>\n"
        "  init    --shm /fwdiag-<id> [--start-slot 5] [--slots 6]\n"
        "  bench   --shm /fwdiag-<id> [--move-ms 700]\n"
        "  old     --shm /fwdiag-<id> --scenario "
        "normal|exit-before-command|exit-after-receive [--dwell-ms 0]\n"
        "  new     --shm /fwdiag-<id> --mode wait|poll "
        "[--wait-timeout-ms 15000]\n"
        "  status  --shm /fwdiag-<id>\n"
        "  unlink  --shm /fwdiag-<id>\n"
        "  sample-init   --shm NAME [--start-slot 5] [--slots 6] [--step-ms 200]\n"
        "                --mode read-priority|sealed --swap-at-ms 60\n"
        "                --limit-ms 400\n"
        "                --probe <arrive_ms>:<exposure_ms> [--probe ...]\n"
        "  sample-bench  --shm NAME\n"
        "  sample-probe  --shm NAME --probe-id N\n"
        "  sample-swap   --shm NAME\n"
        "  sample-start  --shm NAME\n"
        "  sample-status --shm NAME\n");
}

/* ---------------- 台架 (bench) ---------------- */

static volatile sig_atomic_t g_bench_stop = 0;

static void bench_signal_handler(int sig)
{
    (void)sig;
    g_bench_stop = 1;
}

/* 调用者持有 s->state; 返回最老的 QUEUED 指令下标, 没有则 -1 */
static int find_queued_locked(const fw_shm_t *s)
{
    for (int i = 0; i < FW_MAX_CMDS; i++) {
        if (s->cmds[i].state == CMD_QUEUED) return i;
    }
    return -1;
}

static int cmd_bench(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag bench: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    int move_ms = atoi(arg_value(argc, argv, "--move-ms", "700"));
    if (move_ms < 20) move_ms = 20;
    if (move_ms > 60000) move_ms = 60000;

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = bench_signal_handler;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    fw_shm_t *s = map_shm(name, 0);
    if (!s) return 1;
    if (s->magic != FW_MAGIC) {
        fprintf(stderr, "fwdiag bench: bad magic\n");
        return 1;
    }

    {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"bench-started\",\"pid\":%u,"
                    "\"move_ms\":%d,\"slots\":%d,\"encoder_slot\":%d}",
               (unsigned)getpid(), move_ms, s->slots, s->encoder_slot);
        emit_json(buf);
    }

    for (;;) {
        pthread_mutex_lock(&s->state);
        int idx = find_queued_locked(s);
        /* 100ms 限时等待: 既及时响应新指令, 也让 SIGTERM 标志最迟
         * 100ms 后被重新检查 (不依赖信号打断 cond_wait 的语义)。 */
        while (idx < 0 && !g_bench_stop && !s->bench_stop) {
            struct timespec idle_ts;
            clock_gettime(CLOCK_REALTIME, &idle_ts);
            idle_ts.tv_nsec += 100L * 1000000L;
            if (idle_ts.tv_nsec >= 1000000000L) {
                idle_ts.tv_sec += 1;
                idle_ts.tv_nsec -= 1000000000L;
            }
            pthread_cond_timedwait(&s->cmd_cv, &s->state, &idle_ts);
            idx = find_queued_locked(s);
        }
        if (g_bench_stop || s->bench_stop) {
            pthread_mutex_unlock(&s->state);
            break;
        }

        fw_cmd_t *c = &s->cmds[idx];
        uint32_t seq = c->seq;
        int from = c->from_slot;
        int to = c->to_slot;

        /* 台架实收: 计数 + 台账状态 + 唤醒前任 */
        c->state = CMD_RECEIVED;
        c->recv_ms = now_ms();
        s->bench_received++;
        s->phase = PHASE_MOVING;
        s->target_slot = to;
        uint32_t received = s->bench_received;
        pthread_cond_broadcast(&s->recv_cv);
        pthread_mutex_unlock(&s->state);

        {
            char buf[512];
            jb_t jb;
            jb_init(&jb, buf, sizeof(buf));
            jb_add(&jb, "{\"event\":\"bench-received\",\"seq\":%u,"
                        "\"from_slot\":%d,\"to_slot\":%d,"
                        "\"bench_received\":%u,\"phase\":\"moving\"}",
                   seq, from, to, received);
            emit_json(buf);
        }

        /* 走完已收指令: 分段睡眠以便及时响应终止信号 */
        uint64_t t0 = now_ms();
        while ((int64_t)(now_ms() - t0) < move_ms) {
            if (g_bench_stop) break;
            usleep(20 * 1000);
        }
        if (g_bench_stop) break;

        /* 到位: 编码器更新到目标槽, 唤醒接班 */
        pthread_mutex_lock(&s->state);
        c->state = CMD_DONE;
        c->done_ms = now_ms();
        s->encoder_slot = to;
        s->target_slot = to;
        s->phase = PHASE_SETTLED;
        s->bench_completed++;
        uint32_t completed = s->bench_completed;
        int enc = s->encoder_slot;
        uint64_t actual = c->done_ms - c->recv_ms;
        pthread_cond_broadcast(&s->done_cv);
        pthread_mutex_unlock(&s->state);

        {
            char buf[512];
            jb_t jb;
            jb_init(&jb, buf, sizeof(buf));
            jb_add(&jb, "{\"event\":\"bench-completed\",\"seq\":%u,"
                        "\"from_slot\":%d,\"to_slot\":%d,"
                        "\"encoder_slot\":%d,\"bench_completed\":%u,"
                        "\"motion_ms\":%llu}",
                   seq, from, to, enc, completed,
                   (unsigned long long)actual);
            emit_json(buf);
        }
    }

    {
        char buf[256];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"bench-stopped\",\"pid\":%u,"
                    "\"bench_received\":%u,\"bench_completed\":%u}",
               (unsigned)getpid(), s->bench_received, s->bench_completed);
        emit_json(buf);
    }
    return 0;
}

/* ---------------- 驱动公共逻辑 ---------------- */

/* 调用者不持锁; 把一条 “从 encoder 当前槽 +1 模 slots” 的指令入队 */
static int issue_advance(fw_shm_t *s, uint32_t *out_seq,
                         int *out_from, int *out_to)
{
    pthread_mutex_lock(&s->state);
    int slot = s->encoder_slot;
    int slots = s->slots > 0 ? s->slots : FW_SLOTS_DEFAULT;
    int target = (slot + 1) % slots;

    int idx = -1;
    for (int i = 0; i < FW_MAX_CMDS; i++) {
        if (s->cmds[i].seq == 0) { idx = i; break; }
    }
    if (idx < 0) {
        pthread_mutex_unlock(&s->state);
        return -1;
    }

    uint32_t seq = s->next_seq + 1;
    s->next_seq = seq;
    fw_cmd_t *c = &s->cmds[idx];
    c->seq = seq;
    c->from_slot = slot;
    c->to_slot = target;
    c->state = CMD_QUEUED;
    c->issued_ms = now_ms();
    s->cmd_issued++;
    s->target_slot = target;

    pthread_cond_signal(&s->cmd_cv);
    pthread_mutex_unlock(&s->state);

    if (out_seq) *out_seq = seq;
    if (out_from) *out_from = slot;
    if (out_to) *out_to = target;
    return 0;
}

/* 等待台架实收至少一条; 返回实收总数, 超时返回 -1 */
static int wait_bench_received(fw_shm_t *s, int timeout_ms)
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec += (time_t)(timeout_ms / 1000);
    ts.tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
    if (ts.tv_nsec >= 1000000000L) {
        ts.tv_sec += 1;
        ts.tv_nsec -= 1000000000L;
    }

    pthread_mutex_lock(&s->state);
    int rc = 0;
    while (s->bench_received == 0) {
        int r = pthread_cond_timedwait(&s->recv_cv, &s->state, &ts);
        if (r == ETIMEDOUT) { rc = -1; break; }
    }
    uint32_t n = s->bench_received;
    pthread_mutex_unlock(&s->state);
    return rc == 0 ? (int)n : -1;
}

static int normalize_scenario(const char *v)
{
    if (!v) return 0;
    if (strcmp(v, "normal") == 0 || strcmp(v, "handover") == 0) return 0;
    if (strcmp(v, "exit-before-command") == 0 ||
        strcmp(v, "dead-before-send") == 0 ||
        strcmp(v, "before-send") == 0 ||
        strcmp(v, "exit_before_command") == 0) return 1;
    if (strcmp(v, "exit-after-receive") == 0 ||
        strcmp(v, "dead-after-recv") == 0 ||
        strcmp(v, "after-recv") == 0 ||
        strcmp(v, "exit_after_recv") == 0) return 2;
    return -1;
}

static const char *scenario_code_name(int kind)
{
    switch (kind) {
    case 1:  return "exit-before-command";
    case 2:  return "exit-after-receive";
    default: return "normal";
    }
}

/* ---------------- 前任驱动 (old) ---------------- */

static int cmd_old(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag old: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    int scenario = normalize_scenario(arg_value(argc, argv, "--scenario",
                                               "normal"));
    if (scenario < 0) {
        fprintf(stderr, "fwdiag old: unknown --scenario\n");
        return USAGE_EXIT;
    }
    int dwell_ms = atoi(arg_value(argc, argv, "--dwell-ms", "0"));
    if (dwell_ms < 0) dwell_ms = 0;

    fw_shm_t *s = map_shm(name, 0);
    if (!s) return 1;
    if (s->magic != FW_MAGIC) {
        fprintf(stderr, "fwdiag old: bad magic\n");
        return 1;
    }

    /* 关键动作 1: 取交班健壮锁。前任正常情况下应得到 0。 */
    int lock_ret = pthread_mutex_lock(&s->handover);
    s->old_lock_ret = lock_ret;
    s->old_pid = (uint32_t)getpid();

    {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"old-locked\",\"role\":\"old\",\"pid\":%u,"
                    "\"scenario\":\"%s\",\"lock_return\":%d,"
                    "\"lock_return_name\":\"%s\"}",
               (unsigned)getpid(), scenario_code_name(scenario),
               lock_ret, errno_name(lock_ret));
        emit_json(buf);
    }

    if (lock_ret != 0) {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"role\":\"old\",\"ok\":false,\"lock_return\":%d,"
                    "\"error\":\"predecessor could not acquire handover\"}",
               lock_ret);
        emit_json(buf);
        return 2;
    }

    if (dwell_ms > 0) usleep((useconds_t)dwell_ms * 1000);

    /* 异常 A: 发令前持锁退出 (模拟驱动崩溃, 不解锁) */
    if (scenario == 1) {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"old-exit\",\"role\":\"old\","
                    "\"timing\":\"before-command\",\"exit_code\":%d,"
                    "\"holding_handover_lock\":true,"
                    "\"commands_issued\":%u}",
               OLD_EXIT_BEFORE_SEND, s->cmd_issued);
        emit_json(buf);
        /* _exit: 不执行 atexit/析构; 内核经 robust list 标记锁主死亡 */
        _exit(OLD_EXIT_BEFORE_SEND);
    }

    /* 正常交班与异常 B 都由前任发出唯一一条 “前进一步” 指令 */
    uint32_t seq = 0;
    int from = -1, to = -1;
    if (issue_advance(s, &seq, &from, &to) != 0) {
        fprintf(stderr, "fwdiag old: command ledger full\n");
        pthread_mutex_unlock(&s->handover);
        return 3;
    }

    {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"command-issued\",\"role\":\"old\","
                    "\"seq\":%u,\"from_slot\":%d,\"to_slot\":%d,"
                    "\"advance\":1,\"slots\":%d}",
               seq, from, to, s->slots);
        emit_json(buf);
    }

    int recv = wait_bench_received(s, 8000);
    if (recv < 0) {
        fprintf(stderr, "fwdiag old: timed out waiting for bench receipt\n");
        pthread_mutex_unlock(&s->handover);
        return 4;
    }

    {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"bench-received-by-old\",\"seq\":%u,"
                    "\"bench_received\":%d}", seq, recv);
        emit_json(buf);
    }

    /* 异常 B: 台架已收令、轮尚未到位, 持锁退出 */
    if (scenario == 2) {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"event\":\"old-exit\",\"role\":\"old\","
                    "\"timing\":\"after-receive-before-arrival\","
                    "\"exit_code\":%d,\"holding_handover_lock\":true,"
                    "\"seq\":%u,\"from_slot\":%d,\"to_slot\":%d,"
                    "\"bench_received\":%d}",
               OLD_EXIT_AFTER_RECV, seq, from, to, recv);
        emit_json(buf);
        _exit(OLD_EXIT_AFTER_RECV);
    }

    /* 正常交班: 指令已被台架实收, 干净释放交班锁后退出 */
    pthread_mutex_unlock(&s->handover);
    {
        char buf[1024];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"role\":\"old\",\"ok\":true,\"scenario\":\"normal\","
                    "\"pid\":%u,\"lock_return\":0,\"lock_return_name\":\"OK\","
                    "\"action\":\"clean-handover-unlocked\","
                    "\"command_seq\":%u,\"from_slot\":%d,\"to_slot\":%d,"
                    "\"bench_received_at_exit\":%d,\"exit_code\":0}",
               (unsigned)getpid(), seq, from, to, recv);
        emit_json(buf);
    }
    return 0;
}

/* ---------------- 接班驱动 (new) ---------------- */

static int cmd_state_by_seq_locked(const fw_shm_t *s, uint32_t seq)
{
    for (int i = 0; i < FW_MAX_CMDS; i++) {
        if (s->cmds[i].seq == seq) return s->cmds[i].state;
    }
    return -1;
}

static int cmd_new(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag new: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    const char *mode = arg_value(argc, argv, "--mode", "wait");
    int timeout_ms = atoi(arg_value(argc, argv, "--wait-timeout-ms", "15000"));
    if (timeout_ms < 100) timeout_ms = 100;

    fw_shm_t *s = map_shm(name, 0);
    if (!s) return 1;
    if (s->magic != FW_MAGIC) {
        fprintf(stderr, "fwdiag new: bad magic\n");
        return 1;
    }

    /* 关键动作 2: 接班实际取锁。返回值原样记录: 0 或 EOWNERDEAD(130)。 */
    int lock_ret = pthread_mutex_lock(&s->handover);
    s->new_lock_ret = lock_ret;
    s->new_pid = (uint32_t)getpid();

    int consistent_called = 0;
    int consistent_ret = 0;
    if (lock_ret == EOWNERDEAD) {
        /* 锁已由本线程持有; 必须先让健壮锁恢复一致再继续使用 */
        consistent_ret = pthread_mutex_consistent(&s->handover);
        consistent_called = 1;
        s->new_consistent_called = 1;
        s->new_consistent_ret = consistent_ret;
    } else if (lock_ret != 0) {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb, "{\"role\":\"new\",\"ok\":false,\"mode\":\"%s\","
                    "\"lock_return\":%d,\"lock_return_name\":\"%s\","
                    "\"error\":\"unexpected lock failure\"}",
               mode, lock_ret, errno_name(lock_ret));
        emit_json(buf);
        return 5;
    }

    /*
     * 交班对账: 在台账里找尚未走完 (queued/received) 的最新指令。
     *  - 存在 => 指令已在台架流水线里, 绝不能补发 (否则 5->0 之后再 +1
     *    就会把目标 0 跳过到 1); 接班只跟踪/等待。
     *  - 不存在 => 前任死于发令前, 台架一条都没收到; 接班补发恰好一条。
     */
    pthread_mutex_lock(&s->state);
    int outstanding_idx = -1;
    for (int i = 0; i < FW_MAX_CMDS; i++) {
        int st = s->cmds[i].state;
        if (st == CMD_QUEUED || st == CMD_RECEIVED) outstanding_idx = i;
    }

    uint32_t seq = 0;
    int from = -1, to = -1;
    const char *decision;
    if (outstanding_idx >= 0) {
        const fw_cmd_t *c = &s->cmds[outstanding_idx];
        seq = c->seq;
        from = c->from_slot;
        to = c->to_slot;
        decision = "follow_existing_in_flight_command";
    } else {
        int slot = s->encoder_slot;
        int slots = s->slots > 0 ? s->slots : FW_SLOTS_DEFAULT;
        to = (slot + 1) % slots;
        int idx = -1;
        for (int i = 0; i < FW_MAX_CMDS; i++) {
            if (s->cmds[i].seq == 0) { idx = i; break; }
        }
        if (idx < 0) {
            pthread_mutex_unlock(&s->state);
            pthread_mutex_unlock(&s->handover);
            fprintf(stderr, "fwdiag new: ledger full\n");
            return 3;
        }
        seq = s->next_seq + 1;
        s->next_seq = seq;
        fw_cmd_t *c = &s->cmds[idx];
        c->seq = seq;
        c->from_slot = slot;
        c->to_slot = to;
        c->state = CMD_QUEUED;
        c->issued_ms = now_ms();
        s->cmd_issued++;
        s->target_slot = to;
        pthread_cond_signal(&s->cmd_cv);
        from = slot;
        decision = "recover_and_issue_single_advance";
    }

    int phase_now = s->phase;
    int enc_now = s->encoder_slot;
    uint32_t received_now = s->bench_received;
    uint32_t completed_now = s->bench_completed;
    pthread_mutex_unlock(&s->state);

    /* 回答风格 B: 先报 “转动中”, 立即交班释放锁, 终态由 status 查询 */
    if (strcmp(mode, "poll") == 0) {
        pthread_mutex_unlock(&s->handover);
        int rotating = (phase_now != PHASE_SETTLED);
        char buf[2048];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"role\":\"new\",\"ok\":true,\"mode\":\"poll\","
               "\"response\":\"initial\",\"pid\":%u,"
               "\"lock_return\":%d,\"lock_return_name\":\"%s\","
               "\"eownerdead\":%s,\"consistent_called\":%s,"
               "\"consistent_ret\":%d,\"decision\":\"%s\","
               "\"command_seq\":%u,\"from_slot\":%d,\"target_slot\":%d,"
               "\"reported_phase\":\"%s\",\"encoder_slot\":%d,"
               "\"bench_received\":%u,\"bench_completed\":%u}",
               (unsigned)getpid(), lock_ret, errno_name(lock_ret),
               lock_ret == EOWNERDEAD ? "true" : "false",
               consistent_called ? "true" : "false", consistent_ret,
               decision, seq, from, to,
               rotating ? "rotating" : "settled", enc_now,
               received_now, completed_now);
        emit_json(buf);
        return 0;
    }

    /* 回答风格 A: 等这条指令到位再应答 */
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec += (time_t)(timeout_ms / 1000);
    ts.tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
    if (ts.tv_nsec >= 1000000000L) {
        ts.tv_sec += 1;
        ts.tv_nsec -= 1000000000L;
    }

    int timed_out = 0;
    pthread_mutex_lock(&s->state);
    while (cmd_state_by_seq_locked(s, seq) != CMD_DONE) {
        int r = pthread_cond_timedwait(&s->done_cv, &s->state, &ts);
        if (r == ETIMEDOUT) { timed_out = 1; break; }
    }

    int final_enc = s->encoder_slot;
    int final_target = s->target_slot;
    uint32_t final_received = s->bench_received;
    uint32_t final_completed = s->bench_completed;
    int final_phase = s->phase;
    fw_cmd_t done_copy;
    memset(&done_copy, 0, sizeof(done_copy));
    for (int i = 0; i < FW_MAX_CMDS; i++) {
        if (s->cmds[i].seq == seq) { done_copy = s->cmds[i]; break; }
    }
    char commands_json[8192];
    jb_t cjb;
    jb_init(&cjb, commands_json, sizeof(commands_json));
    append_commands_json(&cjb, s);
    pthread_mutex_unlock(&s->state);

    pthread_mutex_unlock(&s->handover);

    {
        char buf[12288];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"role\":\"new\",\"ok\":%s,\"mode\":\"wait\","
               "\"response\":\"final\",\"pid\":%u,"
               "\"lock_return\":%d,\"lock_return_name\":\"%s\","
               "\"eownerdead\":%s,\"consistent_called\":%s,"
               "\"consistent_ret\":%d,\"decision\":\"%s\","
               "\"command_seq\":%u,\"from_slot\":%d,\"target_slot\":%d,"
               "\"reported_phase\":\"%s\",\"encoder_slot\":%d,"
               "\"final_encoder_slot\":%d,\"final_target_slot\":%d,"
               "\"bench_received\":%u,\"bench_completed\":%u,"
               "\"timed_out\":%s,\"command\":{\"seq\":%u,\"from_slot\":%d,"
               "\"to_slot\":%d,\"state\":\"%s\"},\"commands\":%s}",
               timed_out ? "false" : "true",
               (unsigned)getpid(), lock_ret, errno_name(lock_ret),
               lock_ret == EOWNERDEAD ? "true" : "false",
               consistent_called ? "true" : "false", consistent_ret,
               decision, seq, from, to,
               timed_out ? "timeout" : phase_name(final_phase),
               enc_now, final_enc, final_target,
               final_received, final_completed,
               timed_out ? "true" : "false",
               done_copy.seq, done_copy.from_slot, done_copy.to_slot,
               state_name(done_copy.state), commands_json);
        emit_json(buf);
    }

    return timed_out ? NEW_EXIT_TIMEOUT : 0;
}

/* ---------------- 采光 / 换片争用台架 ---------------- */

/*
 * 与原交班试验完全独立的 shm 布局: 原 init/bench/old/new/status 使用的
 * fw_shm_t 及其实验语义未做任何改动。
 *
 * 角色 (各自独立 Linux ELF 进程):
 *   sample-bench  轮体: 收到换片令后按 step_ms 走一步, 在锁内更新到位槽;
 *   sample-swap   换片驱动: 在 swap_at_ms 请求换片, 写锁独占, 时限 limit_ms;
 *   sample-probe  探头: 在 arrive_ms 尝试开拍, 整段曝光持读锁。
 *
 * wheel = pthread_rwlock (PTHREAD_PROCESS_SHARED) 是“到位槽”的唯一守卫:
 *   - 探头整段曝光持读锁 => 同槽可并行曝光; 换片写锁持有期间读锁排队,
 *     所以转动中不可能开拍;
 *   - 同一路探头首尾都在同一把读锁内读 slot, 因此必然读到同一到位槽。
 *   - read-priority (PREFER_READER_NP): 新探头不断插队, 换片可被饿死到
 *     limit_ms, 返回 ETIMEDOUT, 此时绝不下发换片令。
 *   - sealed: 内核侧用 PREFER_WRITER_NONRECURSIVE_NP; 另加用户态封口闸门
 *     seal_closed: 请求时刻之后才到达的新探头排队, 等在途曝光收拍、新槽
 *     到位后再并行开拍。若换片仍超时, 闸门放开, 暂缓探头立即回原槽
 *     (encoder_slot 未变), 与仍在途的曝光读锁并行。
 *
 * 锁序: mutex 内绝不阻塞在 wheel 上; wheel 临界区内绝不取 mutex 阻塞等待
 * 其他进程 — 只有同进程内短暂的 mutex 记账, 无死锁环。
 */
#define S_MAX_PROBES  16
#define S_MAX_SAMPLES (2 * S_MAX_PROBES + 8)
#define S_PHASE_IDLE  0
#define S_PHASE_RUN   1
#define S_EV_START    0
#define S_EV_END      1
#define S_EV_SLOT     2

typedef struct {
    uint32_t magic;
    uint32_t version;
    int      slots;
    int      start_slot;
    int      step_ms;
    int      swap_at_ms;
    int      limit_ms;
    int      sealed;

    int      n_probes;
    int      probe_arrive_ms[S_MAX_PROBES];
    int      probe_exposure_ms[S_MAX_PROBES];
    uint32_t probe_pid[S_MAX_PROBES];
    int      probe_deferred[S_MAX_PROBES];
    int      probe_started[S_MAX_PROBES];
    int      probe_finished[S_MAX_PROBES];

    int      encoder_slot;       /* 到位槽 (由 wheel 保护) */
    int      target_slot;
    int      started;
    int      phase;
    int      ready_count;
    uint64_t t0_ms;

    /* 换片驱动 */
    uint32_t swap_pid;
    int      swap_done;
    int      swap_honor;         /* 1 = 下发换片令; 0 = 超时不发令 */
    int      swap_result;        /* 0 / ETIMEDOUT */
    int      swap_req_ms;
    int      swap_locked_ms;
    int      swap_released_ms;
    int      swap_wait_ms;
    int      swap_deferred_count;/* 因封口闸门暂缓的新探头数 */
    int      swap_aborted_count; /* 超时时未及开拍的探头数 */
    int      cmd_seq;
    int      cmd_from;
    int      cmd_to;
    int      issued_ms;
    int      swap_from_slot;
    int      swap_to_slot;

    /* 台架 */
    uint32_t bench_pid;
    int      bench_ready;
    int      bench_received;
    int      bench_completed;
    int      bench_started_ms;
    int      bench_done_ms;

    /* 封口闸门 */
    int      seal_closed;
    int      seal_released_ms;

    int      n_samples;
    struct {
        int      kind;
        int      probe_id;       /* S_EV_SLOT 时为 -1 */
        int      slot;
        uint64_t t_ms;
    } samples[S_MAX_SAMPLES];

    pthread_rwlock_t wheel;
    pthread_mutex_t  mutex;
    pthread_cond_t   cv;
} s_shm_t;

#define S_MAGIC 0x53574150u      /* "SWAP" */

static s_shm_t *map_s_shm(const char *name, int create)
{
    int flags = O_RDWR | (create ? O_CREAT : 0);
    int fd = shm_open(name, flags, 0666);
    if (fd < 0) {
        fprintf(stderr, "fwdiag: shm_open(%s): %s\n", name, strerror(errno));
        return NULL;
    }
    if (create && ftruncate(fd, (off_t)sizeof(s_shm_t)) != 0) {
        fprintf(stderr, "fwdiag: ftruncate: %s\n", strerror(errno));
        close(fd);
        return NULL;
    }
    void *mem = mmap(NULL, sizeof(s_shm_t), PROT_READ | PROT_WRITE,
                     MAP_SHARED, fd, 0);
    int saved = errno;
    close(fd);
    if (mem == MAP_FAILED) {
        fprintf(stderr, "fwdiag: mmap(%s): %s\n", name, strerror(saved));
        return NULL;
    }
    return (s_shm_t *)mem;
}

static uint64_t mono_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)(ts.tv_nsec / 1000000L);
}

static uint64_t s_rel_ms(const s_shm_t *s)
{
    uint64_t now = mono_ms();
    return now >= s->t0_ms ? now - s->t0_ms : 0;
}

/* 睡到 CLOCK_MONOTONIC 绝对毫秒 */
static void sleep_abs_ms(uint64_t abs_ms)
{
    struct timespec ts;
    ts.tv_sec = (time_t)(abs_ms / 1000u);
    ts.tv_nsec = (long)(abs_ms % 1000u) * 1000000L;
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR)
        ;
}

/* 以 CLOCK_REALTIME 为基准, 在 now 上加 ms (timed rwlock 用) */
static void rel_add_to_realtime(struct timespec *ts, int ms)
{
    clock_gettime(CLOCK_REALTIME, ts);
    ts->tv_sec += (time_t)(ms / 1000);
    ts->tv_nsec += (long)(ms % 1000) * 1000000L;
    if (ts->tv_nsec >= 1000000000L) {
        ts->tv_sec += 1;
        ts->tv_nsec -= 1000000000L;
    }
}

static void s_add_sample(s_shm_t *s, int kind, int probe_id, int slot,
                         uint64_t t_ms)
{
    if (s->n_samples >= S_MAX_SAMPLES) return;
    s->samples[s->n_samples].kind = kind;
    s->samples[s->n_samples].probe_id = probe_id;
    s->samples[s->n_samples].slot = slot;
    s->samples[s->n_samples].t_ms = t_ms;
    s->n_samples++;
}

/* 解析 "arrive_ms:exposure_ms" */
static int parse_probe_spec(const char *spec, int *arrive, int *exposure)
{
    if (!spec) return -1;
    const char *colon = strchr(spec, ':');
    if (!colon || colon == spec || colon[1] == '\0') return -1;
    char a[32];
    size_t n = (size_t)(colon - spec);
    if (n >= sizeof(a)) return -1;
    memcpy(a, spec, n);
    a[n] = '\0';
    *arrive = atoi(a);
    *exposure = atoi(colon + 1);
    if (*arrive < 0) *arrive = 0;
    if (*exposure < 1) *exposure = 1;
    return 0;
}

/* 参加者: 登记 ready 并阻塞到 sample-start 设置 t0 */
static int s_ready_and_wait(s_shm_t *s, const char *role)
{
    pthread_mutex_lock(&s->mutex);
    s->ready_count++;
    pthread_cond_broadcast(&s->cv);
    while (!s->started)
        pthread_cond_wait(&s->cv, &s->mutex);
    pthread_mutex_unlock(&s->mutex);
    (void)role;
    return 0;
}

static int cmd_sample_init(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag sample-init: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    int start_slot = atoi(arg_value(argc, argv, "--start-slot", "5"));
    int slots = atoi(arg_value(argc, argv, "--slots", "6"));
    if (slots < 2 || slots > 128) slots = FW_SLOTS_DEFAULT;
    if (start_slot < 0 || start_slot >= slots) start_slot = 0;
    int step_ms = atoi(arg_value(argc, argv, "--step-ms", "200"));
    if (step_ms < 1) step_ms = 1;
    if (step_ms > 600000) step_ms = 600000;
    const char *mode = arg_value(argc, argv, "--mode", "read-priority");
    if (strcmp(mode, "read-priority") != 0 && strcmp(mode, "sealed") != 0) {
        fprintf(stderr, "fwdiag sample-init: bad --mode %s\n", mode);
        return USAGE_EXIT;
    }
    int sealed = strcmp(mode, "sealed") == 0;
    int swap_at_ms = atoi(arg_value(argc, argv, "--swap-at-ms", "60"));
    if (swap_at_ms < 0) swap_at_ms = 0;
    int limit_ms = atoi(arg_value(argc, argv, "--limit-ms", "400"));
    if (limit_ms < 1) limit_ms = 1;
    if (limit_ms > 600000) limit_ms = 600000;

    int arr[S_MAX_PROBES];
    int exp[S_MAX_PROBES];
    int n = 0;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--probe") != 0) continue;
        if (i + 1 >= argc || n >= S_MAX_PROBES) break;
        if (parse_probe_spec(argv[i + 1], &arr[n], &exp[n]) != 0) {
            fprintf(stderr, "fwdiag sample-init: bad --probe %s "
                            "(want arrive_ms:exposure_ms)\n", argv[i + 1]);
            return USAGE_EXIT;
        }
        n++;
        i++;
    }
    if (n < 1) {
        fprintf(stderr, "fwdiag sample-init: need at least one --probe\n");
        return USAGE_EXIT;
    }

    s_shm_t *s = map_s_shm(name, 1);
    if (!s) return 1;
    memset(s, 0, sizeof(*s));

    s->magic = S_MAGIC;
    s->version = FW_VERSION;
    s->slots = slots;
    s->start_slot = start_slot;
    s->step_ms = step_ms;
    s->swap_at_ms = swap_at_ms;
    s->limit_ms = limit_ms;
    s->sealed = sealed;
    s->n_probes = n;
    for (int i = 0; i < n; i++) {
        s->probe_arrive_ms[i] = arr[i];
        s->probe_exposure_ms[i] = exp[i];
    }
    s->encoder_slot = start_slot;
    s->target_slot = -1;
    s->phase = S_PHASE_IDLE;

    pthread_rwlockattr_t ra;
    pthread_rwlockattr_init(&ra);
    pthread_rwlockattr_setpshared(&ra, PTHREAD_PROCESS_SHARED);
    pthread_rwlockattr_setkind_np(
        &ra, sealed ? PTHREAD_RWLOCK_PREFER_WRITER_NONRECURSIVE_NP
                    : PTHREAD_RWLOCK_PREFER_READER_NP);
    int rc = pthread_rwlock_init(&s->wheel, &ra);
    pthread_rwlockattr_destroy(&ra);
    if (rc != 0) {
        fprintf(stderr, "fwdiag: rwlock init: %s\n", strerror(rc));
        return 1;
    }

    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_setpshared(&ma, PTHREAD_PROCESS_SHARED);
    pthread_mutex_init(&s->mutex, &ma);
    pthread_mutexattr_destroy(&ma);

    pthread_condattr_t ca;
    pthread_condattr_init(&ca);
    pthread_condattr_setpshared(&ca, PTHREAD_PROCESS_SHARED);
    pthread_cond_init(&s->cv, &ca);
    pthread_condattr_destroy(&ca);

    char buf[1024];
    jb_t jb;
    jb_init(&jb, buf, sizeof(buf));
    jb_add(&jb,
           "{\"ok\":true,\"command\":\"sample-init\",\"shm\":\"%s\","
           "\"sizeof_shm\":%zu,\"start_slot\":%d,\"slots\":%d,\"step_ms\":%d,"
           "\"swap_at_ms\":%d,\"limit_ms\":%d,\"mode\":\"%s\",\"sealed\":%s,"
           "\"n_probes\":%d,\"probes\":[",
           name, sizeof(s_shm_t), start_slot, slots, step_ms,
           swap_at_ms, limit_ms, sealed ? "sealed" : "read-priority",
           sealed ? "true" : "false", n);
    for (int i = 0; i < n; i++)
        jb_add(&jb, "%s{\"probe_id\":%d,\"arrive_ms\":%d,\"exposure_ms\":%d}",
               i ? "," : "", i, arr[i], exp[i]);
    jb_add(&jb,
           "],\"wheel_lock\":\"pthread_rwlock PTHREAD_PROCESS_SHARED %s\"}",
           sealed ? "PREFER_WRITER_NONRECURSIVE" : "PREFER_READER");
    emit_json(buf);
    return 0;
}

/* ---------------- sample-bench: 轮体 ---------------- */

static int cmd_sample_bench(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag sample-bench: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    s_shm_t *s = map_s_shm(name, 0);
    if (!s) return 1;
    if (s->magic != S_MAGIC) {
        fprintf(stderr, "fwdiag sample-bench: bad magic\n");
        return 1;
    }

    pthread_mutex_lock(&s->mutex);
    s->bench_pid = (uint32_t)getpid();
    s->bench_ready = 1;
    pthread_mutex_unlock(&s->mutex);
    s_ready_and_wait(s, "sample-bench");

    pthread_mutex_lock(&s->mutex);
    for (;;) {
        if (s->bench_received < s->cmd_seq) {
            int seq = s->cmd_seq;
            int from = s->cmd_from;
            int to = s->cmd_to;
            s->bench_received = seq;
            s->bench_started_ms = (int)s_rel_ms(s);
            int started_ms = s->bench_started_ms;
            uint64_t t0 = s->t0_ms;
            int step = s->step_ms;
            pthread_mutex_unlock(&s->mutex);

            {
                char buf[512];
                jb_t jb;
                jb_init(&jb, buf, sizeof(buf));
                jb_add(&jb,
                       "{\"event\":\"bench-received\",\"role\":\"bench\","
                       "\"pid\":%u,\"seq\":%d,\"from_slot\":%d,"
                       "\"to_slot\":%d,\"t_ms\":%d}",
                       (unsigned)getpid(), seq, from, to, started_ms);
                emit_json(buf);
            }

            /* 转动中: 换片驱动持写锁, 探头无法开拍 */
            sleep_abs_ms(t0 + (uint64_t)started_ms + (uint64_t)step);

            pthread_mutex_lock(&s->mutex);
            s->encoder_slot = to;
            s->target_slot = to;
            s->bench_completed = seq;
            s->bench_done_ms = (int)s_rel_ms(s);
            s_add_sample(s, S_EV_SLOT, -1, to,
                         (uint64_t)s->bench_done_ms);
            int done_ms = s->bench_done_ms;
            pthread_cond_broadcast(&s->cv);
            pthread_mutex_unlock(&s->mutex);

            {
                char buf[768];
                jb_t jb;
                jb_init(&jb, buf, sizeof(buf));
                jb_add(&jb,
                       "{\"event\":\"bench-settled\",\"role\":\"bench\","
                       "\"pid\":%u,\"seq\":%d,\"from_slot\":%d,"
                       "\"to_slot\":%d,\"encoder_slot\":%d,\"t_ms\":%d,"
                       "\"step_ms\":%d}",
                       (unsigned)getpid(), seq, from, to, to, done_ms, step);
                emit_json(buf);
            }
            pthread_mutex_lock(&s->mutex);
            continue;
        }
        if (s->swap_done) break;
        pthread_cond_wait(&s->cv, &s->mutex);
    }
    int received = s->bench_received;
    int completed = s->bench_completed;
    int done_ms = s->bench_done_ms;
    int final_slot = s->encoder_slot;
    pthread_mutex_unlock(&s->mutex);

    {
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"role\":\"bench\",\"ok\":true,\"event\":\"bench-final\","
               "\"pid\":%u,\"received\":%d,\"completed\":%d,"
               "\"encoder_slot\":%d,\"done_ms\":%d}",
               (unsigned)getpid(), received, completed, final_slot, done_ms);
        emit_json(buf);
    }
    return 0;
}

/* ---------------- sample-probe: 探头 ---------------- */

static int cmd_sample_probe(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    const char *id_s = arg_value(argc, argv, "--probe-id", NULL);
    if (!name || !id_s) {
        fprintf(stderr, "fwdiag sample-probe: missing --shm / --probe-id\n");
        return USAGE_EXIT;
    }
    int id = atoi(id_s);
    s_shm_t *s = map_s_shm(name, 0);
    if (!s) return 1;
    if (s->magic != S_MAGIC) {
        fprintf(stderr, "fwdiag sample-probe: bad magic\n");
        return 1;
    }
    if (id < 0 || id >= s->n_probes) {
        fprintf(stderr, "fwdiag sample-probe: probe id out of range\n");
        return USAGE_EXIT;
    }
    int arrive = s->probe_arrive_ms[id];
    int exposure = s->probe_exposure_ms[id];
    int sealed = s->sealed;

    pthread_mutex_lock(&s->mutex);
    s->probe_pid[id] = (uint32_t)getpid();
    pthread_mutex_unlock(&s->mutex);
    s_ready_and_wait(s, "sample-probe");

    /* 到达时刻 (相对 t0) */
    sleep_abs_ms(s->t0_ms + (uint64_t)arrive);

    int deferred = 0;
    if (sealed) {
        /* 封口闸门: 换片请求后到达的新探头排队等它结束 */
        pthread_mutex_lock(&s->mutex);
        while (s->seal_closed && !s->swap_done) {
            if (!deferred) {
                deferred = 1;
                s->probe_deferred[id] = 1;
                s->swap_deferred_count++;
            }
            pthread_cond_wait(&s->cv, &s->mutex);
        }
        pthread_mutex_unlock(&s->mutex);
    }

    /* 读锁 = 轮体静止 (非转动中) 的许可; 拿锁后立刻读到位槽 */
    struct timespec dl;
    rel_add_to_realtime(&dl, arrive + s->limit_ms + s->step_ms + 5000);
    int rc = pthread_rwlock_timedrdlock(&s->wheel, &dl);
    if (rc != 0) {
        pthread_mutex_lock(&s->mutex);
        s->probe_finished[id] = 1;
        pthread_mutex_unlock(&s->mutex);
        {
            char buf[512];
            jb_t jb;
            jb_init(&jb, buf, sizeof(buf));
            jb_add(&jb,
                   "{\"event\":\"probe-timeout\",\"role\":\"probe\","
                   "\"probe_id\":%d,\"pid\":%u,\"result\":%d,"
                   "\"result_name\":\"%s\",\"t_ms\":%llu}",
                   id, (unsigned)getpid(), rc, errno_name(rc),
                   (unsigned long long)s_rel_ms(s));
            emit_json(buf);
        }
        return 1;
    }

    int first_slot = s->encoder_slot;
    uint64_t start_ms = s_rel_ms(s);
    pthread_mutex_lock(&s->mutex);
    s->probe_started[id] = 1;
    s_add_sample(s, S_EV_START, id, first_slot, start_ms);
    pthread_mutex_unlock(&s->mutex);

    {
        char buf[768];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"event\":\"probe-start\",\"role\":\"probe\","
               "\"probe_id\":%d,\"pid\":%u,\"slot\":%d,\"start_ms\":%llu,"
               "\"arrive_ms\":%d,\"exposure_ms\":%d,\"deferred\":%s}",
               id, (unsigned)getpid(), first_slot,
               (unsigned long long)start_ms, arrive, exposure,
               deferred ? "true" : "false");
        emit_json(buf);
    }

    /* 整段曝光持读锁: 同槽多路并行, 转动中无法开拍 */
    sleep_abs_ms(s->t0_ms + start_ms + (uint64_t)exposure);
    int last_slot = s->encoder_slot;
    uint64_t end_ms = s_rel_ms(s);
    pthread_rwlock_unlock(&s->wheel);

    pthread_mutex_lock(&s->mutex);
    s->probe_finished[id] = 1;
    s_add_sample(s, S_EV_END, id, last_slot, end_ms);
    pthread_cond_broadcast(&s->cv);
    pthread_mutex_unlock(&s->mutex);

    {
        char buf[1024];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"role\":\"probe\",\"ok\":true,\"event\":\"probe-final\","
               "\"probe_id\":%d,\"pid\":%u,\"arrive_ms\":%d,"
               "\"exposure_ms\":%d,\"first_slot\":%d,\"last_slot\":%d,"
               "\"start_ms\":%llu,\"end_ms\":%llu,"
               "\"actual_exposure_ms\":%llu,\"same_slot\":%s,"
               "\"deferred\":%s,\"sealed\":%s}",
               id, (unsigned)getpid(), arrive, exposure, first_slot,
               last_slot, (unsigned long long)start_ms,
               (unsigned long long)end_ms,
               (unsigned long long)(end_ms - start_ms),
               first_slot == last_slot ? "true" : "false",
               deferred ? "true" : "false", sealed ? "true" : "false");
        emit_json(buf);
    }
    return 0;
}

/* ---------------- sample-swap: 换片驱动 ---------------- */

static int cmd_sample_swap(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag sample-swap: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    s_shm_t *s = map_s_shm(name, 0);
    if (!s) return 1;
    if (s->magic != S_MAGIC) {
        fprintf(stderr, "fwdiag sample-swap: bad magic\n");
        return 1;
    }
    pthread_mutex_lock(&s->mutex);
    s->swap_pid = (uint32_t)getpid();
    pthread_mutex_unlock(&s->mutex);
    s_ready_and_wait(s, "sample-swap");

    sleep_abs_ms(s->t0_ms + (uint64_t)s->swap_at_ms);

    int limit = s->limit_ms;
    int sealed = s->sealed;
    int from = s->start_slot;
    int to = (s->start_slot + 1) % s->slots;

    pthread_mutex_lock(&s->mutex);
    int req_ms = (int)s_rel_ms(s);
    s->swap_req_ms = req_ms;
    s->swap_from_slot = from;
    s->swap_to_slot = to;
    s->cmd_from = from;
    s->cmd_to = to;
    if (sealed) s->seal_closed = 1;   /* 封口: 此后到达的探头排队 */
    pthread_mutex_unlock(&s->mutex);

    struct timespec dl;
    rel_add_to_realtime(&dl, limit);
    int rc = pthread_rwlock_timedwrlock(&s->wheel, &dl);
    int locked_ms = (int)s_rel_ms(s);

    if (rc != 0) {
        /* 超时: 绝不下发换片令; 到位槽保持原槽; 放开闸门让暂缓探头立即开拍 */
        pthread_mutex_lock(&s->mutex);
        int aborted = 0;
        for (int i = 0; i < s->n_probes; i++)
            if (!s->probe_started[i]) aborted++;
        s->swap_result = rc;
        s->swap_honor = 0;
        s->swap_locked_ms = -1;
        s->swap_wait_ms = locked_ms - req_ms;
        s->swap_aborted_count = aborted;
        s->swap_released_ms = (int)s_rel_ms(s);
        s->swap_done = 1;
        s->seal_closed = 0;
        s->seal_released_ms = s->swap_released_ms;
        int final_slot = s->encoder_slot;
        pthread_cond_broadcast(&s->cv);
        pthread_mutex_unlock(&s->mutex);

        {
            char buf[1024];
            jb_t jb;
            jb_init(&jb, buf, sizeof(buf));
            jb_add(&jb,
                   "{\"event\":\"swap-timeout\",\"role\":\"swap\","
                   "\"pid\":%u,\"result\":%d,\"result_name\":\"%s\","
                   "\"honor\":false,\"issued_command\":false,"
                   "\"from_slot\":%d,\"to_slot\":%d,\"req_ms\":%d,"
                   "\"wait_ms\":%d,\"limit_ms\":%d,\"sealed\":%s,"
                   "\"deferred_probes\":%d,\"aborted_probes\":%d,"
                   "\"final_slot\":%d}",
                   (unsigned)getpid(), rc, errno_name(rc), from, to, req_ms,
                   s->swap_wait_ms, limit, sealed ? "true" : "false",
                   s->swap_deferred_count, aborted, final_slot);
            emit_json(buf);
        }
        {
            char buf[1024];
            jb_t jb;
            jb_init(&jb, buf, sizeof(buf));
            jb_add(&jb,
                   "{\"role\":\"swap\",\"ok\":false,\"event\":\"swap-final\","
                   "\"pid\":%u,\"honor\":false,\"result\":%d,"
                   "\"result_name\":\"%s\",\"from_slot\":%d,\"to_slot\":%d,"
                   "\"req_ms\":%d,\"locked_ms\":-1,\"wait_ms\":%d,"
                   "\"limit_ms\":%d,\"sealed\":%s,"
                   "\"deferred_probes\":%d,\"aborted_probes\":%d,"
                   "\"final_slot\":%d,\"issued_command\":false}",
                   (unsigned)getpid(), rc, errno_name(rc), from, to, req_ms,
                   s->swap_wait_ms, limit, sealed ? "true" : "false",
                   s->swap_deferred_count, aborted, final_slot);
            emit_json(buf);
        }
        return 1;
    }

    /* 已持写锁: 转动中, 探头读锁排队 */
    pthread_mutex_lock(&s->mutex);
    s->swap_honor = 1;
    s->swap_result = 0;
    s->swap_locked_ms = locked_ms;
    s->swap_wait_ms = locked_ms - req_ms;
    s->cmd_seq++;
    int seq = s->cmd_seq;
    s->issued_ms = (int)s_rel_ms(s);
    pthread_cond_broadcast(&s->cv);
    while (s->bench_completed < seq)
        pthread_cond_wait(&s->cv, &s->mutex);
    int done_ms = s->bench_done_ms;
    s->swap_released_ms = (int)s_rel_ms(s);
    pthread_mutex_unlock(&s->mutex);

    pthread_rwlock_unlock(&s->wheel);

    pthread_mutex_lock(&s->mutex);
    s->swap_done = 1;
    s->seal_closed = 0;
    s->seal_released_ms = (int)s_rel_ms(s);
    pthread_cond_broadcast(&s->cv);
    pthread_mutex_unlock(&s->mutex);

    {
        char buf[1024];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"event\":\"swap-completed\",\"role\":\"swap\","
               "\"pid\":%u,\"result\":0,\"result_name\":\"OK\","
               "\"honor\":true,\"issued_command\":true,"
               "\"from_slot\":%d,\"to_slot\":%d,\"req_ms\":%d,"
               "\"locked_ms\":%d,\"wait_ms\":%d,\"bench_done_ms\":%d,"
               "\"released_ms\":%d,\"limit_ms\":%d,\"sealed\":%s,"
               "\"deferred_probes\":%d,\"final_slot\":%d}",
               (unsigned)getpid(), from, to, req_ms, locked_ms,
               s->swap_wait_ms, done_ms, s->swap_released_ms, limit,
               sealed ? "true" : "false", s->swap_deferred_count, to);
        emit_json(buf);
    }
    {
        char buf[1024];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"role\":\"swap\",\"ok\":true,\"event\":\"swap-final\","
               "\"pid\":%u,\"honor\":true,\"result\":0,"
               "\"result_name\":\"OK\",\"from_slot\":%d,\"to_slot\":%d,"
               "\"req_ms\":%d,\"locked_ms\":%d,\"wait_ms\":%d,"
               "\"limit_ms\":%d,\"sealed\":%s,\"deferred_probes\":%d,"
               "\"aborted_probes\":0,\"final_slot\":%d,"
               "\"issued_command\":true}",
               (unsigned)getpid(), from, to, req_ms, locked_ms,
               s->swap_wait_ms, limit, sealed ? "true" : "false",
               s->swap_deferred_count, to);
        emit_json(buf);
    }
    return 0;
}

/* ---------------- sample-start: 统一起跑 ---------------- */

static int cmd_sample_start(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag sample-start: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    int timeout_ms = atoi(arg_value(argc, argv, "--timeout-ms", "5000"));
    s_shm_t *s = map_s_shm(name, 0);
    if (!s) return 1;
    if (s->magic != S_MAGIC) {
        fprintf(stderr, "fwdiag sample-start: bad magic\n");
        return 1;
    }
    int expect = 2 + s->n_probes;

    struct timespec dl;
    rel_add_to_realtime(&dl, timeout_ms);
    pthread_mutex_lock(&s->mutex);
    while (s->ready_count < expect) {
        int r = pthread_cond_timedwait(&s->cv, &s->mutex, &dl);
        if (r == ETIMEDOUT) break;
    }
    int ready = s->ready_count;
    if (ready < expect) {
        pthread_mutex_unlock(&s->mutex);
        char buf[512];
        jb_t jb;
        jb_init(&jb, buf, sizeof(buf));
        jb_add(&jb,
               "{\"ok\":false,\"command\":\"sample-start\",\"ready\":%d,"
               "\"expected\":%d,\"error\":\"not all participants ready\"}",
               ready, expect);
        emit_json(buf);
        return 1;
    }
    s->t0_ms = mono_ms();
    s->started = 1;
    s->phase = S_PHASE_RUN;
    pthread_cond_broadcast(&s->cv);
    uint64_t t0 = s->t0_ms;
    pthread_mutex_unlock(&s->mutex);

    char buf[512];
    jb_t jb;
    jb_init(&jb, buf, sizeof(buf));
    jb_add(&jb,
           "{\"ok\":true,\"command\":\"sample-start\",\"ready\":%d,"
           "\"expected\":%d,\"t0_ms\":%llu,\"n_probes\":%d,\"step_ms\":%d,"
           "\"swap_at_ms\":%d,\"limit_ms\":%d,\"sealed\":%s}",
           ready, expect, (unsigned long long)t0, s->n_probes, s->step_ms,
           s->swap_at_ms, s->limit_ms, s->sealed ? "true" : "false");
    emit_json(buf);
    return 0;
}

/* ---------------- sample-status: 快照 ---------------- */

static int cmd_sample_status(int argc, char **argv)
{
    const char *name = arg_value(argc, argv, "--shm", NULL);
    if (!name) {
        fprintf(stderr, "fwdiag sample-status: missing --shm NAME\n");
        return USAGE_EXIT;
    }
    s_shm_t *s = map_s_shm(name, 0);
    if (!s) return 1;
    if (s->magic != S_MAGIC) {
        fprintf(stderr, "fwdiag sample-status: bad magic\n");
        return 1;
    }

    char buf[24576];
    jb_t jb;
    jb_init(&jb, buf, sizeof(buf));

    pthread_mutex_lock(&s->mutex);
    jb_add(&jb,
           "{\"ok\":true,\"command\":\"sample-status\",\"start_slot\":%d,"
           "\"slots\":%d,\"step_ms\":%d,\"swap_at_ms\":%d,\"limit_ms\":%d,"
           "\"sealed\":%s,\"encoder_slot\":%d,\"target_slot\":%d,"
           "\"started\":%s,\"ready_count\":%d,\"expected_ready\":%d,"
           "\"seal_closed\":%d,\"seal_released_ms\":%d,"
           "\"bench\":{\"pid\":%u,\"ready\":%d,\"received\":%d,"
           "\"completed\":%d,\"started_ms\":%d,\"done_ms\":%d},"
           "\"swap\":{\"pid\":%u,\"done\":%d,\"honor\":%d,\"result\":%d,"
           "\"result_name\":\"%s\",\"req_ms\":%d,\"locked_ms\":%d,"
           "\"released_ms\":%d,\"wait_ms\":%d,\"from_slot\":%d,"
           "\"to_slot\":%d,\"deferred_probes\":%d,\"aborted_probes\":%d,"
           "\"issued_ms\":%d},\"probes\":[",
           s->start_slot, s->slots, s->step_ms, s->swap_at_ms, s->limit_ms,
           s->sealed ? "true" : "false", s->encoder_slot, s->target_slot,
           s->started ? "true" : "false", s->ready_count, 2 + s->n_probes,
           s->seal_closed, s->seal_released_ms,
           s->bench_pid, s->bench_ready, s->bench_received,
           s->bench_completed, s->bench_started_ms, s->bench_done_ms,
           s->swap_pid, s->swap_done, s->swap_honor, s->swap_result,
           errno_name(s->swap_result), s->swap_req_ms, s->swap_locked_ms,
           s->swap_released_ms, s->swap_wait_ms, s->swap_from_slot,
           s->swap_to_slot, s->swap_deferred_count, s->swap_aborted_count,
           s->issued_ms);
    for (int i = 0; i < s->n_probes; i++) {
        jb_add(&jb,
               "%s{\"probe_id\":%d,\"arrive_ms\":%d,\"exposure_ms\":%d,"
               "\"pid\":%u,\"deferred\":%d,\"started\":%d,\"finished\":%d}",
               i ? "," : "", i, s->probe_arrive_ms[i],
               s->probe_exposure_ms[i], s->probe_pid[i],
               s->probe_deferred[i], s->probe_started[i],
               s->probe_finished[i]);
    }
    jb_add(&jb, "],\"samples\":[");
    for (int i = 0; i < s->n_samples; i++) {
        jb_add(&jb, "%s{\"kind\":%d,\"probe_id\":%d,\"slot\":%d,\"t_ms\":%llu}",
               i ? "," : "", s->samples[i].kind, s->samples[i].probe_id,
               s->samples[i].slot, (unsigned long long)s->samples[i].t_ms);
    }
    jb_add(&jb, "]}");
    pthread_mutex_unlock(&s->mutex);

    emit_json(buf);
    return 0;
}

/* ---------------- 入口 ---------------- */

int main(int argc, char **argv)
{
    if (argc < 2 || arg_has(argc, argv, "--help") ||
        arg_has(argc, argv, "-h")) {
        usage(stdout);
        return argc < 2 ? USAGE_EXIT : 0;
    }
    if (strcmp(argv[1], "version") == 0) return cmd_version();
    if (strcmp(argv[1], "init") == 0) return cmd_init(argc, argv);
    if (strcmp(argv[1], "bench") == 0) return cmd_bench(argc, argv);
    if (strcmp(argv[1], "old") == 0) return cmd_old(argc, argv);
    if (strcmp(argv[1], "new") == 0) return cmd_new(argc, argv);
    if (strcmp(argv[1], "status") == 0) return cmd_status(argc, argv);
    if (strcmp(argv[1], "unlink") == 0) return cmd_unlink(argc, argv);
    if (strcmp(argv[1], "sample-init") == 0) return cmd_sample_init(argc, argv);
    if (strcmp(argv[1], "sample-bench") == 0) return cmd_sample_bench(argc, argv);
    if (strcmp(argv[1], "sample-probe") == 0) return cmd_sample_probe(argc, argv);
    if (strcmp(argv[1], "sample-swap") == 0) return cmd_sample_swap(argc, argv);
    if (strcmp(argv[1], "sample-start") == 0) return cmd_sample_start(argc, argv);
    if (strcmp(argv[1], "sample-status") == 0) return cmd_sample_status(argc, argv);

    fprintf(stderr, "fwdiag: unknown subcommand '%s'\n", argv[1]);
    usage(stderr);
    return USAGE_EXIT;
}
