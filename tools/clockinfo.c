/* print kernel clock period and measure nanosleep/timer accuracy */
#include <stdio.h>
#include <time.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>
int main(void){
    struct _clockperiod cp; ClockPeriod(CLOCK_REALTIME, NULL, &cp, 0);
    printf("clock period %lu ns, cycles/s %llu\n", (unsigned long)cp.nsec, (unsigned long long)SYSPAGE_ENTRY(qtime)->cycles_per_sec);
    struct _clockperiod np = {100000, 0};
    int rc = ClockPeriod(CLOCK_REALTIME, &np, NULL, 0);
    ClockPeriod(CLOCK_REALTIME, NULL, &cp, 0);
    printf("set 100us rc=%d -> %lu ns\n", rc, (unsigned long)cp.nsec);
    return 0;
}
