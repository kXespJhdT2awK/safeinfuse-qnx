# TwinPump

**Fail-operational infusion on QNX 8.0: when a whole pump fails, a second pump on the same line takes over within a bounded time, and the two can never deliver at once.**

Medical devices treat "stop on software fault" as safe. For some continuous therapies, such as a norepinephrine infusion, the interruption is itself the hazard. We borrow the fail-operational pattern of SAE Level 3 automated driving (keep operating within a bounded, degraded envelope, request takeover, never double-actuate) and apply it to a pair of infusion pumps on QNX 8.0. Layer 1 (SafeInfuse, inside one pump) absorbs controller crashes and hangs with an isolated guardian process. Layer 2 (TwinPump) handles failure of the whole pump: the active pump holds a delivery lease enforced by an independent drive interlock; when the lease expires, the interlock cuts that pump's drive and only then lets the standby pump take over, and a pump that wakes up with a stale epoch is fenced.

## Why QNX

| Requirement | How TwinPump meets it on QNX 8.0 |
|---|---|
| A controller bug must not disable the safety logic (layer 1) | Controller, guardian and `twinlink` are separate processes with separate address spaces. `kill -9` or a runaway loop in the controller leaves them running. |
| Detect a dead or hung controller in milliseconds (layer 1) | `_PULSE_CODE_DISCONNECT` on the guardian's `name_attach()` channel for a crash; a per-cycle heartbeat pulse with a 5 ms timeout for a hang. |
| The lease must prove control is running, not just that a process exists (layer 2) | `twinlink` sends the controller's cycle counter with every heartbeat; the lease is renewed only when it advances. |
| Heartbeats every 2 ms, and they must not starve the control loop | `twinlink` runs on a kernel timer pulse at `SCHED_FIFO` 55: above the control loop (50), below the guardian (60). |
| A pump that takes over must start delivery the same way a clinician would | `twinlink` writes `start <drug> <rate> <vtbi>` to the `/dev/infusion` resource manager, so the order passes the same two independent checks (controller and guardian). |

## Architecture

```
 +---------- Pump A: QNX 8.0 guest ----------+    +---------- Pump B: QNX 8.0 guest ----------+
 | infusiond (50) -- guardian (60) -- pumphw |    | infusiond (50) -- guardian (60) -- pumphw |
 |      |  cycles, motor_cmd                 |    |      |  cycles, motor_cmd                 |
 |   twinlink (55)  role=ACTIVE  epoch=n     |    |   twinlink (55)  role=STANDBY            |
 +------|------------------------------------+    +------|------------------------------------+
        | HB every 2 ms (epoch, prog, cmd)                | HB every 2 ms, REQ epoch=n+1
        | <- ST (owner, epoch, you=OWNER|STANDBY|FENCED)  |
        v                                                 v
 +-----------------------------------------------------------------------------------------+
 | Arbiter C (host, outside both pumps): IV line model + independent drive interlock       |
 |  - lease 250 ms, renewed only by HB with current epoch and advanced prog               |
 |  - on expiry: cut owner's drive FIRST, then grant lease to the other pump (epoch+1)    |
 |  - HB with stale epoch -> FENCED, its command ignored                                  |
 |  - line flow = owner's command only (1 kHz, first-order lag); no therapy decisions     |
 +-----------------------------------------------------------------------------------------+

 Pump side: no reply from C for 150 ms while ACTIVE -> stop locally (fail-silent, 150 < 250).
```

The values come from the test host, where the nested hypervisor paused whole guests for about 60-110 ms; a shorter lease would hand over on every pause.

### Mapping to UN R157 (ALKS)

| R157 | TwinPump |
|---|---|
| Transition demand immediately on a fault (5.4.2.3) | Lease expiry is detected by C; the standby requests takeover at once |
| System keeps operating during the transition (5.4.3) | The standby pump continues delivery of the held order |
| No double actuation | Interlock: cut before grant, single owner, epoch fencing |
| Escalation within 4 s; minimum risk manoeuvre no earlier than 10 s unless severe failure | Not implemented yet: nurse takeover request and degraded-rate fallback are future work |

## Results

Measured on QNX SDP 8.0 (x86_64 guests, QEMU + KVM). Times are taken by C on the line model.

First run (one run): freezing the active pump's whole VM led to lease expiry, cut, and takeover by the other pump. Delivery gap (flow below 50% of the ordered rate) **31.9 ms**; double delivery **0 ms**; on resume, the woken pump's stale command was rejected.

Full benchmark on the real QNX pumps (one build; norepinephrine 8 ml/h; each fault hits whichever pump holds the lease; per-trial rows in `results/twin_bench_real_SUMMARY.md`). Times are measured by C on its own clock from the moment the faulty pump's lease expired. The freeze is sent over SSH to the QEMU monitor, so "from injection" times include about 1 s of transport and are not quoted.

| Fault | Runs | Handover | Lease expiry to grant, median / max | Lease expiry to flow restored, median | Flow below 50 % of order, median | Double delivery | Woken pump fenced |
|---|---|---|---|---|---|---|---|
| Kill the active pump's controller (`kill -9`) | 5 | not needed: layer 1 absorbed it (5/5) | - | - | 0 ms | 0 ms | - |
| Controller hang, network alive | 5 | not needed: layer 1 absorbed it (5/5) | - | - | 0 ms | 0 ms | - |
| Freeze the active pump's whole VM for 3 s, then resume | 10 | 10/10 | 3.0 / 4.1 ms | 83 ms | 33 ms | **0 ms** | 10/10 (stale epoch rejected) |
| Cut the active pump off from C, then heal | 10 | 10/10 | 2.3 / 3.0 ms | 83 ms | 128 ms | **0 ms** | - |
| Baseline: interlock OFF, freeze the active pump | 3 | 3/3 | 2.2 / 2.8 ms | - | 0 ms | **2.85 s median, all 3 runs** | - |
| Baseline: interlock OFF, cut the active pump off | 3 | 3/3 | 3.8 / 4.1 ms | 77 ms | 91 ms | 0 ms (the cut-off pump stopped itself at 150 ms) | - |

The cut-off case shows the ordering rule at work: the isolated pump stops itself after 150 ms without an answer, before its 250 ms lease runs out, so the line is briefly empty (128 ms) but never doubly fed. A frozen pump cannot stop itself: without the interlock its last motor command kept running while the peer took over, and both delivered for about 2.85 s. With the interlock, that never happened in 10 freezes.

Layer 1 results (single pump, from SafeInfuse, 20 runs each unless noted): `kill -9` of the controller during norepinephrine, guardian take-over 0.85 ms median, flow never below 7.92 ml/h; controller hang, 5.53 ms median; monolithic baseline detected the same faults 0/3 and 0/3. Details in `docs/results.md`.

## How to run

```sh
# host: arbiter C (UDP 9500 for pumps, TCP 9600 for telemetry and control)
python3 arbiter/arbiter.py --lease-ms 250 --udp-port 9500 --tcp-port 9600

# each QNX guest (reaches the host at 10.0.2.2): SafeInfuse stack (layer 1) plus twinlink (layer 2)
./start.sh twin A ACTIVE     # on pump A
./start.sh twin B STANDBY    # on pump B
echo "start norepinephrine 8 50" > /dev/infusion   # on the pump that holds the lease

# faults: QEMU monitor `stop` / `cont` on pump A's VM, or control lines to C on tcp/9600:
#   fault partition A | fault heal | mode interlock | mode nointerlock
#   episode start <label> | episode end
python3 ui/twin_bridge.py &   # dashboard on http://127.0.0.1:8090 (pump telemetry on 7001/7002, C on 9600)
python3 ui/twin_bench.py --faults kill_ctrl,hang_ctrl,freeze,partition,freeze_noil,partition_noil
```

`python3 ui/twin_bench.py --help` lists all options (trial counts, freeze length, and the SSH commands used to reach each VM's QEMU monitor). `python3 arbiter/test_arbiter.py` runs the arbiter against two emulated pumps without QNX.

## Limitations

- No real pump hardware. Both pumps and the IV line are simulated; the delivery gap is measured on C's line model, not on fluid.
- C runs as a host process. In a device it would be a small independent controller that physically gates both motor drivers; here it is the single point we trust, and it is not itself redundant.
- Lease (250 ms) and fail-silent (150 ms) are sized for hypervisor pauses on the test host, not for the controller's real timing.
- The takeover request to a nurse, escalation, and a degraded-rate fallback (the human half of the R157 pattern) are not implemented.
- Prior art exists for parts of this: independent safety processors (US5800387, 1996), single-pump fail-operate modes (US11623042), in-device dual-channel failover (US9339604), and two-pump changeover on an empty container (US11383032). Our contribution is separate devices, failover on device failure, a measured time bound, an explicit no-double-delivery interlock and fencing, implemented and measured on QNX 8.0.
- No hazard analysis (ISO 14971) yet. Research prototype; not a medical device and not for clinical use. Nothing here is dosing advice.
