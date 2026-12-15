/*
 * pumpstat - read the pump "hardware" registers directly (no controller
 * involved). Useful when the controller is gone, e.g. in the monolithic
 * baseline after a crash.
 */
#include <stdio.h>
#include "safeinfuse.h"

int main(void)
{
    si_hw_t *hw = si_map_hw(0);
    si_status_t *st = si_map_status(0);
    if (!hw || !st) return 1;
    printf("pump hardware: flow %.2f ml/h, pressure %.1f mmHg, clamp %s, motor watchdog %s\n",
           hw->flow_ml_h, hw->pressure_mmHg, (hw->clamp_closed || hw->guardian_lock) ? "CLOSED" : "open",
           hw->motor_wd_tripped ? "TRIPPED (motor stopped)" : "ok");
    printf("delivery interrupted so far: %.0f ms\n", hw->interrupted_ms);
    printf("order: %s %.1f ml/h, state %s, alarm %s\n", st->drug, st->rate_set_ml_h,
           si_state_name(st->state), si_alarm_name(st->alarm));
    return 0;
}
