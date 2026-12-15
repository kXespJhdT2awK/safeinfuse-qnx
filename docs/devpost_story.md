# TwinPump - Devpost story (draft)

## Inspiration

I am a final-year medical student. Medical devices usually treat "stop on software fault" as the safe state. For some continuous therapies that is not true: for a patient on a norepinephrine infusion, the interruption is itself the hazard. A study of norepinephrine syringe changeovers found haemodynamic instability in 15% of changeovers (PMC4840124), and that is a planned, attended handover.

Unplanned interruptions do happen. The FDA has classified recalls for pump software faults that can interrupt therapy as Class I, for example the Smiths Medical Medfusion 3500/4000 syringe pumps (2022-23) and the ICU Medical Plum Duo (2025). Few injuries were reported, but the mitigation in the labeling is telling: for life-sustaining infusions, keep a backup pump available. The handover from the failed pump to the backup is manual.

Automated driving has faced the same question. An SAE Level 3 system cannot simply stop in a live lane when it faults. UN Regulation 157 (ALKS) requires it to issue a transition demand immediately on a fault (5.4.2.3), to keep operating during the transition (5.4.3), to escalate within 4 s, and to start a minimum risk manoeuvre no earlier than 10 s unless the failure is severe. The pattern is fail-operational: keep working within a bounded, degraded envelope, ask a human to take over, and never let two controllers actuate at once. IEC 60601-2-24 already allows a pump to "cease delivery or reduce to KVO rate" on over-infusion faults (as summarised in an IEEE presentation; we have not read the standard itself), so a degraded mode is not foreign to infusion devices either.

TwinPump applies that pattern to a pair of infusion pumps on QNX 8.0.

## What it does

TwinPump has two layers.

**Layer 1: inside one pump (SafeInfuse, our earlier work).** The controller and an independent guardian run as separate QNX processes. If the controller crashes, the kernel tells the guardian at once; if it hangs, a missed per-cycle heartbeat gives it away. For drugs where interruption is the hazard, the guardian keeps delivering the last verified rate. Measured take-over: about 1 ms after `kill -9`, about 5.5 ms after a hang. With the same safety checks built as a thread inside the controller (monolithic baseline), the same faults were detected in 0/3 runs.

**Layer 2: across two pumps (new).** Layer 1 cannot help when the whole pump fails: its OS freezes, it loses power, or it is cut off. TwinPump puts a second pump on the same line and lets it take over within a bounded time.

- Only the holder of a delivery **lease** can move fluid. The active pump renews its lease every 2 ms, and only if its controller's cycle counter has advanced, so a pump with a live network thread and a dead controller loses the lease.
- The lease is enforced by an **independent drive interlock** (arbiter C), which also models the IV line. When the lease expires (250 ms), C cuts that pump's drive first and only then grants a new lease, with a new epoch, to the standby pump. The two pumps can never deliver at the same time (no split brain, no double dose).
- A pump that cannot hear C for 150 ms stops itself (fail-silent). 150 ms is shorter than the lease, so a pump cut off from C has already stopped before the other pump can be granted the lease.
- A frozen pump that wakes up still believing it is active carries a stale epoch. C rejects its commands and tells it it is **fenced**; it closes its clamp and rejoins as standby.
- C makes no therapy decisions. It plays the role of the hardware interlock.

## How we built it

Each pump is a QNX 8.0 x86_64 guest on QEMU/KVM running the SafeInfuse stack (`pumphw`, `guardian`, `infusiond`, `telemd`) plus a new process, `twinlink`, at priority 55 (above the control loop at 50, below the guardian at 60). `twinlink` is driven by a 2 ms kernel timer pulse, reads the controller's cycle counter and motor command from shared state, and talks to C over UDP in one-line text messages (`HB`, `REQ`, `ST`). When granted the lease it starts the infusion locally through the same `/dev/infusion` resource manager a clinician would use, with the order held by C. When fenced, it forces the motor command to zero and closes the clamp.

Arbiter C is Python 3 on the host, outside both pumps. It runs a 1 kHz line model (a first-order lag on the owner's command), the lease and epoch rules, and per-episode metrics: time of fault, lease expiry, cut, grant, flow restored, time with no delivery, time with over-delivery, time with both pumps counted, and stale commands rejected. A `--no-interlock` mode removes the fencing to show what split brain looks like.

The timing values come from the test host. The nested hypervisor paused whole guests for about 60-110 ms at a time, so a lease shorter than that would hand over on every pause. We set the lease to 250 ms and the fail-silent timeout to 150 ms, keeping fail-silent below the lease.

Faults injected: `kill -9` of the active controller, a controller hang with the network still alive, freezing the active pump's whole VM (QEMU monitor `stop`, later `cont`), cutting the active pump off from C, and the same partition without the interlock.

## Results

First run on the real system (one run, not yet a benchmark): we froze the whole VM of the active pump. Its lease expired, C cut its drive, and the other pump took over. The modeled line flow was below half the ordered rate for **31.9 ms**; both pumps delivered at the same time for **0 ms**. When we resumed the frozen VM, its first command carried the old epoch and was rejected.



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

In short: 10 of 10 whole-pump freezes and 10 of 10 cut-offs were handed over with no double delivery, while the same freeze without the interlock produced about 2.85 s of double delivery every time; in-box faults never needed the second pump.

## Challenges

**The timing was set by the hypervisor, not by us.** The first lease (50 ms) was shorter than the guest pauses on our nested-KVM host, so a healthy pump lost its lease whenever the hypervisor paused it. We measured the pauses (about 60-110 ms), raised the lease to 250 ms, and kept the fail-silent timeout (150 ms) below it so the ordering argument still holds. On dedicated hardware both could be much shorter.

**Alive is not the same as working.** A network thread can keep sending heartbeats after the controller has died. The lease is renewed only when the controller's cycle counter advances, so the heartbeat proves control is running, not just that the process exists.

**Waking up is the dangerous moment.** A frozen pump does not know it was frozen. When it resumes, it still holds its old role and motor command. Epochs and fencing exist for this case, and the VM-freeze test is the one that exercises it.

**Being honest about prior art.** Independent safety processors in pumps go back at least to an Alaris patent (US5800387, 1996). A single-pump "fail-operate" mode (ICU Medical, US11623042), in-device dual-channel failover (US9339604) and two-pump changeover when a container runs empty (US11383032) are all described. What we add is the combination: separate devices, handover triggered by device failure, a measured time bound, an explicit interlock that forbids double delivery, and fencing of a pump that comes back, implemented and measured on QNX 8.0.

## What's next

Move C from a host process to a small independent microcontroller that actually gates both motor drivers, then run the pumps on dedicated hardware so the lease can shrink to the controller's real timing. Add the human part of the R157 pattern: a takeover request to the nurse with escalation, and a defined degraded rate if no one responds. Do a hazard analysis (ISO 14971) of the lease, fencing and interlock.

_Research prototype. No real pump hardware: both pumps and the line are simulated, on QNX 8.0 guests under QEMU/KVM. Not a medical device and not for clinical use._
