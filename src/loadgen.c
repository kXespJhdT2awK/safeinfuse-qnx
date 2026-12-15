/*
 * loadgen - CPU hog used to show real-time isolation.
 * Spins one thread per CPU at priority 19 so every CPU is 100% busy.
 * The 1 kHz control loop (50) and the guardian (60) must not notice.
 * Exits by itself after 120 s as a safety net.
 */
#include <pthread.h>
#include <stdio.h>
#include <unistd.h>
#include <stdlib.h>
#include <signal.h>
#include <sys/syspage.h>
#include "safeinfuse.h"

static void *spin(void *arg)
{
    (void)arg;
    si_set_prio(PRIO_LOADGEN);
    volatile unsigned long x = 0;
    for (;;) x++;
    return NULL;
}

int main(void)
{
    alarm(120);
    int ncpu = _syspage_ptr->num_cpu;
    fprintf(stderr, "[loadgen] spinning %d threads at priority %d\n", ncpu, PRIO_LOADGEN);
    pthread_t t;
    for (int i = 1; i < ncpu; i++) pthread_create(&t, NULL, spin, NULL);
    spin(NULL);
    return 0;
}
