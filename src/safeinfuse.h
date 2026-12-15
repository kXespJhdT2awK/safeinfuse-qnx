/*
 * SafeInfuse - fault-isolated infusion pump control on QNX 8.0
 * Shared definitions for all processes.
 *
 * Process map (each is a separate QNX process, isolated by the microkernel):
 *   pumphw     simulated pump hardware (motor, clamp, pressure/flow/air sensors), 1 kHz
 *   infusiond  infusion controller, 1 kHz control loop + resource manager /dev/infusion
 *   guardian   independent safety monitor + supervisor (highest priority)
 *   telemd     telemetry/command gateway over TCP (lowest priority)
 *   loadgen    CPU hog used to prove real-time isolation
 */
#ifndef SAFEINFUSE_H
#define SAFEINFUSE_H

#include <stdint.h>
#include <sys/types.h>
#include <sys/neutrino.h>
#include <sys/iomsg.h>

#define SI_HW_SHM        "/safeinfuse_hw"     /* "hardware" registers */
#define SI_STATUS_SHM    "/safeinfuse_status" /* controller + guardian status */
#define SI_GUARDIAN_NAME "safeinfuse_guardian"
#define SI_DEVICE        "/dev/infusion"

/* Priorities (QNX: higher number = more urgent) */
#define PRIO_PUMPHW    62
#define PRIO_GUARDIAN  60
#define PRIO_CONTROL   50
#define PRIO_TWIN      55   /* twinlink: above control, below guardian */
#define PRIO_RESMGR    20
#define PRIO_TELEMD    40   /* above best-effort load; the resmgr inherits it via MsgSend */
#define PRIO_LOADGEN   19   /* saturates every CPU, just below io-sock and the resmgr */

#define CONTROL_PERIOD_NS  1000000L   /* 1 kHz */
#define GUARDIAN_PERIOD_NS 1000000L   /* guardian watchdog tick, 1 kHz */
#define HEARTBEAT_TIMEOUT_US 5000     /* controller declared lost after 5 ms */

#define OCCLUSION_LIMIT_MMHG 500.0
#define FREEFLOW_MARGIN      1.5      /* measured > 1.5x commanded -> free flow */

#define JITTER_BINS 20                /* 5 us bins */
#define EVENT_RING  64

/* ---------- simulated hardware registers ---------- */
typedef struct {
    volatile uint32_t magic;
    /* actuator side (written by controller, overridden by guardian) */
    volatile double   motor_cmd_ml_h;   /* commanded pumping rate */
    volatile uint32_t clamp_closed;     /* 1 = hardware clamp closed (safe state) */
    volatile uint32_t guardian_lock;    /* 1 = guardian has forced safe state; motor ignored */
    volatile uint32_t motor_kick;       /* must change every <10 ms or the motor driver stops */
    volatile uint32_t motor_wd_tripped; /* 1 while the motor watchdog has stopped the motor */
    volatile double   interrupted_ms;   /* total time the motor was stopped by its watchdog */
    /* sensor side (written by pumphw) */
    volatile double   flow_ml_h;
    volatile double   pressure_mmHg;
    volatile uint32_t air_in_line;
    volatile double   volume_ml;
    volatile uint64_t hw_ticks;
    volatile uint32_t hw_stalls;       /* simulator resyncs after a system stall */
    /* fault injection (written by telemd/guardian on request) */
    volatile uint32_t fault_occlusion;
    volatile uint32_t fault_freeflow;
    volatile uint32_t fault_air;
    volatile uint64_t limit_cross_cycles; /* ClockCycles() when pressure first crossed the limit */
} si_hw_t;

typedef enum { ST_STOPPED = 0, ST_RUNNING = 1, ST_SAFE_STOP = 2, ST_GUARDIAN_HOLD = 3 } si_state_t;
typedef enum {
    AL_NONE = 0, AL_OCCLUSION, AL_FREE_FLOW, AL_AIR_IN_LINE,
    AL_CONTROLLER_LOST, AL_DOSE_LIMIT, AL_DEADLINE_MISS
} si_alarm_t;

typedef enum { TWIN_OFF = 0, TWIN_ACTIVE = 1, TWIN_STANDBY = 2, TWIN_FENCED = 3 } si_twin_role_t;

typedef struct {
    uint32_t seq;
    uint64_t t_ms;
    char     source[12];
    char     level[8];
    char     text[120];
    double   latency_us;   /* < 0 when not applicable */
} si_event_t;

/* ---------- shared status (published for telemetry) ---------- */
typedef struct {
    volatile uint32_t magic;
    /* infusion order (written by infusiond after guardian approval) */
    char              drug[24];
    volatile double   rate_set_ml_h;
    volatile double   vtbi_ml;
    volatile uint32_t state;      /* si_state_t */
    volatile uint32_t alarm;      /* si_alarm_t */
    /* controller health */
    volatile pid_t    ctrl_pid;
    volatile uint32_t ctrl_alive;
    volatile uint32_t ctrl_restarts;
    volatile uint64_t cycles;
    volatile double   jitter_max_us;
    volatile double   jitter_mean_us;
    volatile uint32_t hist[JITTER_BINS];
    volatile uint32_t load_on;
    volatile uint32_t hang_request; /* fault: make controller hang */
    volatile uint64_t fault_t_cycles; /* ClockCycles() at fault injection (for latency) */
    volatile double   last_detect_us; /* last fault-to-safe-state latency */
    volatile double   last_gap_ms;    /* delivery interruption during last controller loss */
    volatile uint32_t hb_send_fail;   /* MsgSendPulse failures in the controller */
    volatile int32_t  hb_send_errno;
    volatile double   hb_gap_max_us;  /* largest heartbeat gap seen by the guardian */
    volatile uint64_t hb_shm_seen;    /* guardian ticks that saw the cycle counter advance */
    volatile uint64_t hb_pulses;      /* heartbeat pulses received by the guardian */
    volatile uint32_t diag_deadman;
    volatile uint32_t g_step;         /* diagnostic: last guardian stage reached */
    volatile uint64_t g_step_ms;
    volatile uint32_t sys_stalls;     /* guardian ticks that arrived >3 ms late (whole-system stalls) */
    volatile double   sys_stall_max_us;
    /* TwinPump peer failover (written by twinlink) */
    volatile uint32_t twin_role;      /* si_twin_role_t */
    volatile uint32_t twin_epoch;
    char              twin_owner[8];  /* "A", "B", "none" */
    volatile double   twin_lease_left_ms;
    volatile double   twin_last_reply_age_ms;
    /* event ring, written only by guardian/infusiond under a simple seq scheme */
    volatile uint32_t event_seq;
    si_event_t        events[EVENT_RING];
} si_status_t;

#define SI_MAGIC 0x51A1F05Eu

/* ---------- guardian message protocol (MsgSend / MsgReply) ---------- */
#define SI_MSG_BASE      (_IO_MAX + 0x100)  /* above the _IO_* range (0x100-0x1FF) */
#define SI_MSG_ORDER     (SI_MSG_BASE + 1)  /* controller asks guardian to verify an order */
#define SI_MSG_STOP      (SI_MSG_BASE + 2)
#define SI_MSG_ACK       (SI_MSG_BASE + 3)  /* clinician acknowledges alarm */
#define SI_MSG_FAULT     (SI_MSG_BASE + 4)

#define SI_PULSE_HEARTBEAT (_PULSE_CODE_MINAVAIL + 1)
#define SI_PULSE_TICK      (_PULSE_CODE_MINAVAIL + 2)

typedef struct {
    uint16_t type;       /* SI_MSG_* ; must not collide with _IO_* messages */
    uint16_t subtype;
    char     drug[24];
    double   rate_ml_h;
    double   vtbi_ml;
    char     arg[32];
} si_msg_t;

typedef struct {
    int32_t  ok;          /* 1 accepted, 0 rejected */
    char     reason[96];
} si_reply_t;

/* drug library: hard limits are enforced twice (controller and guardian) */
/*
 * fail policy when the controller is lost (no hardware fault present):
 *   FAIL_STOP  close the clamp (anticoagulants, insulin: an unmonitored
 *              infusion is the hazard)
 *   FAIL_HOLD  the guardian keeps delivering the last verified rate itself
 *              (vasopressors, sedatives: an interruption is the hazard -
 *              norepinephrine has a half-life of ~2-3 minutes)
 */
typedef enum { FAIL_STOP = 0, FAIL_HOLD = 1 } si_fail_t;
typedef struct { const char *name; double soft_max; double hard_max; si_fail_t fail; } si_drug_t;
static const si_drug_t SI_DRUGS[] = {
    { "heparin",        25.0,  40.0, FAIL_STOP },
    { "insulin",        10.0,  15.0, FAIL_STOP },
    { "norepinephrine", 30.0,  60.0, FAIL_HOLD },
    { "propofol",       40.0,  60.0, FAIL_HOLD },
    { "saline",        250.0, 500.0, FAIL_STOP },
};
#define SI_NDRUGS (sizeof(SI_DRUGS) / sizeof(SI_DRUGS[0]))

/* helpers implemented in common.c */
si_hw_t     *si_map_hw(int create);
si_status_t *si_map_status(int create);
uint64_t     si_now_ms(void);
double       si_cycles_to_us(uint64_t cycles);
void         si_set_prio(int prio);
void         si_event(si_status_t *st, const char *source, const char *level,
                      double latency_us, const char *fmt, ...);
const si_drug_t *si_find_drug(const char *name);
const char  *si_state_name(uint32_t s);
const char  *si_alarm_name(uint32_t a);

#endif
