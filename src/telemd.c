/*
 * telemd - telemetry and command gateway (lowest priority).
 *
 * Streams newline-delimited JSON to one TCP client at 20 Hz and accepts
 * text commands. Clinical commands (start/stop/ack) are forwarded to the
 * controller through its resource manager, /dev/infusion, with ordinary
 * POSIX open()/write(): telemd has no special path into the controller.
 * Fault-injection commands exist only for the demo.
 */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/neutrino.h>
#include <sys/wait.h>
#include <libgen.h>
#include <limits.h>
#include "safeinfuse.h"

extern char **environ;

static si_hw_t     *hw;
static si_status_t *st;
static pid_t        load_pid = -1;
static char         bindir[PATH_MAX];

static int send_all(int fd, const char *buf, size_t len)
{
    while (len > 0) {
        ssize_t n = send(fd, buf, len, 0);
        if (n <= 0) return -1;
        buf += n;
        len -= (size_t)n;
    }
    return 0;
}

static void json_escape(const char *in, char *out, size_t sz)
{
    size_t o = 0;
    for (; *in && o + 2 < sz; in++) {
        if (*in == '"' || *in == '\\') out[o++] = '\\';
        out[o++] = (*in >= 32) ? *in : ' ';
    }
    out[o] = 0;
}

static void write_device(const char *cmd, int client)
{
    int fd = open(SI_DEVICE, O_WRONLY);
    char line[256];
    if (fd < 0) {
        snprintf(line, sizeof line, "{\"type\":\"event\",\"seq\":0,\"t_ms\":%llu,\"source\":\"telemd\","
                 "\"level\":\"warn\",\"text\":\"%s unavailable: %s\"}\n",
                 (unsigned long long)si_now_ms(), SI_DEVICE, strerror(errno));
        send_all(client, line, strlen(line));
        return;
    }
    ssize_t n = write(fd, cmd, strlen(cmd));
    int err = errno;
    close(fd);
    if (n < 0) {
        char esc[160];
        json_escape(cmd, esc, sizeof esc);
        snprintf(line, sizeof line, "{\"type\":\"event\",\"seq\":0,\"t_ms\":%llu,\"source\":\"telemd\","
                 "\"level\":\"warn\",\"text\":\"'%s' refused by %s: %s\"}\n",
                 (unsigned long long)si_now_ms(), esc, SI_DEVICE, strerror(err));
        send_all(client, line, strlen(line));
    }
}

static void handle_command(char *cmd, int client)
{
    char a[16] = "", b[16] = "";
    sscanf(cmd, "%15s %15s", a, b);

    if (!strcmp(a, "start") || !strcmp(a, "stop") || !strcmp(a, "ack")) {
        write_device(cmd, client);
    } else if (!strcmp(a, "fault")) {
        uint64_t now = ClockCycles();
        if (!strcmp(b, "occlusion"))      { hw->fault_occlusion = 1; si_event(st, "telemd", "info", -1, "fault injected: downstream occlusion"); }
        else if (!strcmp(b, "freeflow"))  { st->fault_t_cycles = now; hw->fault_freeflow = 1; si_event(st, "telemd", "info", -1, "fault injected: free-flow (motor bypass)"); }
        else if (!strcmp(b, "air"))       { st->fault_t_cycles = now; hw->fault_air = 1; si_event(st, "telemd", "info", -1, "fault injected: air in line"); }
        else if (!strcmp(b, "kill_ctrl")) {
            pid_t p = st->ctrl_pid;
            si_event(st, "telemd", "info", -1, "fault injected: kill -9 controller pid %d", (int)p);
            st->fault_t_cycles = ClockCycles();
            if (p > 0) kill(p, SIGKILL);
        }
        else if (!strcmp(b, "deadlock_ctrl")) { st->fault_t_cycles = now; st->hang_request = 2; si_event(st, "telemd", "info", -1, "fault injected: controller deadlock"); }
        else if (!strcmp(b, "hang_ctrl")) { st->fault_t_cycles = now; st->hang_request = 1; si_event(st, "telemd", "info", -1, "fault injected: controller runaway loop"); }
        else if (!strcmp(b, "clear"))     { hw->fault_occlusion = hw->fault_freeflow = hw->fault_air = 0; si_event(st, "telemd", "info", -1, "faults cleared"); }
    } else if (!strcmp(a, "load")) {
        if (!strcmp(b, "on") && load_pid <= 0) {
            char path[PATH_MAX];
            snprintf(path, sizeof path, "%s/loadgen", bindir);
            char *argv[] = { path, NULL };
            if (posix_spawn(&load_pid, path, NULL, NULL, argv, environ) == 0) {
                st->load_on = 1;
                si_event(st, "telemd", "info", -1, "CPU load generator started (pid %d)", (int)load_pid);
            }
        } else if (!strcmp(b, "off") && load_pid > 0) {
            kill(load_pid, SIGKILL);
            waitpid(load_pid, NULL, 0);
            load_pid = -1;
            st->load_on = 0;
            si_event(st, "telemd", "info", -1, "CPU load generator stopped");
        }
    }
}

static const char *twin_role_name(uint32_t r)
{
    switch (r) {
    case TWIN_ACTIVE:  return "ACTIVE";
    case TWIN_STANDBY: return "STANDBY";
    case TWIN_FENCED:  return "FENCED";
    default:           return "OFF";
    }
}

static int format_telemetry(char *buf, size_t sz)
{
    char hist[200];
    size_t o = 0;
    for (int i = 0; i < JITTER_BINS; i++)
        o += snprintf(hist + o, sizeof hist - o, "%s%u", i ? "," : "", st->hist[i]);
    /* p99 from the histogram */
    uint64_t total = 0, acc = 0;
    for (int i = 0; i < JITTER_BINS; i++) total += st->hist[i];
    double p99 = 0;
    for (int i = 0; i < JITTER_BINS; i++) {
        acc += st->hist[i];
        if (total && acc * 100 >= total * 99) { p99 = (i + 1) * 5.0; break; }
    }
    const si_drug_t *d = si_find_drug((const char *)st->drug);
    const char *policy = !d ? "none" : (d->fail == FAIL_HOLD ? "fail_operational" : "fail_safe_stop");
    return snprintf(buf, sz,
        "{\"type\":\"telemetry\",\"t_ms\":%llu,\"state\":\"%s\",\"alarm\":\"%s\",\"drug\":\"%s\","
        "\"rate_set_ml_h\":%.2f,\"flow_ml_h\":%.2f,\"pressure_mmHg\":%.1f,\"volume_ml\":%.3f,"
        "\"vtbi_ml\":%.1f,\"clamp_closed\":%s,\"ctrl_pid\":%d,\"ctrl_alive\":%s,\"ctrl_restarts\":%u,"
        "\"loop_hz\":1000,\"cycles\":%llu,\"jitter_us\":{\"max\":%.1f,\"p99\":%.1f,\"mean\":%.2f},"
        "\"hist\":[%s],\"load\":\"%s\",\"fail_policy\":\"%s\",\"interrupted_ms\":%.0f,"
        "\"motor_wd_tripped\":%s,\"sys_stalls\":%u,\"sys_stall_max_us\":%.0f,"
        "\"twin_role\":\"%s\",\"twin_epoch\":%u,\"twin_owner\":\"%s\",\"twin_lease_left_ms\":%.1f,"
        "\"twin_reply_age_ms\":%.1f}\n",
        (unsigned long long)si_now_ms(), si_state_name(st->state), si_alarm_name(st->alarm), st->drug,
        st->rate_set_ml_h, hw->flow_ml_h, hw->pressure_mmHg, hw->volume_ml, st->vtbi_ml,
        (hw->clamp_closed || hw->guardian_lock) ? "true" : "false", (int)st->ctrl_pid,
        (st->ctrl_pid > 0 && kill(st->ctrl_pid, 0) == 0) ? "true" : "false", st->ctrl_restarts, (unsigned long long)st->cycles,
        st->jitter_max_us, p99, st->jitter_mean_us, hist, st->load_on ? "hog" : "none",
        policy, hw->interrupted_ms, hw->motor_wd_tripped ? "true" : "false", st->sys_stalls, st->sys_stall_max_us,
        twin_role_name(st->twin_role), st->twin_epoch, st->twin_owner[0] ? st->twin_owner : "none",
        st->twin_lease_left_ms, st->twin_last_reply_age_ms);
}

static void serve(int client)
{
    uint32_t seen = st->event_seq;
    char rx[512];
    size_t rxlen = 0;
    int flag = 1;
    setsockopt(client, IPPROTO_TCP, TCP_NODELAY, &flag, sizeof flag);

    for (;;) {
        fd_set rf;
        FD_ZERO(&rf);
        FD_SET(client, &rf);
        struct timeval tv = { 0, 50000 };
        int r = select(client + 1, &rf, NULL, NULL, &tv);
        if (r < 0 && errno != EINTR) return;
        if (r > 0 && FD_ISSET(client, &rf)) {
            ssize_t n = recv(client, rx + rxlen, sizeof rx - 1 - rxlen, 0);
            if (n <= 0) return;
            rxlen += (size_t)n;
            rx[rxlen] = 0;
            char *nl;
            while ((nl = strchr(rx, '\n')) != NULL) {
                *nl = 0;
                if (nl > rx && nl[-1] == '\r') nl[-1] = 0;
                handle_command(rx, client);
                size_t rest = rxlen - (size_t)(nl + 1 - rx);
                memmove(rx, nl + 1, rest);
                rxlen = rest;
                rx[rxlen] = 0;
            }
            if (rxlen >= sizeof rx - 1) rxlen = 0;
        }

        char out[1400];
        /* new events */
        uint32_t now_seq = st->event_seq;
        if (now_seq - seen > EVENT_RING) seen = now_seq - EVENT_RING;
        while (seen != now_seq) {
            si_event_t e = st->events[(seen + 1) % EVENT_RING];
            if (e.seq == 0) break;            /* slot still being written: retry next round */
            seen++;
            if (e.seq != seen) continue;      /* overwritten by a newer event (ring wrapped) */
            char text[200];
            json_escape(e.text, text, sizeof text);
            char lat[32] = "null";
            if (e.latency_us >= 0) snprintf(lat, sizeof lat, "%.1f", e.latency_us);
            int len = snprintf(out, sizeof out,
                "{\"type\":\"event\",\"seq\":%u,\"t_ms\":%llu,\"source\":\"%s\",\"level\":\"%s\","
                "\"text\":\"%s\",\"latency_us\":%s}\n",
                e.seq, (unsigned long long)e.t_ms, e.source, e.level, text, lat);
            if (send_all(client, out, (size_t)len) != 0) return;
        }
        static uint64_t last_tx;
        if (si_now_ms() - last_tx >= 50) {
            last_tx = si_now_ms();
            int len = format_telemetry(out, sizeof out);
            if (send_all(client, out, (size_t)len) != 0) return;
        }
    }
}

int main(int argc, char **argv)
{
    int port = argc > 1 ? atoi(argv[1]) : 7000;
    char self[PATH_MAX];
    snprintf(self, sizeof self, "%s", argv[0]);
    snprintf(bindir, sizeof bindir, "%s", dirname(self));
    signal(SIGPIPE, SIG_IGN);

    hw = si_map_hw(1);
    st = si_map_status(1);
    if (!hw || !st) return 1;
    si_set_prio(PRIO_TELEMD);

    int s = socket(AF_INET, SOCK_STREAM, 0);
    int one = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in a;
    memset(&a, 0, sizeof a);
    a.sin_family = AF_INET;
    a.sin_port = htons((uint16_t)port);
    a.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(s, (struct sockaddr *)&a, sizeof a) != 0 || listen(s, 2) != 0) {
        perror("telemd bind/listen");
        return 1;
    }
    si_event(st, "telemd", "info", -1, "telemetry gateway listening on tcp/%d", port);
    for (;;) {
        int c = accept(s, NULL, NULL);
        if (c < 0) continue;
        si_event(st, "telemd", "info", -1, "dashboard connected");
        serve(c);
        close(c);
    }
}
