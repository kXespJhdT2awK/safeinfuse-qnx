/*
 * twinlink - TwinPump peer failover link (one per pump).
 *
 *   twinlink <A|B> <ACTIVE|STANDBY> [host=10.0.2.2] [port=9500]
 *
 * Every 2 ms (kernel timer pulse, SCHED_FIFO priority 55: above the
 * controller, below the guardian) it sends a heartbeat to the lease
 * arbiter C over UDP and drains C's replies without blocking:
 *   HB  id=A epoch=E seq=N role=R cmd=X prog=P drug=D rate=R vtbi=V
 *   REQ id=B epoch=E+1                       (standby asks for the lease)
 *   ST  owner=.. epoch=.. you=OWNER|STANDBY|FENCED lease_left_ms=..
 *       owner_expired=0|1 line_flow=.. order=drug:rate:vtbi
 *
 * Rules:
 *  - you=FENCED            -> stop the motor locally, adopt the new epoch, STANDBY.
 *  - STANDBY + owner_expired -> REQ epoch+1; you=OWNER -> ACTIVE and start the
 *                             order from C through /dev/infusion.
 *  - ACTIVE holding a lease and no reply for 100 ms -> fail silent (stop).
 *  - ACTIVE and the local guardian safe-stopped for CONTROLLER_LOST -> give the
 *    lease up (prog is frozen so C lets it expire and the peer takes over).
 * prog only advances while this pump is ACTIVE, so a pump that is not
 * delivering can never keep a lease alive.
 */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/neutrino.h>
#include <sys/socket.h>
#include "safeinfuse.h"

#define TWIN_PERIOD_NS     2000000L   /* 2 ms */
#define TWIN_SILENT_MS     150.0      /* no reply while ACTIVE -> fail silent; must stay below the arbiter lease (250 ms) */
#define TWIN_STALL_MS      20.0       /* a 2 ms loop that wakes >20 ms late means this guest was paused */
#define TWIN_FENCE_SHOW_MS 1000       /* keep FENCED visible in telemetry */

static si_hw_t     *hw;
static si_status_t *st;
static char         my_id = 'A';
static uint32_t     role = TWIN_STANDBY;
static uint32_t     epoch;
static int          have_lease;       /* C confirmed us as OWNER for the current epoch */
static int          req_sent;
static uint64_t     prog_frozen;
static uint64_t     fenced_until_ms;

static const char *role_str(uint32_t r)
{
    return r == TWIN_ACTIVE ? "ACTIVE" : r == TWIN_FENCED ? "FENCED" : "STANDBY";
}

static double now_ms_f(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
}

/* act on the hardware first, bookkeeping second */
static void local_stop(const char *why)
{
    hw->motor_cmd_ml_h = 0.0;
    hw->clamp_closed = 1;
    int was = st->state;
    if (st->state == ST_RUNNING || st->state == ST_GUARDIAN_HOLD) st->state = ST_STOPPED;
    hw->motor_cmd_ml_h = 0.0;
    si_event(st, "twinlink", "alarm", -1, "pump %c %s -> motor stopped locally (was %s)",
             my_id, why, si_state_name(was));
}

static void start_order(const char *order)
{
    char drug[24];
    double rate = 0, vtbi = 0;
    char buf[96];
    snprintf(buf, sizeof buf, "%s", order);
    char *c1 = strchr(buf, ':');
    if (!c1) goto bad;
    *c1 = 0;
    char *c2 = strchr(c1 + 1, ':');
    if (!c2) goto bad;
    *c2 = 0;
    snprintf(drug, sizeof drug, "%.23s", buf);
    rate = atof(c1 + 1);
    vtbi = atof(c2 + 1);
    if (!drug[0] || strcmp(drug, "none") == 0 || rate <= 0 || vtbi <= 0) goto bad;

    char cmd[96];
    int n = snprintf(cmd, sizeof cmd, "start %s %g %g\n", drug, rate, vtbi);
    int fd = open(SI_DEVICE, O_WRONLY);
    if (fd < 0) {
        si_event(st, "twinlink", "alarm", -1, "pump %c owner but cannot open %s: %s",
                 my_id, SI_DEVICE, strerror(errno));
        return;
    }
    ssize_t w = write(fd, cmd, (size_t)n);
    int e = errno;
    close(fd);
    if (w != n)
        si_event(st, "twinlink", "alarm", -1, "pump %c takeover order rejected: %s", my_id,
                 w < 0 ? strerror(e) : "short write");
    else
        si_event(st, "twinlink", "info", -1, "pump %c took over (epoch %u): start %s %g ml/h vtbi %g",
                 my_id, epoch, drug, rate, vtbi);
    return;
bad:
    si_event(st, "twinlink", "warn", -1, "pump %c owner, no usable order (\"%s\")", my_id, order);
}

/* extract value of key=... from a reply line (space separated) */
static int kv(const char *line, const char *key, char *out, size_t sz)
{
    size_t kl = strlen(key);
    const char *p = line;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == line || p[-1] == ' ') && p[kl] == '=') {
            p += kl + 1;
            size_t i = 0;
            while (p[i] && p[i] != ' ' && p[i] != '\n' && p[i] != '\r' && i + 1 < sz) { out[i] = p[i]; i++; }
            out[i] = 0;
            return 1;
        }
        p += kl;
    }
    return 0;
}

static void handle_reply(char *line, double *last_reply)
{
    if (strncmp(line, "ST", 2) != 0 || (line[2] != ' ' && line[2] != 0)) return;
    char owner[8] = "none", ep[16] = "0", you[12] = "", left[24] = "0", exp[4] = "0", order[96] = "";
    kv(line, "owner", owner, sizeof owner);
    kv(line, "epoch", ep, sizeof ep);
    kv(line, "you", you, sizeof you);
    kv(line, "lease_left_ms", left, sizeof left);
    kv(line, "owner_expired", exp, sizeof exp);
    kv(line, "order", order, sizeof order);
    uint32_t c_epoch = (uint32_t)strtoul(ep, NULL, 10);

    *last_reply = now_ms_f();
    snprintf(st->twin_owner, sizeof st->twin_owner, "%s", owner);
    st->twin_lease_left_ms = atof(left);

    if (strcmp(you, "FENCED") == 0) {
        if (role == TWIN_ACTIVE || hw->motor_cmd_ml_h > 0 || st->state == ST_RUNNING)
            local_stop("FENCED by arbiter (stale epoch)");
        si_event(st, "twinlink", "warn", -1, "pump %c fenced: epoch %u -> %u, now STANDBY",
                 my_id, epoch, c_epoch);
        epoch = c_epoch;
        role = TWIN_STANDBY;
        have_lease = 0;
        req_sent = 0;
        fenced_until_ms = si_now_ms() + TWIN_FENCE_SHOW_MS;
        return;
    }

    int expired = atoi(exp) == 1;
    if (strcmp(you, "OWNER") == 0) {
        if (expired) {
            /* our lease ran out and C has cut our drive: stop, then ask again */
            if (role == TWIN_ACTIVE && have_lease) {
                local_stop("lease expired at arbiter");
                role = TWIN_FENCED;
                have_lease = 0;
                fenced_until_ms = si_now_ms() + TWIN_FENCE_SHOW_MS;
            }
            if (role != TWIN_ACTIVE) { epoch = c_epoch; req_sent = 1; }
            return;
        }
        if (role == TWIN_ACTIVE || req_sent) {
            int newly = !have_lease;
            epoch = c_epoch;
            role = TWIN_ACTIVE;
            have_lease = 1;
            req_sent = 0;
            if (newly) {
                si_event(st, "twinlink", "info", -1, "pump %c holds the lease (epoch %u)", my_id, epoch);
                if (st->state != ST_RUNNING) start_order(order);
            }
        }
        return;
    }

    /* you=STANDBY */
    if (role == TWIN_ACTIVE && (have_lease || (strcmp(owner, "none") != 0 && owner[0] != my_id))) {
        local_stop("lost the lease");
        role = TWIN_STANDBY;
        have_lease = 0;
    }
    if (role != TWIN_ACTIVE) {
        if (c_epoch > epoch || epoch == 0) epoch = c_epoch;
        if (role == TWIN_FENCED && c_epoch >= epoch) {
            /* FENCED is transient: C sees us as a plain standby now. Motor stays off. */
            hw->motor_cmd_ml_h = 0.0;
            if (st->state != ST_RUNNING) hw->clamp_closed = 1;
            role = TWIN_STANDBY;
            si_event(st, "twinlink", "info", -1, "pump %c FENCED -> STANDBY (epoch %u)", my_id, epoch);
        }
        req_sent = expired;      /* REQ epoch+1 goes out with the next HB */
    }
}

int main(int argc, char **argv)
{
    if (argc < 3) {
        fprintf(stderr, "usage: %s <A|B> <ACTIVE|STANDBY> [host] [port]\n", argv[0]);
        return 2;
    }
    my_id = argv[1][0];
    role = strcmp(argv[2], "ACTIVE") == 0 ? TWIN_ACTIVE : TWIN_STANDBY;
    epoch = role == TWIN_ACTIVE ? 1 : 0;
    const char *host = argc > 3 ? argv[3] : "10.0.2.2";
    int port = argc > 4 ? atoi(argv[4]) : 9500;

    hw = si_map_hw(0);
    st = si_map_status(0);
    if (!hw || !st) { fprintf(stderr, "twinlink: start pumphw/guardian first\n"); return 1; }

    int s = socket(AF_INET, SOCK_DGRAM, 0);
    if (s < 0) { perror("socket"); return 1; }
    struct sockaddr_in to;
    memset(&to, 0, sizeof to);
    to.sin_family = AF_INET;
    to.sin_port = htons((uint16_t)port);
    if (inet_pton(AF_INET, host, &to.sin_addr) != 1) { fprintf(stderr, "bad host %s\n", host); return 1; }
    fcntl(s, F_SETFL, fcntl(s, F_GETFL) | O_NONBLOCK);

    si_set_prio(PRIO_TWIN);
    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, coid, PRIO_TWIN, SI_PULSE_TICK, 0);
    timer_t tid;
    if (timer_create(CLOCK_MONOTONIC, &ev, &tid) != 0) { perror("timer_create"); return 1; }
    struct itimerspec its = { { 0, TWIN_PERIOD_NS }, { 0, TWIN_PERIOD_NS } };
    if (timer_settime(tid, 0, &its, NULL) != 0) { perror("timer_settime"); return 1; }

    si_event(st, "twinlink", "info", -1, "pump %c twinlink up: %s, arbiter %s:%d, 2 ms HB",
             my_id, role_str(role), host, port);
    printf("twinlink %c %s -> %s:%d\n", my_id, role_str(role), host, port);
    fflush(stdout);

    double last_reply = now_ms_f();
    uint64_t seq = 0;
    prog_frozen = st->cycles;

    for (;;) {
        struct _pulse pulse;
        if (MsgReceivePulse(chid, &pulse, sizeof pulse, NULL) == -1) continue;
        if (pulse.code != SI_PULSE_TICK) continue;

        /* drain every reply that arrived since the last tick */
        char rx[512];
        for (;;) {
            struct sockaddr_in from;
            socklen_t fl = sizeof from;
            ssize_t n = recvfrom(s, rx, sizeof rx - 1, 0, (struct sockaddr *)&from, &fl);
            if (n <= 0) break;
            if (from.sin_addr.s_addr != to.sin_addr.s_addr) continue;
            rx[n] = 0;
            handle_reply(rx, &last_reply);
        }

        /* If this whole guest was paused (hypervisor stall), time we did not
           observe must not count against the arbiter link: restart the reply
           window, exactly like the guardian does for heartbeats. */
        static double last_loop = 0;
        double tnow = now_ms_f();
        if (last_loop > 0 && tnow - last_loop > TWIN_STALL_MS) {
            last_reply = tnow;
            st->sys_stalls++;
        }
        last_loop = tnow;
        double age = tnow - last_reply;

        /* fail silent: we cannot confirm we still hold the lease */
        if (role == TWIN_ACTIVE && have_lease && age > TWIN_SILENT_MS) {
            local_stop("no reply from arbiter within the fail-silent limit");
            role = TWIN_FENCED;
            have_lease = 0;
            fenced_until_ms = si_now_ms() + TWIN_FENCE_SHOW_MS;
        }
        /* local controller lost and safe-stopped: hand the lease to the peer */
        if (role == TWIN_ACTIVE && have_lease && st->state == ST_SAFE_STOP &&
            st->alarm == AL_CONTROLLER_LOST) {
            local_stop("controller lost, releasing lease to peer");
            role = TWIN_FENCED;
            have_lease = 0;
            fenced_until_ms = si_now_ms() + TWIN_FENCE_SHOW_MS;
        }

        /* prog advances only while ACTIVE, so a non-delivering pump never renews a lease */
        uint64_t prog;
        if (role == TWIN_ACTIVE) prog = prog_frozen = st->cycles;
        else prog = prog_frozen;
        double cmd = role == TWIN_ACTIVE ? hw->motor_cmd_ml_h : 0.0;

        char tx[256];
        int n = snprintf(tx, sizeof tx,
                         "HB id=%c epoch=%u seq=%llu role=%s cmd=%.3f prog=%llu drug=%s rate=%.3f vtbi=%.3f",
                         my_id, epoch, (unsigned long long)++seq, role_str(role), cmd,
                         (unsigned long long)prog, st->drug[0] ? st->drug : "none",
                         st->rate_set_ml_h, st->vtbi_ml);
        sendto(s, tx, (size_t)n, 0, (struct sockaddr *)&to, sizeof to);
        if (role != TWIN_ACTIVE && req_sent) {
            n = snprintf(tx, sizeof tx, "REQ id=%c epoch=%u", my_id, epoch + 1);
            sendto(s, tx, (size_t)n, 0, (struct sockaddr *)&to, sizeof to);
        }

        /* publish */
        st->twin_role = (si_now_ms() < fenced_until_ms) ? TWIN_FENCED : role;
        st->twin_epoch = epoch;
        st->twin_last_reply_age_ms = age;
        if (!have_lease && role != TWIN_ACTIVE) st->twin_lease_left_ms = 0;
    }
    return 0;
}
