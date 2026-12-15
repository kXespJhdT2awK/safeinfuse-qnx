/* SafeInfuse - shared helpers */
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>
#include "safeinfuse.h"

static void *map_shm(const char *name, size_t size, int create)
{
    int fd = shm_open(name, create ? (O_RDWR | O_CREAT) : O_RDWR, 0660);
    if (fd < 0) { perror(name); return NULL; }
    if (create && ftruncate(fd, (off_t)size) != 0) { perror("ftruncate"); close(fd); return NULL; }
    void *p = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (p == MAP_FAILED) { perror("mmap"); return NULL; }
    return p;
}

si_hw_t *si_map_hw(int create)
{
    si_hw_t *hw = map_shm(SI_HW_SHM, sizeof(si_hw_t), create);
    if (hw && create && hw->magic != SI_MAGIC) {
        memset((void *)hw, 0, sizeof(*hw));
        hw->clamp_closed = 1;
        hw->magic = SI_MAGIC;
    }
    return hw;
}

si_status_t *si_map_status(int create)
{
    si_status_t *st = map_shm(SI_STATUS_SHM, sizeof(si_status_t), create);
    if (st && create && st->magic != SI_MAGIC) {
        memset((void *)st, 0, sizeof(*st));
        strcpy(st->drug, "none");
        st->magic = SI_MAGIC;
    }
    return st;
}

uint64_t si_now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

double si_cycles_to_us(uint64_t cycles)
{
    static double cps = 0;
    if (cps == 0) cps = (double)SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    return (double)cycles * 1e6 / cps;
}

void si_set_prio(int prio)
{
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = prio;
    int rc = pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
    if (rc != 0) fprintf(stderr, "pthread_setschedparam(%d): %s\n", prio, strerror(rc));
}

void si_event(si_status_t *st, const char *source, const char *level,
              double latency_us, const char *fmt, ...)
{
    uint32_t seq = __atomic_add_fetch(&st->event_seq, 1, __ATOMIC_SEQ_CST);
    si_event_t *e = &st->events[seq % EVENT_RING];
    e->seq = 0;                       /* mark slot as being written */
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    e->t_ms = si_now_ms();
    snprintf(e->source, sizeof(e->source), "%s", source);
    snprintf(e->level, sizeof(e->level), "%s", level);
    va_list ap; va_start(ap, fmt);
    vsnprintf(e->text, sizeof(e->text), fmt, ap);
    va_end(ap);
    e->latency_us = latency_us;
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    e->seq = seq;
    /* Never block a real-time thread on console I/O: a slow serial console
       stalled the 1 kHz loop for ~80 ms and starved the heartbeat. Events
       go to shared memory (read by telemd); console echo is opt-in. */
    static int echo = -1;
    if (echo < 0) { const char *v = getenv("SI_CONSOLE_LOG"); echo = (v && *v == '1'); }
    if (echo) fprintf(stderr, "[%s] %s: %s\n", source, level, e->text);
}

const si_drug_t *si_find_drug(const char *name)
{
    for (size_t i = 0; i < SI_NDRUGS; i++)
        if (strcasecmp(SI_DRUGS[i].name, name) == 0) return &SI_DRUGS[i];
    return NULL;
}

const char *si_state_name(uint32_t s)
{
    switch (s) {
    case ST_RUNNING:   return "RUNNING";
    case ST_SAFE_STOP: return "SAFE_STOP";
    case ST_GUARDIAN_HOLD: return "GUARDIAN_HOLD";
    default:           return "STOPPED";
    }
}

const char *si_alarm_name(uint32_t a)
{
    static const char *n[] = { "NONE", "OCCLUSION", "FREE_FLOW", "AIR_IN_LINE",
                               "CONTROLLER_LOST", "DOSE_LIMIT", "DEADLINE_MISS" };
    return a < sizeof(n) / sizeof(n[0]) ? n[a] : "UNKNOWN";
}
