/*
 * guardian - independent safety monitor and supervisor.
 *
 * Runs at the highest application priority in its own address space.
 * It never trusts the controller:
 *   - every infusion order must be approved here (MsgSend/MsgReply) against
 *     an independent copy of the drug library hard limits;
 *   - the controller must send a heartbeat pulse every control cycle;
 *   - the guardian samples the hardware sensors itself every 1 ms and can
 *     close the hardware clamp directly, bypassing the controller.
 * If the controller crashes or hangs, the guardian puts the pump in the
 * safe state within milliseconds, kills the faulty process and restarts a
 * fresh controller in the STOPPED state (it never auto-resumes an infusion:
 * a clinician must acknowledge the alarm first).
 */
#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/dispatch.h>
#include <sys/iomsg.h>
#include <sys/neutrino.h>
#include <sys/wait.h>
#include <sys/syspage.h>
#include "safeinfuse.h"

extern char **environ;

#define STEP(n) do { st->g_step = (n); st->g_step_ms = si_now_ms(); } while (0)

typedef union {
    struct _pulse pulse;
    uint16_t      type;
    si_msg_t      si;
} rx_msg_t;

static si_hw_t     *hw;
static si_status_t *st;
static char         ctrl_path[PATH_MAX];
static pid_t        ctrl_pid = -1;
static uint64_t     last_hb;           /* ClockCycles() of last heartbeat */
static uint64_t     cps;               /* cycles per second */
static int          freeflow_ticks;
/* the last order the guardian itself verified: used for take-over, never the controller's copy */
static char         g_drug[24];
static double       g_rate, g_vtbi;
static int          hb_seen;
static int          missed_ticks;      /* guardian ticks since the last heartbeat */
static double       hb_timeout_us = HEARTBEAT_TIMEOUT_US;
static int          getenv_shm_hb;     /* SI_SHM_HB=1: accept shared-memory cycle counter as heartbeat */
static int          twin_mode;         /* SI_TWIN=1: peer pump is the fail-operational path, no FAIL_HOLD */

static void spawn_controller(void)
{
    char *argv[] = { ctrl_path, NULL };
    pid_t pid;
    STEP(40);
    int rc = posix_spawn(&pid, ctrl_path, NULL, NULL, argv, environ);
    STEP(41);
    if (rc != 0) {
        si_event(st, "guardian", "alarm", -1, "cannot spawn controller: %s", strerror(rc));
        return;
    }
    ctrl_pid = pid;
    st->ctrl_pid = pid;
    st->ctrl_alive = 1;
    hb_seen = 0;
    missed_ticks = 0;
    last_hb = ClockCycles();
    si_event(st, "guardian", "info", -1, "controller started (pid %d)", (int)pid);
}

static void safe_stop(si_alarm_t alarm, double latency_us, const char *why)
{
    /* act on the hardware first, bookkeeping second */
    uint64_t t_call = ClockCycles();
    hw->guardian_lock = 1;
    hw->clamp_closed = 1;
    hw->motor_cmd_ml_h = 0.0;
    /* include the actuator writes in the reported latency */
    if (latency_us >= 0) latency_us += si_cycles_to_us(ClockCycles() - t_call);
    int was_running = (st->state == ST_RUNNING);
    st->state = ST_SAFE_STOP;
    st->alarm = alarm;
    st->last_detect_us = latency_us;
    if (latency_us >= 0)
        si_event(st, "guardian", "alarm", latency_us, "%s: %s -> clamp closed in %.2f ms%s",
                 si_alarm_name(alarm), why, latency_us / 1000.0,
                 was_running ? "" : " (pump was idle)");
    else
        si_event(st, "guardian", "alarm", -1, "%s: %s -> clamp closed",
                 si_alarm_name(alarm), why);
}

static double since_us(uint64_t t0)
{
    if (t0 == 0) return -1;
    return si_cycles_to_us(ClockCycles() - t0);
}

static void reap_children(void);

static void restart_controller(const char *reason)
{
    /* Never block the guardian waiting for a dying process: send SIGKILL
       and reap it asynchronously (waitpid(-1, WNOHANG) on every tick). */
    STEP(30);
    if (ctrl_pid > 0) kill(ctrl_pid, SIGKILL);
    STEP(31);
    st->ctrl_alive = 0;
    st->ctrl_restarts++;
    si_event(st, "guardian", "warn", -1, "controller pid %d removed (%s); restarting it",
             (int)ctrl_pid, reason);
    ctrl_pid = -1;
    spawn_controller();
}

static int hardware_fault_present(void)
{
    return hw->pressure_mmHg > OCCLUSION_LIMIT_MMHG || hw->air_in_line || hw->fault_freeflow;
}

/*
 * The controller is gone while an infusion is running. What is "safe"
 * depends on the drug: stopping heparin is safe, stopping norepinephrine
 * is not. FAIL_HOLD drugs are taken over by the guardian, which keeps
 * driving the motor at the last order it verified itself.
 */
static void controller_lost(double latency_us, const char *why)
{
    STEP(20);
    if (st->state != ST_RUNNING) {
        si_event(st, "guardian", "warn", latency_us, "%s while idle", why);
        return;
    }
    const si_drug_t *d = si_find_drug(g_drug);       /* guardian's own record, not shared memory */
    if (twin_mode && d && d->fail == FAIL_HOLD) {
        /* TwinPump: the peer pump takes over via the lease arbiter; this pump fails silent */
        safe_stop(AL_CONTROLLER_LOST, latency_us, why);
        si_event(st, "guardian", "info", -1, "twin mode: %s handed to peer pump (no local hold)", d->name);
        return;
    }
    if (d && d->fail == FAIL_HOLD && g_rate > 0 && g_rate <= d->hard_max && !hardware_fault_present()) {
        hw->guardian_lock = 0;
        hw->clamp_closed = 0;
        hw->motor_cmd_ml_h = g_rate;
        hw->motor_kick++;
        st->state = ST_GUARDIAN_HOLD;
        st->alarm = AL_CONTROLLER_LOST;
        st->last_detect_us = latency_us;
        si_event(st, "guardian", "alarm", latency_us,
                 "CONTROLLER_LOST: %s -> %s must not stop: guardian holds %.1f ml/h (took over in %.2f ms)",
                 why, d->name, g_rate, latency_us / 1000.0);
    } else {
        safe_stop(AL_CONTROLLER_LOST, latency_us, why);
    }
}

/* returns 1 if the controller had to be replaced */
static int check_controller(void)
{
    if (ctrl_pid <= 0) { spawn_controller(); return 1; }

    reap_children();
    if (ctrl_pid <= 0) return 1;
    double hb_age_us = si_cycles_to_us(ClockCycles() - last_hb);
    /* a freshly spawned controller gets 2 s to load and send its first heartbeat */
    double limit = hb_seen ? hb_timeout_us : 2000000.0;
    /* require both wall-clock age and missed guardian ticks: if the whole
       machine stalls (e.g. a hypervisor deschedules the VM) the guardian's
       own ticks stop too, so a shared stall is not mistaken for a hang */
    int ticks_needed = hb_seen ? (int)(hb_timeout_us / (GUARDIAN_PERIOD_NS / 1000)) : 0;
    if (hb_age_us > limit && missed_ticks > ticks_needed) {
        double lat = since_us(st->fault_t_cycles);
        controller_lost(lat >= 0 ? lat : hb_age_us, "controller heartbeat lost (hung)");
        st->fault_t_cycles = 0;
        st->hang_request = 0;
        restart_controller("heartbeat timeout");
        return 1;
    }
    return 0;
}

static uint64_t last_cycles;

static uint64_t last_tick;
static uint64_t last_hw_ticks;

static void reap_children(void)
{
    pid_t r;
    while ((r = waitpid(-1, NULL, WNOHANG)) > 0) {
        if (r == ctrl_pid) {        /* the current controller died */
            double lat = since_us(st->fault_t_cycles);
            ctrl_pid = -1;
            st->ctrl_alive = 0;
            controller_lost(lat >= 0 ? lat : si_cycles_to_us(ClockCycles() - last_hb),
                            "controller process died");
            st->fault_t_cycles = 0;
            st->ctrl_restarts++;
            spawn_controller();
        }
        /* otherwise: an old, already-replaced controller finished dying */
    }
}

static void on_tick(void)
{
    /* The guardian can only judge time it actually observed. If its own
       tick arrives late, the whole system (here: the hypervisor) stalled;
       queued tick pulses would otherwise be counted as missed heartbeats
       before the controller gets a chance to run. Restart the heartbeat
       window instead, and count the stall. */
    STEP(10);
    uint64_t now_c = ClockCycles();
    uint64_t hw_now = hw->hw_ticks;
    if (last_tick) {
        double tick_gap = si_cycles_to_us(now_c - last_tick);
        uint64_t hw_delta = hw_now - last_hw_ticks;
        /* Only a stall that also froze the highest-priority process (the
           1 kHz hardware model at prio 62) is a system stall. If the
           hardware kept ticking, the guardian was merely late and the
           controller is judged normally. */
        if (tick_gap > 3.0 * (GUARDIAN_PERIOD_NS / 1000) &&
            (double)hw_delta * 1000.0 < tick_gap / 2.0) {
            st->sys_stalls++;
            if (tick_gap > st->sys_stall_max_us) st->sys_stall_max_us = tick_gap;
            last_hb = now_c;
            missed_ticks = 0;
        }
    }
    last_tick = now_c;
    last_hw_ticks = hw_now;
    missed_ticks++;
    /* second heartbeat channel: the controller's cycle counter in shared memory */
    uint64_t c = st->cycles;
    if (c != last_cycles) {
        last_cycles = c;
        st->hb_shm_seen++;
        if (getenv_shm_hb) { last_hb = ClockCycles(); hb_seen = 1; missed_ticks = 0; }
    }
    check_controller();

    if (st->state == ST_GUARDIAN_HOLD) {
        if (hw->volume_ml >= g_vtbi) {            /* prescribed volume reached: stop, even in HOLD */
            hw->motor_cmd_ml_h = 0;
            hw->clamp_closed = 1;
            st->state = ST_STOPPED;
            si_event(st, "guardian", "info", -1, "VTBI reached during guardian hold: %.2f ml delivered", hw->volume_ml);
        } else {
            hw->motor_cmd_ml_h = g_rate;
            hw->motor_kick++;                     /* we are the one driving now */
        }
    }
    if (st->state == ST_SAFE_STOP) return;

    /* independent sensor checks, straight from the hardware registers */
    double p = hw->pressure_mmHg;
    if (p > OCCLUSION_LIMIT_MMHG) {
        char why[64];
        snprintf(why, sizeof why, "line pressure %.0f mmHg > %.0f limit", p, OCCLUSION_LIMIT_MMHG);
        double lat = since_us(hw->limit_cross_cycles);
        safe_stop(AL_OCCLUSION, lat, why);
        return;
    }
    if (hw->air_in_line) {
        safe_stop(AL_AIR_IN_LINE, since_us(st->fault_t_cycles), "air detected in line");
        st->fault_t_cycles = 0;
        return;
    }
    int delivering = st->state == ST_RUNNING || st->state == ST_GUARDIAN_HOLD;
    if (!delivering && (hw->clamp_closed || hw->guardian_lock)) { freeflow_ticks = 0; return; }
    double ref = (st->state == ST_GUARDIAN_HOLD) ? g_rate : st->rate_set_ml_h;
    double allowed = delivering ? ref * FREEFLOW_MARGIN + 5.0 : 5.0;
    if (hw->flow_ml_h > allowed) {
        if (++freeflow_ticks >= 20) {   /* 20 ms debounce */
            char why[64];
            snprintf(why, sizeof why, "flow %.0f ml/h > %.0f allowed", hw->flow_ml_h, allowed);
            safe_stop(AL_FREE_FLOW, since_us(st->fault_t_cycles), why);
            st->fault_t_cycles = 0;
            freeflow_ticks = 0;
        }
    } else {
        freeflow_ticks = 0;
    }
}

static void on_message(rcvid_t rcvid, si_msg_t *m)
{
    si_reply_t rep;
    memset(&rep, 0, sizeof rep);

    switch (m->type) {
    case SI_MSG_ORDER: {
        m->drug[sizeof(m->drug) - 1] = 0;
        const si_drug_t *d = si_find_drug(m->drug);
        if (st->state == ST_SAFE_STOP || st->state == ST_GUARDIAN_HOLD) {
            snprintf(rep.reason, sizeof rep.reason, "alarm %s active: acknowledge first",
                     si_alarm_name(st->alarm));
        } else if (!d) {
            snprintf(rep.reason, sizeof rep.reason, "drug '%s' not in library", m->drug);
        } else if (!(m->rate_ml_h > 0) || m->rate_ml_h > d->hard_max) {
            snprintf(rep.reason, sizeof rep.reason, "%s %.1f ml/h exceeds hard limit %.1f",
                     d->name, m->rate_ml_h, d->hard_max);
            si_event(st, "guardian", "warn", -1, "DOSE_LIMIT: rejected %s", rep.reason);
        } else if (!(m->vtbi_ml > 0) || m->vtbi_ml > 1000) {
            snprintf(rep.reason, sizeof rep.reason, "invalid VTBI %.1f ml", m->vtbi_ml);
        } else {
            rep.ok = 1;
            snprintf(rep.reason, sizeof rep.reason, "approved");
            snprintf(g_drug, sizeof g_drug, "%s", d->name);
            g_rate = m->rate_ml_h;
            g_vtbi = m->vtbi_ml;
            hw->guardian_lock = 0;
            si_event(st, "guardian", "info", -1, "order approved: %s %.1f ml/h, VTBI %.1f ml%s",
                     d->name, m->rate_ml_h, m->vtbi_ml,
                     m->rate_ml_h > d->soft_max ? " (above soft limit)" : "");
        }
        MsgReply(rcvid, EOK, &rep, sizeof rep);
        break;
    }
    case SI_MSG_ACK:
        if (st->state == ST_GUARDIAN_HOLD && !(ctrl_pid > 0 && hb_seen && missed_ticks <= 2)) {
            snprintf(rep.reason, sizeof rep.reason, "replacement controller not ready yet");
        } else if (st->state == ST_GUARDIAN_HOLD) {
            rep.ok = 1;
            st->alarm = AL_NONE;
            st->state = ST_RUNNING;        /* the restarted controller resumes closed-loop control */
            si_event(st, "guardian", "info", -1, "clinician acknowledged; control handed back to controller pid %d",
                     (int)ctrl_pid);
        } else if (st->state == ST_SAFE_STOP) {
            int cause_present = hw->pressure_mmHg > OCCLUSION_LIMIT_MMHG * 0.8 ||
                                hw->air_in_line || hw->fault_freeflow || hw->fault_occlusion;
            if (cause_present) {
                snprintf(rep.reason, sizeof rep.reason, "cause of %s still present",
                         si_alarm_name(st->alarm));
            } else {
                rep.ok = 1;
                si_event(st, "guardian", "info", -1, "alarm %s acknowledged by clinician",
                         si_alarm_name(st->alarm));
                st->alarm = AL_NONE;
                st->state = ST_STOPPED;
                hw->guardian_lock = 0;   /* clamp stays closed until a new order starts */
            }
        } else {
            rep.ok = 1;
        }
        MsgReply(rcvid, EOK, &rep, sizeof rep);
        break;
    default:
        MsgError(rcvid, ENOSYS);
    }
}

int main(int argc, char **argv)
{
    /* optional: heartbeat timeout in microseconds (default 5000) */
    if (argc > 1) hb_timeout_us = atof(argv[1]);
    { const char *v = getenv("SI_SHM_HB"); getenv_shm_hb = (v && *v == '1'); }
    { const char *v = getenv("SI_TWIN"); twin_mode = (v && *v == '1'); }
    char self[PATH_MAX];
    snprintf(self, sizeof self, "%s", argv[0]);
    snprintf(ctrl_path, sizeof ctrl_path, "%s/infusiond", dirname(self));

    hw = si_map_hw(1);
    st = si_map_status(1);
    if (!hw || !st) return 1;
    cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;

    name_attach_t *att = name_attach(NULL, SI_GUARDIAN_NAME, 0);
    if (!att) { perror("name_attach"); return 1; }
    si_set_prio(PRIO_GUARDIAN);

    /* 1 kHz watchdog tick delivered as a pulse on our own channel */
    int self_coid = ConnectAttach(0, 0, att->chid, _NTO_SIDE_CHANNEL, 0);
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, self_coid, PRIO_GUARDIAN, SI_PULSE_TICK, 0);
    timer_t tid;
    if (timer_create(CLOCK_MONOTONIC, &ev, &tid) != 0) { perror("timer_create"); return 1; }
    struct itimerspec its = { { 0, GUARDIAN_PERIOD_NS }, { 0, GUARDIAN_PERIOD_NS } };
    /* SI_PRECISE=1 selects a QNX 8 high-resolution timer (TIMER_PRECISE).
       Measured under QEMU/KVM the tick-aligned default timer had lower
       jitter (see docs/results.md), so it is the default. */
    const char *pr = getenv("SI_PRECISE");
    int tflags = (pr && *pr == '1') ? TIMER_PRECISE : 0;
    if (timer_settime(tid, tflags, &its, NULL) != 0) {
        perror("timer_settime");
        timer_settime(tid, 0, &its, NULL);
    }

    hw->guardian_lock = 1;
    hw->clamp_closed = 1;
    st->state = ST_STOPPED;
    si_event(st, "guardian", "info", -1, "guardian online: watchdog %d us, heartbeat timeout %.0f us",
             (int)(GUARDIAN_PERIOD_NS / 1000), hb_timeout_us);
    spawn_controller();

    rx_msg_t msg;
    for (;;) {
        rcvid_t rcvid = MsgReceive(att->chid, &msg, sizeof msg, NULL);
        if (rcvid == -1) continue;
        if (rcvid == 0) {
            switch (msg.pulse.code) {
            case SI_PULSE_TICK:
                on_tick();
                break;
            case SI_PULSE_HEARTBEAT:
                if ((pid_t)msg.pulse.value.sival_int == ctrl_pid) {
                    uint64_t now = ClockCycles();
                    if (hb_seen) {
                        double gap = si_cycles_to_us(now - last_hb);
                        if (gap > st->hb_gap_max_us) st->hb_gap_max_us = gap;
                    }
                    last_hb = now; hb_seen = 1; missed_ticks = 0;
                    st->hb_pulses++;
                }
                break;
            case _PULSE_CODE_DISCONNECT:
                /* the kernel tells us at once when a client's connection
                   disappears - e.g. the controller process just died */
                ConnectDetach(msg.pulse.scoid);
                check_controller();
                break;
            default:
                break;
            }
            continue;
        }
        if (msg.type == _IO_CONNECT) { MsgReply(rcvid, EOK, NULL, 0); continue; }
        if (msg.type > _IO_BASE && msg.type <= _IO_MAX) { MsgError(rcvid, ENOSYS); continue; }
        on_message(rcvid, &msg.si);
    }
}
