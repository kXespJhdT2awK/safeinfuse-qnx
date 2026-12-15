/*
 * infusiond - infusion controller.
 *
 *  - control thread: 1 kHz, driven by a kernel timer pulse, SCHED_FIFO
 *    priority 50. Closed-loop flow control (feed-forward + PI on the
 *    measured flow), VTBI tracking, jitter measurement with ClockCycles(),
 *    and a heartbeat pulse to the guardian every cycle.
 *  - main thread: QNX resource manager publishing /dev/infusion so any
 *    client (shell, HMI, nurse-call gateway) can drive the pump with plain
 *    POSIX open/write/read:
 *        echo "start heparin 12 50" > /dev/infusion
 *        echo stop > /dev/infusion
 *        cat /dev/infusion
 *    Every order is checked against the local drug library and then sent
 *    to the guardian with MsgSend() for an independent second check.
 */
#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/dispatch.h>
#include <sys/iofunc.h>
#include <sys/neutrino.h>
#include "safeinfuse.h"

static si_hw_t     *hw;
static si_status_t *st;
static int          guardian_coid = -1;
static char         last_result[160] = "ready";
static pthread_mutex_t cmd_lock = PTHREAD_MUTEX_INITIALIZER;

/* ------------------------------------------------------------------ */
/* control loop                                                        */
/* ------------------------------------------------------------------ */

static void *control_thread(void *arg)
{
    (void)arg;
    si_set_prio(PRIO_CONTROL);

    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, coid, PRIO_CONTROL, SI_PULSE_TICK, 0);
    timer_t tid;
    if (timer_create(CLOCK_MONOTONIC, &ev, &tid) != 0) { perror("timer_create"); exit(1); }
    struct itimerspec its = { { 0, CONTROL_PERIOD_NS }, { 0, CONTROL_PERIOD_NS } };
    /* SI_PRECISE=1 selects a QNX 8 high-resolution timer (TIMER_PRECISE).
       Measured under QEMU/KVM the tick-aligned default timer had lower
       jitter (see docs/results.md), so it is the default. */
    const char *pr = getenv("SI_PRECISE");
    int tflags = (pr && *pr == '1') ? TIMER_PRECISE : 0;
    if (timer_settime(tid, tflags, &its, NULL) != 0) {
        perror("timer_settime");
        timer_settime(tid, 0, &its, NULL);
    }

    const double period_us = CONTROL_PERIOD_NS / 1000.0;
    uint64_t prev = 0;
    uint32_t win_hist[JITTER_BINS] = { 0 };
    double win_max = 0, win_sum = 0;
    uint32_t win_n = 0;
    double integ = 0;
    uint64_t last_miss_ms = 0;
    pid_t me = getpid();

    for (;;) {
        struct _pulse pulse;
        if (MsgReceivePulse(chid, &pulse, sizeof pulse, NULL) == -1) continue;
        if (pulse.code != SI_PULSE_TICK) continue;

        uint64_t now = ClockCycles();
        if (prev) {
            double err = fabs(si_cycles_to_us(now - prev) - period_us);
            int bin = (int)(err / 5.0);
            if (bin >= JITTER_BINS) bin = JITTER_BINS - 1;
            win_hist[bin]++;
            win_sum += err;
            win_n++;
            if (err > win_max) win_max = err;
            if (err > period_us && si_now_ms() - last_miss_ms > 1000) {   /* a whole period late */
                last_miss_ms = si_now_ms();
                si_event(st, "infusiond", "warn", err, "control period late by %.0f us", err);
            }
            if (win_n >= 1000) {          /* publish a 1 s window */
                memcpy((void *)st->hist, win_hist, sizeof win_hist);
                st->jitter_max_us = win_max;
                st->jitter_mean_us = win_sum / win_n;
                memset(win_hist, 0, sizeof win_hist);
                win_max = win_sum = 0;
                win_n = 0;
            }
        }
        prev = now;
        st->cycles++;

        /* fault injection: simulate a runaway bug (infinite loop at control priority) */
        if (st->hang_request == 2) {
            si_event(st, "infusiond", "warn", -1, "control thread blocked forever (injected deadlock)");
            for (;;) pause();
        }
        if (st->hang_request) {
            si_event(st, "infusiond", "warn", -1, "control thread entering runaway loop (injected)");
            for (;;) { /* spin: starves everything below priority 50 */ }
        }

        /* heartbeat to the guardian: proves this cycle actually executed */
        if (guardian_coid != -1 &&
            MsgSendPulse(guardian_coid, PRIO_GUARDIAN, SI_PULSE_HEARTBEAT, me) == -1) {
            st->hb_send_fail++;
            st->hb_send_errno = errno;
        }

        if (st->state == ST_RUNNING && !hw->guardian_lock) {
            double target = st->rate_set_ml_h;
            double err = target - hw->flow_ml_h;
            integ += err * 0.001;
            if (integ > 50) integ = 50;
            if (integ < -50) integ = -50;
            double cmd = target + 0.3 * err + 2.0 * integ;
            hw->clamp_closed = 0;
            hw->motor_cmd_ml_h = cmd < 0 ? 0 : cmd;
            if (hw->volume_ml >= st->vtbi_ml) {
                hw->motor_cmd_ml_h = 0;
                hw->clamp_closed = 1;
                st->state = ST_STOPPED;
                si_event(st, "infusiond", "info", -1, "VTBI reached: %.2f ml delivered", hw->volume_ml);
            }
        } else {
            integ = 0;
            if (st->state == ST_STOPPED || st->state == ST_SAFE_STOP) hw->motor_cmd_ml_h = 0;
        }
        if (st->state == ST_RUNNING) hw->motor_kick++;   /* refresh the hardware motor watchdog */
    }
    return NULL;
}

/* ------------------------------------------------------------------ */
/* monolithic baseline (-m): the same safety checks, but as a thread    */
/* inside the controller's own process, the way many devices are built. */
/* Used only to compare against the isolated guardian.                  */
/* ------------------------------------------------------------------ */

static int monolithic;

static void *mono_safety_thread(void *arg)
{
    (void)arg;
    si_set_prio(PRIO_GUARDIAN);
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    for (;;) {
        next.tv_nsec += 1000000L;
        if (next.tv_nsec >= 1000000000L) { next.tv_nsec -= 1000000000L; next.tv_sec++; }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
        if (st->state != ST_RUNNING) continue;
        const char *why = NULL;
        si_alarm_t al = AL_NONE;
        if (hw->pressure_mmHg > OCCLUSION_LIMIT_MMHG) { why = "occlusion"; al = AL_OCCLUSION; }
        else if (hw->air_in_line) { why = "air in line"; al = AL_AIR_IN_LINE; }
        else if (hw->flow_ml_h > st->rate_set_ml_h * FREEFLOW_MARGIN + 5.0) { why = "free flow"; al = AL_FREE_FLOW; }
        if (why) {
            hw->motor_cmd_ml_h = 0;
            hw->clamp_closed = 1;
            st->state = ST_SAFE_STOP;
            st->alarm = al;
            si_event(st, "infusiond", "alarm", -1, "[monolithic] %s -> stopped", why);
        }
    }
    return NULL;
}

/* ------------------------------------------------------------------ */
/* command handling (called from the resource manager)                */
/* ------------------------------------------------------------------ */

static int guardian_call(si_msg_t *m, si_reply_t *r)
{
    if (guardian_coid == -1) guardian_coid = name_open(SI_GUARDIAN_NAME, 0);
    if (guardian_coid == -1) { snprintf(r->reason, sizeof r->reason, "guardian unreachable"); return -1; }
    if (MsgSend(guardian_coid, m, sizeof *m, r, sizeof *r) == -1) {
        snprintf(r->reason, sizeof r->reason, "guardian MsgSend failed: %s", strerror(errno));
        return -1;
    }
    return 0;
}

/* returns EOK or an errno to hand back to the writer */
static int handle_command(char *line)
{
    char verb[16] = "", drug[24] = "";
    double rate = 0, vtbi = 0;
    int n = sscanf(line, "%15s %23s %lf %lf", verb, drug, &rate, &vtbi);
    if (n < 1) return EINVAL;

    if (strcmp(verb, "start") == 0) {
        if (n != 4) { snprintf(last_result, sizeof last_result, "usage: start <drug> <ml/h> <vtbi ml>"); return EINVAL; }
        const si_drug_t *d = si_find_drug(drug);
        if (!d) { snprintf(last_result, sizeof last_result, "REJECTED: unknown drug %s", drug); return EINVAL; }
        if (rate <= 0 || rate > d->hard_max) {   /* channel 1: controller's own check */
            snprintf(last_result, sizeof last_result, "REJECTED by controller: %s %.1f ml/h > hard limit %.1f",
                     d->name, rate, d->hard_max);
            si_event(st, "infusiond", "warn", -1, "%s", last_result);
            return EPERM;
        }
        si_msg_t m; si_reply_t r;
        memset(&m, 0, sizeof m); memset(&r, 0, sizeof r);
        m.type = SI_MSG_ORDER;
        snprintf(m.drug, sizeof m.drug, "%s", d->name);
        m.rate_ml_h = rate;
        m.vtbi_ml = vtbi;
        if (!monolithic && (guardian_call(&m, &r) != 0 || !r.ok)) {   /* channel 2: guardian's independent check */
            snprintf(last_result, sizeof last_result, "REJECTED by guardian: %s", r.reason);
            return EPERM;
        }
        snprintf((char *)st->drug, sizeof st->drug, "%s", d->name);
        st->rate_set_ml_h = rate;
        st->vtbi_ml = vtbi;
        hw->volume_ml = 0;
        hw->interrupted_ms = 0;        /* interruption is reported per infusion */
        st->alarm = AL_NONE;
        st->state = ST_RUNNING;
        snprintf(last_result, sizeof last_result, "RUNNING %s %.1f ml/h VTBI %.1f ml%s", d->name, rate, vtbi,
                 rate > d->soft_max ? " (soft limit override)" : "");
        si_event(st, "infusiond", "info", -1, "%s", last_result);
        return EOK;
    }
    if (strcmp(verb, "stop") == 0) {
        if (st->state == ST_RUNNING || st->state == ST_GUARDIAN_HOLD) st->state = ST_STOPPED;
        hw->motor_cmd_ml_h = 0;
        hw->clamp_closed = 1;
        snprintf(last_result, sizeof last_result, "stopped by user");
        si_event(st, "infusiond", "info", -1, "infusion stopped by user");
        return EOK;
    }
    if (strcmp(verb, "ack") == 0) {
        si_msg_t m; si_reply_t r;
        memset(&m, 0, sizeof m); memset(&r, 0, sizeof r);
        m.type = SI_MSG_ACK;
        if (monolithic) {
            st->alarm = AL_NONE;
            if (st->state == ST_SAFE_STOP) st->state = ST_STOPPED;
            hw->guardian_lock = 0;
            snprintf(last_result, sizeof last_result, "alarm acknowledged");
            return EOK;
        }
        if (guardian_call(&m, &r) != 0 || !r.ok) {
            snprintf(last_result, sizeof last_result, "ACK refused: %s", r.reason);
            return EAGAIN;
        }
        snprintf(last_result, sizeof last_result, "alarm acknowledged");
        return EOK;
    }
    snprintf(last_result, sizeof last_result, "unknown command '%s'", verb);
    return EINVAL;
}

/* ------------------------------------------------------------------ */
/* resource manager: /dev/infusion                                     */
/* ------------------------------------------------------------------ */

static int format_status(char *buf, size_t sz)
{
    return snprintf(buf, sz,
        "state:      %s\n"
        "alarm:      %s\n"
        "drug:       %s\n"
        "rate_set:   %.2f ml/h\n"
        "flow:       %.2f ml/h\n"
        "pressure:   %.1f mmHg\n"
        "volume:     %.3f / %.1f ml\n"
        "clamp:      %s\n"
        "cycles:     %llu (1 kHz)\n"
        "jitter:     max %.1f us, mean %.2f us (last 1 s)\n"
        "controller: pid %d, restarts %u\n"
        "heartbeat:  send failures %u (errno %d), max gap %.0f us, pulses rx %llu, shm ticks %llu\n"
        "stalls:     %u system stalls observed by guardian, max %.0f us\n"
        "diag:       guardian step %u at %llu ms, deadman %u, now %llu ms\n"
        "last:       %s\n",
        si_state_name(st->state), si_alarm_name(st->alarm), st->drug,
        st->rate_set_ml_h, hw->flow_ml_h, hw->pressure_mmHg,
        hw->volume_ml, st->vtbi_ml, hw->clamp_closed ? "CLOSED" : "open",
        (unsigned long long)st->cycles, st->jitter_max_us, st->jitter_mean_us,
        (int)getpid(), st->ctrl_restarts, st->hb_send_fail, st->hb_send_errno, st->hb_gap_max_us,
        (unsigned long long)st->hb_pulses, (unsigned long long)st->hb_shm_seen,
        st->sys_stalls, st->sys_stall_max_us, st->g_step, (unsigned long long)st->g_step_ms, st->diag_deadman,
        (unsigned long long)si_now_ms(), last_result);
}

static int io_read(resmgr_context_t *ctp, io_read_t *msg, RESMGR_OCB_T *ocb)
{
    int status = iofunc_read_verify(ctp, msg, ocb, NULL);
    if (status != EOK) return status;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;

    char buf[768];
    int len = format_status(buf, sizeof buf);
    if (len > (int)sizeof buf - 1) len = sizeof buf - 1;
    iofunc_ocb_t *o = (iofunc_ocb_t *)ocb;
    size_t off = (size_t)o->offset;
    size_t nbytes = 0;
    if (off < (size_t)len) {
        nbytes = (size_t)len - off;
        if (nbytes > _IO_READ_GET_NBYTES(msg)) nbytes = _IO_READ_GET_NBYTES(msg);
    }
    o->offset += nbytes;
    MsgReply(ctp->rcvid, (long)nbytes, buf + off, nbytes);
    return _RESMGR_NOREPLY;
}

static int io_write(resmgr_context_t *ctp, io_write_t *msg, RESMGR_OCB_T *ocb)
{
    int status = iofunc_write_verify(ctp, msg, ocb, NULL);
    if (status != EOK) return status;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;

    size_t total = _IO_WRITE_GET_NBYTES(msg);
    char buf[256];
    size_t n = total < sizeof buf - 1 ? total : sizeof buf - 1;
    ssize_t got = resmgr_msgget(ctp, buf, n, sizeof(msg->i));
    if (got < 0) return errno;
    buf[got] = 0;
    if (total >= sizeof buf) return E2BIG;
    char *nl = strchr(buf, '\n');
    if (nl) {
        if (nl[1] != 0) return EINVAL;   /* exactly one command per write */
        *nl = 0;
    }

    pthread_mutex_lock(&cmd_lock);
    int rc = handle_command(buf);
    pthread_mutex_unlock(&cmd_lock);
    if (rc != EOK) return rc;

    _IO_SET_WRITE_NBYTES(ctp, total);
    return EOK;
}

int main(int argc, char **argv)
{
    monolithic = (argc > 1 && strcmp(argv[1], "-m") == 0);
    hw = si_map_hw(1);
    st = si_map_status(1);
    if (!hw || !st) return 1;

    /* never start pumping on our own after a (re)start; if the guardian is
       holding a fail-operational infusion, leave it alone */
    if (st->state != ST_GUARDIAN_HOLD) hw->motor_cmd_ml_h = 0;
    st->ctrl_pid = getpid();
    st->hang_request = 0;


    for (int i = 0; i < 50 && !monolithic && guardian_coid == -1; i++) {
        guardian_coid = name_open(SI_GUARDIAN_NAME, 0);
        if (guardian_coid == -1) usleep(20000);
    }

    pthread_attr_t pa;
    pthread_attr_init(&pa);
    pthread_t th;
    if (pthread_create(&th, &pa, control_thread, NULL) != 0) { perror("pthread_create"); return 1; }
    if (monolithic) {
        hw->guardian_lock = 0;
        st->state = ST_STOPPED;
        pthread_t ts;
        pthread_create(&ts, NULL, mono_safety_thread, NULL);
        si_event(st, "infusiond", "warn", -1, "MONOLITHIC baseline: safety checks run inside the controller process");
    }

    si_set_prio(PRIO_RESMGR);
    dispatch_t *dpp = dispatch_create();
    if (!dpp) { perror("dispatch_create"); return 1; }

    static resmgr_connect_funcs_t connect_funcs;
    static resmgr_io_funcs_t io_funcs;
    static iofunc_attr_t attr;
    resmgr_attr_t rattr;
    memset(&rattr, 0, sizeof rattr);
    rattr.nparts_max = 1;
    rattr.msg_max_size = 2048;
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &connect_funcs, _RESMGR_IO_NFUNCS, &io_funcs);
    io_funcs.read = io_read;
    io_funcs.write = io_write;
    iofunc_attr_init(&attr, S_IFCHR | 0666, NULL, NULL);

    if (resmgr_attach(dpp, &rattr, SI_DEVICE, _FTYPE_ANY, 0, &connect_funcs, &io_funcs, &attr) == -1) {
        perror("resmgr_attach");
        return 1;
    }
    si_event(st, "infusiond", "info", -1, "controller pid %d online, %s registered", (int)getpid(), SI_DEVICE);

    dispatch_context_t *ctp = dispatch_context_alloc(dpp);
    for (;;) {
        ctp = dispatch_block(ctp);
        if (ctp) dispatch_handler(ctp);
    }
}
