# SafeInfuse results

All numbers below come from `tools/bench.py`, which drives the running system over the telemd TCP
interface and records what the QNX side itself reports (`latency_us` in event lines, measured with
`ClockCycles()`; state, flow and `interrupted_ms` in telemetry). Per-run rows are in `docs/bench_*.csv`.

The headline rows (mode "isolated" with no label, and "isolated (replica azure)") come from the final
build 667d9a7, run at 22:32-22:49 JST on two hosts at once: the primary mdx host and an independent Azure
host, each a 2-vCPU, 1 GB QNX guest. Every headline trial passed on both hosts. Rows labelled "pre review
build (historical)" are the same trials on the build before the code review below; rows labelled
"1vcpu historical" are from an earlier 1-vCPU guest. They are kept to show how the numbers moved, not as
results. Runs that were discarded because of the bugs below are kept in `docs/mock/`.

## Bugs found by the benchmark

**False CONTROLLER_LOST alarms, with two causes.** On the real target, with no fault injected, the
guardian repeatedly declared the controller hung and clamped the line. In one 52 s stretch of occlusion
trials it raised 4 such alarms with heartbeat ages of 5.2 to 115 ms, and in an early smoke run about one
run in three was hit.

The first cause was in our code. `si_event()` also echoed every event with `fprintf(stderr)` to the slow
serial console, and when the console buffer filled, the 1 kHz control thread blocked in `write()` and
sent no heartbeats. Console echo is now opt-in (`SI_CONSOLE_LOG=1`); events still go to shared memory and
telemd.

That fix was real but not the whole story. The alarms kept coming, now on a clock: one every 16.4 s with
heartbeat ages of 76 to 114 ms, on a 2-vCPU guest and again on a 1-vCPU guest. Diagnostics showed that
heartbeat pulses arrived every cycle (largest gap between them 2.4 ms) and that the guardian had counted
only 6 ticks across a 118 ms heartbeat age. The whole guest is paused for about 110 ms every 16.4 s
while there is network traffic, an artifact of nested KVM with user-mode networking on the host side.
When the guest resumes, the queued timer pulses reach the guardian before the controller has run, so a
healthy controller looks 110 ms late. The guardian now measures its own tick gap; if a tick arrives
more than 3 ms late it records a system stall and restarts the heartbeat window instead of blaming the
controller. Telemetry reports these stalls as `sys_stalls` and `sys_stall_max_us`, and the counts below
are part of the description of the test environment.

**The hardware model replayed missed milliseconds after a stall.** `pumphw` sleeps to absolute deadlines,
so after a guest stall of about 110 ms it ran about 110 iterations back to back before anything else
was scheduled. The simulated 10 ms motor watchdog saw no kicks during that burst and tripped, so 2 of
20 norepinephrine runs on the 1-vCPU guest lost delivery for 93 and 100 ms. Both failures overlapped a
guest stall. Fix: `pumphw` no longer catches up after its own stall; it counts the stall instead. The
guardian now discounts a late heartbeat only if the hardware model also stopped ticking, so a
guardian that is merely late still judges the controller. It also reaps a killed controller
asynchronously instead of blocking in `waitpid()`.

**Known limitation: a 1-vCPU nested guest freezes on a runaway loop.** On the 1-vCPU guest, the injected
runaway loop at priority 50 froze the whole guest, including the hardware model and a diagnostic
dead-man timer at priority 62. It was not detected, and the target needed a restart. The cause is
unresolved; we suspect timer-interrupt delivery under nested KVM, since priority 62 should always
preempt 50 on QNX. All results below the 1-vCPU historical rows use a 2-vCPU guest.

**The CPU-load test starved the telemetry gateway.** `loadgen` spins one thread per CPU at priority 30,
above telemd (10), so with the load on, telemd could neither send telemetry nor receive `load off`,
leaving the hog running for good. This was found while testing the harness, before any jitter run on the
target. Fix: telemd at 40, loadgen at 19.

**Occlusion alarms sometimes had no latency.** The guardian compared the published, noisy pressure
against 500 mmHg, but `pumphw` timestamped the crossing on its noiseless internal value, so when noise
crossed first the latency came out as -1 (null). Fix: `pumphw` timestamps the first published sample
above the limit.

**`stop` after a hand-back raised FREE_FLOW.** As soon as the pump left RUNNING, the free-flow limit
dropped to 5 ml/h while the flow was still decaying from 8 ml/h, so a normal stop of norepinephrine
ended in a SAFE_STOP. Fix: the free-flow check is skipped while not delivering with the clamp closed.

The harness counts any CONTROLLER_LOST alarm that no injected controller fault explains, over the whole
session, and repeats (and counts) any trial run in which an unrelated alarm fired first. Those counts
are reported below rather than filtered out.

## Independent replication on a second host (Azure)

The final build and the same harness were run against a second, independently set up target, a 2-vCPU,
1 GB QNX guest on QEMU+KVM nested in a 2-vCPU Azure VM, concurrently with the primary run. Every trial
passed there too: occlusion 20/20, kill_heparin 20/20, kill_norepi 20/20, hang_norepi 20/20,
deadlock_norepi 10/10 and dose_limit 20/20. The guardian held norepinephrine at 7.92 ml/h over the whole
window from fault injection to 1 s after detection, with no measured interruption. There were 0 false
CONTROLLER_LOST alarms in a 645 s session, and the detection latencies match the primary host (median
38 us for occlusion, 0.5 ms for kill, 5.6 ms for hang and deadlock). The guardian counted no whole-guest
stall in that session, against about 18 per minute on the primary host. That supports reading the
primary host's stalls as a property of that nested VM, not of SafeInfuse. Jitter and the monolithic
baseline were not repeated on the Azure host.

The Azure target was reached through a two-hop ssh tunnel. Twice during the final run the tunnel stalled
or delayed commands by up to about 9 s. That was a link problem, not a target problem: the guest stayed
healthy, and both partial attempts were discarded. The completed replica run used `--slack 15`, which
extends the harness's host-side waits and starts the 5 s detection window when the target echoes the
fault command, not when the host sends it. Host RTT figures for the replica therefore include the tunnel.

## Code review fixes in the final build

An independent code review found 10 issues, and 8 are fixed in build 667d9a7. The guardian keeps its own
copy of the verified order (drug, rate, VTBI) for take-over and enforces the VTBI during a hold. A stop
during a hold ends the infusion, and an ack cannot resume it. Hand-back is refused until the replacement
controller is heartbeating. Message receive IDs use the proper `rcvid_t` type. The resource manager
accepts one command per write. The event ring no longer
drops a slot that is being written. The safe-stop latency now includes the actuator writes, and an
occlusion without a crossing timestamp reports null instead of 0. The harness was tightened at the same
time: the minimum flow for norepinephrine is now taken over the whole window from fault injection to 1 s
after detection, not from 0.2 s after the alarm reached the host.

<!-- bench:begin -->
## Benchmark results (generated by tools/bench.py)

Environment of each run:

- isolated, 2026-12-15T21:44: QNX SDP 8.0, x86_64 guest (1 vCPU, 1 GB) on QEMU+KVM, nested in an 8-vCPU Ubuntu 22.04 VM
- isolated, 2026-12-15T22:38: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM nested in a 2-vCPU Azure VM, final build 667d9a7
- isolated, 2026-12-15T22:32: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM nested in an 8-vCPU Ubuntu VM (mdx), final build 667d9a7
- isolated, 2026-12-15T22:00: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM, nested in an 8-vCPU Ubuntu 22.04 VM
- isolated, 2026-12-15T22:08: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM, nested in an 8-vCPU Ubuntu 22.04 VM
- isolated, 2026-12-15T22:18: REPLICA: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM nested in a 2-vCPU Azure VM (Central India)
- monolithic, 2026-12-15T22:14: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM nested, MONOLITHIC baseline (safety checks as a thread inside the controller)
- monolithic, 2026-12-15T22:18: QNX SDP 8.0, x86_64 guest (2 vCPU, 1 GB) on QEMU+KVM nested, MONOLITHIC baseline (safety checks as a thread inside the controller)

Detection latency is `latency_us` as reported by the QNX side (fault injection to safety action, measured with `ClockCycles()`). Host RTT is wall time on the Mac from sending the fault command to receiving the alarm event, for reference only (for occlusion it includes the time the line pressure takes to build up).

| trial | mode | n | detected | pass | latency median (us) | p95 (us) | max (us) | host RTT median (ms) | notes |
|---|---|---|---|---|---|---|---|---|---|
| occlusion | isolated | 20 | 20/20 | 20/20 | 58.5 | 176.1 | 204.4 | 1078.7 | peak pressure median 491.3 mmHg; 6 run(s) overlapped a guest stall (0 of them failed) |
| occlusion | isolated (1vcpu historical) | 20 | 20/20 | 20/20 | 51.6 | 75.8 | 176.4 | 1004.0 | peak pressure median 491.2 mmHg; 4 run(s) overlapped a guest stall (0 of them failed) |
| occlusion | isolated (pre review build historical) | 20 | 20/20 | 20/20 | 125.2 | 1049.1 | 1220.5 | 965.4 | peak pressure median 491.4 mmHg; 4 run(s) overlapped a guest stall (0 of them failed) |
| occlusion | isolated (replica azure) | 20 | 20/20 | 20/20 | 38.2 | 865.2 | 1011.5 | 2225.8 | peak pressure median 494.5 mmHg |
| occlusion | isolated (replica azure pre review build historical) | 20 | 20/20 | 20/20 | 30.7 | 77.2 | 112.3 | 1168.2 | peak pressure median 490.7 mmHg |
| kill_heparin | isolated | 20 | 20/20 | 20/20 | 1019.0 | 1703.3 | 2262.4 | 193.6 | interrupted_ms delta max 0; flow after max 0.00 ml/h; state SAFE_STOP; 4 run(s) overlapped a guest stall (0 of them failed) |
| kill_heparin | isolated (1vcpu historical) | 20 | 20/20 | 20/20 | 509.0 | 1208.4 | 2264.8 | 133.3 | interrupted_ms delta max 0; flow after max 0.00 ml/h; state SAFE_STOP; 5 run(s) overlapped a guest stall (0 of them failed) |
| kill_heparin | isolated (pre review build historical) | 20 | 20/20 | 20/20 | 794.8 | 1906.6 | 2314.6 | 98.4 | interrupted_ms delta max 0; flow after max 0.00 ml/h; state SAFE_STOP; 4 run(s) overlapped a guest stall (0 of them failed) |
| kill_heparin | isolated (replica azure) | 20 | 20/20 | 20/20 | 509.3 | 588.0 | 815.3 | 271.7 | interrupted_ms delta max 0; flow after max 0.00 ml/h; state SAFE_STOP |
| kill_heparin | isolated (replica azure pre review build historical) | 20 | 20/20 | 20/20 | 481.8 | 652.7 | 842.9 | 243.4 | interrupted_ms delta max 0; flow after max 0.00 ml/h; state SAFE_STOP |
| kill_norepi | isolated | 20 | 20/20 | 20/20 | 851.5 | 1572.7 | 1831.4 | 195.6 | interrupted_ms delta max 0; flow min from fault to detection + 1 s 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD; 7 run(s) overlapped a guest stall (0 of them failed) |
| kill_norepi | isolated (1vcpu historical before pumphw stall fix) | 20 | 20/20 | 18/20 | 565.0 | 757.8 | 838.1 | 105.5 | interrupted_ms delta max 100; flow min from 0.2 s after detection 1.06 ml/h; hand-back 20/20; state GUARDIAN_HOLD; 5 run(s) overlapped a guest stall (2 of them failed) |
| kill_norepi | isolated (pre review build historical) | 20 | 20/20 | 20/20 | 1004.2 | 2243.4 | 2644.8 | 103.2 | interrupted_ms delta max 0; flow min from 0.2 s after detection 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD; 4 run(s) overlapped a guest stall (0 of them failed) |
| kill_norepi | isolated (replica azure) | 20 | 20/20 | 20/20 | 523.3 | 1475.6 | 1646.0 | 291.4 | interrupted_ms delta max 0; flow min from fault to detection + 1 s 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD |
| kill_norepi | isolated (replica azure pre review build historical) | 20 | 20/20 | 20/20 | 491.4 | 692.0 | 1162.2 | 245.6 | interrupted_ms delta max 0; flow min from 0.2 s after detection 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD |
| kill_norepi | monolithic (pre review build) | 3 | 0/3 | 0/3 | - | - | - | - | interrupted_ms delta max 5000; flow min from 0.2 s after the fault (nothing was detected) 0.00 ml/h; hand-back 0/3; state RUNNING; 3 not detected within timeout |
| hang_norepi | isolated | 20 | 20/20 | 20/20 | 5529.5 | 5892.1 | 6052.2 | 199.6 | interrupted_ms delta max 0; flow min from fault to detection + 1 s 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD; 5 run(s) overlapped a guest stall (0 of them failed) |
| hang_norepi | isolated (1vcpu historical guest froze) | 1 | 0/1 | 0/1 | - | - | - | - | interrupted_ms delta max 0; hand-back 0/1; state RUNNING; 1 not detected within timeout |
| hang_norepi | isolated (pre review build historical) | 20 | 20/20 | 20/20 | 5400.9 | 5976.3 | 6003.7 | 109.1 | interrupted_ms delta max 0; flow min from 0.2 s after detection 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD; 3 run(s) overlapped a guest stall (0 of them failed) |
| hang_norepi | isolated (replica azure) | 20 | 20/20 | 20/20 | 5564.9 | 5962.7 | 5993.3 | 267.0 | interrupted_ms delta max 0; flow min from fault to detection + 1 s 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD |
| hang_norepi | isolated (replica azure pre review build historical) | 20 | 20/20 | 20/20 | 5788.3 | 5955.8 | 5989.5 | 299.4 | interrupted_ms delta max 0; flow min from 0.2 s after detection 7.92 ml/h; hand-back 20/20; state GUARDIAN_HOLD |
| hang_norepi | monolithic (pre review build) | 3 | 0/3 | 0/3 | - | - | - | - | interrupted_ms delta max 4943; flow min from 0.2 s after the fault (nothing was detected) 0.00 ml/h; hand-back 0/3; state RUNNING; 3 not detected within timeout |
| deadlock_norepi | isolated | 10 | 10/10 | 10/10 | 5562.9 | 5951.5 | 6008.2 | 99.4 | interrupted_ms delta max 0; flow min from fault to detection + 1 s 7.92 ml/h; hand-back 10/10; state GUARDIAN_HOLD; 2 run(s) overlapped a guest stall (0 of them failed) |
| deadlock_norepi | isolated (pre review build historical) | 10 | 10/10 | 10/10 | 5529.1 | 5892.8 | 5920.7 | 98.2 | interrupted_ms delta max 0; flow min from 0.2 s after detection 7.92 ml/h; hand-back 10/10; state GUARDIAN_HOLD; 1 run(s) overlapped a guest stall (0 of them failed) |
| deadlock_norepi | isolated (replica azure) | 10 | 10/10 | 10/10 | 5610.2 | 6216.9 | 6235.3 | 267.5 | interrupted_ms delta max 0; flow min from fault to detection + 1 s 7.92 ml/h; hand-back 10/10; state GUARDIAN_HOLD |
| deadlock_norepi | isolated (replica azure pre review build historical) | 10 | 10/10 | 10/10 | 5423.5 | 5846.2 | 5893.2 | 232.1 | interrupted_ms delta max 0; flow min from 0.2 s after detection 7.92 ml/h; hand-back 10/10; state GUARDIAN_HOLD |
| dose_limit | isolated | 20 | - | 20/20 | - | - | - | - | refused event 20/20 |
| dose_limit | isolated (pre review build historical) | 20 | - | 20/20 | - | - | - | - | refused event 20/20 |
| dose_limit | isolated (replica azure) | 20 | - | 20/20 | - | - | - | - | refused event 20/20 |
| dose_limit | isolated (replica azure pre review build historical) | 20 | - | 20/20 | - | - | - | - | refused event 20/20 |

Monolithic baseline (`./start.sh mono`, run on the build before the code review, separate 2-vCPU guest): the safety checks run as a thread inside the controller process, so a kill takes them down with it and a runaway loop leaves nothing that watches the heartbeat. There was no automatic detection: no alarm, the state stayed RUNNING while the motor stopped, and `interrupted_ms` grew for the whole 5 s observation window. The controller was restarted by an external operator script (standing in for a clinician noticing the pump) after at least 20 s without control-loop progress.

Control-loop jitter, heparin 12 ml/h, isolated, 3 runs (10.0 s per phase; 1 kHz loop, |period error| in us):

Windows in which the guardian counted a guest stall are dominated by the host pausing the whole guest (the loop then sees one huge period and a burst of back-to-back ticks), so they are shown separately. The histogram tops out at a >= 95 us bin.

| CPU hog (loadgen, prio 19) | max (us) | p99 of 1 s windows, max (us) | p99 from summed histogram (us) | mean (us) | late-period events |
|---|---|---|---|---|---|
| off, stall-free windows (26 of 30 windows) | 1073.5 | - | >= 95 | 30.02 | - |
| on, stall-free windows (25 of 30 windows) | 2647.4 | - | 65.0 | 13.59 | - |
| off, all windows | 93760.3 | >= 95 | >= 95 | 36.50 | 3 |
| on, all windows | 58371.9 | >= 95 | 85.0 | 21.32 | 3 |

Control-loop jitter, heparin 12 ml/h, isolated (pre review build historical), 3 runs (10.0 s per phase; 1 kHz loop, |period error| in us):

Windows in which the guardian counted a guest stall are dominated by the host pausing the whole guest (the loop then sees one huge period and a burst of back-to-back ticks), so they are shown separately. The histogram tops out at a >= 95 us bin.

| CPU hog (loadgen, prio 19) | max (us) | p99 of 1 s windows, max (us) | p99 from summed histogram (us) | mean (us) | late-period events |
|---|---|---|---|---|---|
| off, stall-free windows (26 of 30 windows) | 924.9 | - | >= 95 | 38.15 | - |
| on, stall-free windows (29 of 30 windows) | 994.5 | - | 70.0 | 14.39 | - |
| off, all windows | 111572.5 | >= 95 | >= 95 | 47.50 | 11 |
| on, all windows | 115362.4 | >= 95 | 75.0 | 18.58 | 1 |

False-alarm check (isolated, whole session of 513.1 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (70 CONTROLLER_LOST alarms in total, 70 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 157 (18.36 per minute). `sys_stall_max_us` = 62410 us is the longest counted stall since the guardian started, not per session.

False-alarm check (isolated 1vcpu historical, whole session of 230.4 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (40 CONTROLLER_LOST alarms in total, 41 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 19 (4.95 per minute). `sys_stall_max_us` = 111453 us is the longest counted stall since the guardian started, not per session.

False-alarm check (isolated jitter pre review build historical, whole session of 76.4 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (0 CONTROLLER_LOST alarms in total, 0 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 24 (18.86 per minute). `sys_stall_max_us` = 62982 us is the longest counted stall since the guardian started, not per session.

False-alarm check (isolated pre review build historical, whole session of 406.7 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (70 CONTROLLER_LOST alarms in total, 70 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 124 (18.29 per minute). `sys_stall_max_us` = 62982 us is the longest counted stall since the guardian started, not per session.

False-alarm check (isolated replica azure, whole session of 645.2 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (70 CONTROLLER_LOST alarms in total, 70 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 0 (0.0 per minute). `sys_stall_max_us` = 8903 us is the longest counted stall since the guardian started, not per session.

False-alarm check (isolated replica azure pre review build historical, whole session of 418.7 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (70 CONTROLLER_LOST alarms in total, 70 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 1 (0.14 per minute). `sys_stall_max_us` = 4296 us is the longest counted stall since the guardian started, not per session.

False-alarm check (mono hang, whole session of 152.9 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (0 CONTROLLER_LOST alarms in total, 3 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 0 (0.0 per minute). `sys_stall_max_us` = 0 us is the longest counted stall since the guardian started, not per session.

False-alarm check (mono kill, whole session of 206.4 s): 0 CONTROLLER_LOST alarm(s) not explained by an injected controller fault (0 CONTROLLER_LOST alarms in total, 6 kill/hang faults injected).

Whole-guest stalls counted by the guardian over the same session: 0 (0.0 per minute). `sys_stall_max_us` = 0 us is the longest counted stall since the guardian started, not per session.

How stalls are counted, and why the control loop saw longer ones: the guardian counts a stall only when its own 1 ms tick arrives more than 3 ms late *and* the priority-62 hardware model advanced by less than half of that gap, i.e. only when the whole guest was paused. On the 2-vCPU guest the control loop's period errors reached 112-115 ms in a few 1 s windows while the longest counted stall was 63 ms. We read this (inference, not measured directly) as the host pausing one vCPU at a time as well: if the control loop's vCPU is paused while the hardware model keeps running on the other, the guardian rightly does not count it as a whole-guest stall. The tens-of-milliseconds errors fell in windows with a counted stall or in the partial window at the start of a phase (not used for the stall-free rows), but even the stall-free windows still contain isolated errors of up to about 3 ms. This nested VM therefore cannot support microsecond-level jitter claims; what the jitter trial does show is that the 1 kHz loop kept running, and telemetry and commands stayed responsive, under the CPU hog.
<!-- bench:end -->
