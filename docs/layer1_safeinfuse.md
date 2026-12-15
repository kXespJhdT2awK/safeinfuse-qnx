# SafeInfuse

**Fault-isolated infusion pump control on QNX 8.0, where "safe" depends on the drug.**

When the software in an infusion pump fails, the textbook answer is *stop the pump*. At the bedside that is only half right. Stopping a heparin or insulin infusion that is no longer being monitored is safe. Stopping a norepinephrine infusion is not: it has a half-life of a few minutes, and a patient on vasopressors can lose their blood pressure soon after it stops. A pump whose only safe state is "off" turns a software crash into a hemodynamic emergency.

SafeInfuse splits the pump into isolated QNX processes so that a crash or hang in the controller never takes the safety logic with it. An independent **guardian** process applies a per-drug failure policy: it closes the clamp for drugs where an unmonitored infusion is the hazard (**fail-safe stop**), and takes over delivery at the last verified rate for drugs where an interruption is the hazard (**fail-operational hold**).

## Why QNX

| Requirement | How SafeInfuse meets it on QNX 8.0 |
|---|---|
| A controller bug must not disable the safety monitor | Controller and guardian are separate processes with separate address spaces (microkernel isolation). `kill -9` or a runaway loop in the controller leaves the guardian untouched. |
| Detect a dead controller within milliseconds | The guardian's channel is created by `name_attach()` with disconnect notification; the kernel delivers `_PULSE_CODE_DISCONNECT` the moment the controller's connection disappears. A hung (but alive) controller is caught by a per-cycle heartbeat pulse with a 5 ms timeout. |
| Two independent checks of every order | Orders arrive through a resource manager (`/dev/infusion`) and are checked against the drug library by the controller, then sent with `MsgSend()` to the guardian for an independent second check (`MsgReply()` approves or rejects). |
| Control keeps running under load | Control loop driven by a kernel timer pulse at `SCHED_FIFO` priority 50; guardian at 60. With a CPU hog saturating every core at priority 19, control, telemetry (40) and commands keep working: the resource manager runs at the priority of the client that sends it a message (QNX client-driven priority), so a command from telemd is served at 40, above the hog. |
| Plain, scriptable clinical interface | `echo "start heparin 12 50" > /dev/infusion`, `cat /dev/infusion` - any POSIX client, no special library. |

## Architecture

```
                 +----------------------- QNX 8.0 (QEMU) ------------------------+
                 |                                                               |
  dashboard <--- | telemd (prio 10)  --open/write-->  /dev/infusion             |
  (Mac, TCP)     |   tcp/7000                          |                         |
                 |                                     v                         |
                 |                         infusiond (resmgr prio 20,            |
                 |                          control loop prio 50, 1 kHz)         |
                 |                            |  MsgSend(order) / heartbeat pulse|
                 |                            v                                  |
                 |                         guardian (prio 60)                    |
                 |                          - verifies every order               |
                 |                          - 1 ms watchdog + disconnect pulse   |
                 |                          - kills/restarts the controller      |
                 |                          - fail-safe STOP or fail-op HOLD     |
                 |                            |                                  |
                 |                            v  (direct register access)        |
                 |                         pumphw (prio 62): motor, clamp,       |
                 |                          pressure/flow/air sensors, motor     |
                 |                          driver watchdog (10 ms)              |
                 +---------------------------------------------------------------+
```

`pumphw` stands in for the pump hardware: a 1 kHz physical model of the motor, the pinch clamp, line pressure (with occlusion), free-flow and air-in-line sensors, and a motor-driver watchdog that stops the motor if its command register is not refreshed within 10 ms, as real motor drivers do.

## Drug library and failure policy

| Drug | Soft limit (ml/h) | Hard limit (ml/h) | On controller failure |
|---|---|---|---|
| heparin | 25 | 40 | STOP (clamp closed) |
| insulin | 10 | 15 | STOP |
| norepinephrine | 30 | 60 | CONTINUE at last verified rate |
| propofol | 40 | 60 | CONTINUE |
| saline | 250 | 500 | STOP |

Hardware faults (occlusion, free flow, air) always stop the pump, whatever the drug.

## Results

Measured on QNX SDP 8.0 (x86_64 guest, 2 vCPU, QEMU + KVM nested in a cloud VM) by `tools/bench.py`, which injects faults over the telemetry link and records what the QNX side reports. Latencies are measured on the target with `ClockCycles()` from fault injection to the safety action. Full tables, per-run CSVs and every bug the benchmark found: [`docs/results.md`](docs/results.md).

| Fault | Runs passed | Detection to action, median / p95 / max | Outcome |
|---|---|---|---|
| Occlusion (line pressure > 500 mmHg) | 20/20 | 0.06 / 0.17 / 0.20 ms | clamp closed |
| `kill -9` controller, heparin | 20/20 | 1.02 / 1.67 / 2.26 ms | clamp closed (fail-safe) |
| `kill -9` controller, norepinephrine | 20/20 | 0.85 / 1.56 / 1.83 ms | guardian kept delivering: **flow never below 7.92 ml/h, motor never stopped** |
| Controller runaway loop, norepinephrine | 20/20 | 5.53 / 5.88 / 6.05 ms | guardian kept delivering, flow never below 7.92 ml/h |
| Controller deadlock, norepinephrine | 10/10 | 5.56 / 6.01 / 6.01 ms | guardian kept delivering, flow never below 7.92 ml/h |
| Order above hard limit (heparin 80 ml/h) | 20/20 | - | refused |

**Replicated on a second host** (Azure VM, same build): every trial passed with no false alarms (median kill take-over 0.52 ms, hang 5.57 ms).

Final build `667d9a7`, after an independent code review (see "Review" below). Hang detection is bounded by the 5 ms heartbeat timeout.

**Monolithic baseline, same code.** With `./start.sh mono` the same safety checks run as a thread inside the controller process, the way many devices are built. There, `kill -9` or a runaway loop in the controller was detected in **0/3 and 0/3** runs: no alarm, the pump still reported RUNNING, the motor driver's watchdog had stopped the motor, and delivery stayed interrupted until an external operator script restarted the controller 20 s or more later. With the isolated guardian, the same faults were caught in under 2 ms (kill) and about 5.5 ms (hang), and a norepinephrine infusion never stopped.

70 injected controller faults produced 70 alarms and no false alarms. Hang detection is bounded by the 5 ms heartbeat timeout. On the primary host the nested hypervisor paused the whole guest about 18 times a minute (up to 62 ms); the replica host showed none. The guardian detects these pauses, does not blame the controller for them, and counts them in the results. For the same reason we do not quote microsecond jitter figures from this environment.

## Review

An independent AI code review of `src/` (run in parallel with the benchmarks) reported 10 issues. Fixed before the final measurements: the guardian now takes over with its own verified copy of the order rather than the controller's shared memory; VTBI is enforced during a hold; `stop` during a hold ends the infusion (a later `ack` cannot resume it); control is handed back only to a replacement controller that is already heartbeating; QNX 8 `rcvid_t` receive IDs; one command per write to `/dev/infusion`; no lost events in the telemetry ring; reported latency includes the actuator writes. Known and not yet fixed: the order approval and the controller's commit of that order are two steps, so a hardware alarm raised exactly between them can be overwritten (the hardware lock still holds; a fix is to let the guardian own state transitions).

## Build and run

- QNX version: **QNX SDP 8.0** (QNX Everywhere non-commercial license)
- Target: **QEMU** x86_64 (image built with `mkqnximage`; `qnx/data_files.custom` adds the binaries). We ran it with KVM (`qnx/run-qemu-kvm.sh`); pure emulation (`qnx/run-qemu-tcg.sh`) works functionally but cannot keep a 1 kHz loop.
- Toolchain: `qcc` from SDP 8.0 (`-Vgcc_ntox86_64` / `-Vgcc_ntoaarch64le`)

```sh
source ~/qnx800/qnxsdp-env.sh
make                       # builds build/<arch>/{pumphw,infusiond,guardian,telemd,loadgen}
```

Copy `build/<arch>/*` and `qnx/start.sh` to the target, then on the target:

```sh
./start.sh                 # isolated architecture
echo "start norepinephrine 8 50" > /dev/infusion
cat /dev/infusion
```

Dashboard on the host (Python 3, no dependencies):

```sh
python3 dashboard/bridge.py --qnx-port 7001   # QEMU forwards host 7001 -> target 7000
open http://127.0.0.1:8080
```

## Fault injection

From the dashboard, or by sending lines to tcp/7000: `fault occlusion`, `fault freeflow`, `fault air`, `fault kill_ctrl`, `fault hang_ctrl`, `load on|off`, `fault clear`, `ack`.

`./start.sh mono` runs a monolithic baseline in which the same safety checks run as a thread inside the controller process, for comparison.

## Disclaimer

A research prototype with a simulated pump. Not a medical device and not for clinical use.

## License

Apache License 2.0
