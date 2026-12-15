/*
 * pumphw - simulated infusion pump hardware.
 * Stands in for the motor driver, pinch clamp and the downstream pressure,
 * flow and air-in-line sensors. Runs a 1 kHz physical model in its own
 * process so that the controller and the guardian interact with it exactly
 * as they would with memory-mapped device registers.
 */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <signal.h>
#include "safeinfuse.h"

static double noise(void) { return ((double)rand() / RAND_MAX - 0.5); }

int main(void)
{
    si_hw_t *hw = si_map_hw(1);
    si_status_t *st = si_map_status(1);
    if (!hw) return 1;
    si_set_prio(PRIO_PUMPHW);

    const double dt = 0.001;          /* 1 ms */
    const double tau = 0.05;          /* line compliance time constant */
    const double base_p = 30.0;       /* mmHg at zero flow */
    double flow = 0, pressure = base_p;

    uint32_t last_kick = 0;
    int kick_age_ms = 0;
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    fprintf(stderr, "[pumphw] simulated pump hardware online (1 kHz)\n");

    for (;;) {
        next.tv_nsec += 1000000L;
        if (next.tv_nsec >= 1000000000L) { next.tv_nsec -= 1000000000L; next.tv_sec++; }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);

        /* If the whole system was paused (e.g. by a hypervisor), do not
           replay the missed milliseconds in a burst: nobody else could run
           during them either, and a burst would trip the motor watchdog on
           time that no process actually saw. Resynchronise and count it. */
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        long behind_ns = (now.tv_sec - next.tv_sec) * 1000000000L + (now.tv_nsec - next.tv_nsec);
        if (behind_ns > 3000000L) {
            next = now;
            hw->hw_stalls++;
        }

        /* motor driver watchdog: a real driver stops the motor if its
           command register is not refreshed, here within 10 ms */
        if (hw->motor_kick != last_kick) { last_kick = hw->motor_kick; kick_age_ms = 0; }
        else if (kick_age_ms < 1000000) kick_age_ms++;
        int wd = kick_age_ms > 10 && hw->motor_cmd_ml_h > 0;
        hw->motor_wd_tripped = wd;
        if (wd) hw->interrupted_ms += 1.0;

        int blocked = hw->clamp_closed || hw->guardian_lock;
        double motor = (blocked || wd) ? 0.0 : hw->motor_cmd_ml_h;
        double target;

        if (hw->fault_freeflow && !blocked) {
            target = 300.0;                       /* gravity free-flow, motor bypassed */
        } else if (hw->fault_occlusion) {
            target = 0.0;                         /* downstream line blocked */
        } else {
            target = motor;
        }
        flow += (target - flow) * dt / tau;

        if (hw->fault_occlusion && !blocked) {
            pressure += 20.0 * motor * dt;        /* pump keeps pushing into a closed line */
        } else {
            double p_target = base_p + 0.6 * flow;
            pressure += (p_target - pressure) * dt / 0.2;
        }

        hw->flow_ml_h = fmax(0.0, flow + 0.02 * flow * noise());
        double p_pub = pressure + 0.8 * noise();
        hw->pressure_mmHg = p_pub;
        /* timestamp the first published sample above the occlusion limit */
        if (p_pub > OCCLUSION_LIMIT_MMHG) {
            if (hw->limit_cross_cycles == 0) hw->limit_cross_cycles = ClockCycles();
        } else if (p_pub < OCCLUSION_LIMIT_MMHG * 0.8) {
            hw->limit_cross_cycles = 0;
        }
        hw->air_in_line = hw->fault_air ? 1 : 0;
        hw->volume_ml += flow * dt / 3600.0;
        hw->hw_ticks++;

        /* DIAGNOSTIC dead-man: if an injected runaway is still running 10 s
           later, kill it so the system can be inspected afterwards. */
        if (st && st->hang_request == 1 && st->fault_t_cycles &&
            si_cycles_to_us(ClockCycles() - st->fault_t_cycles) > 10e6) {
            st->diag_deadman++;
            if (st->ctrl_pid > 0) kill(st->ctrl_pid, SIGKILL);
            st->hang_request = 0;
        }
    }
    return 0;
}
