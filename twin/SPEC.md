# TwinPump: peer failover of two infusion pumps on QNX 8.0 (spec v1, 2026-12-16 00:05)

## Roles
- Pump A, Pump B: two QNX 8.0 guests (mdx host: VM `qnxvm` = A, VM `qnxvm2` = B). Each runs the existing SafeInfuse stack (pumphw, guardian, infusiond, telemd) plus a NEW process `twinlink`.
- Arbiter C ("line + interlock"): Python 3 on the mdx Linux host (outside both pumps). It models the physical IV line (shared downstream) and an independent drive interlock: only the holder of a valid delivery LEASE can move fluid. When a lease expires, C cuts that pump's drive (fencing) and records the cut time; only after the cut is in effect may C grant a new lease (to the other pump). C makes no therapy decisions; it is the "hardware" interlock.

## Transport
UDP. C listens on 0.0.0.0:9500 on the mdx host. Guests reach the host at 10.0.2.2 (QEMU user networking). C replies to the source address/port of each datagram.
Text lines, one message per datagram, ASCII, space-separated key=value, first token is the type.

### pump -> C (every 2 ms from twinlink)
`HB id=A epoch=<u32> seq=<u64> role=<ACTIVE|STANDBY|FENCED> cmd=<ml_h float> prog=<u64> drug=<name> rate=<ml_h> vtbi=<ml>`
- `prog` = controller cycle counter (st->cycles); the lease is only renewed if prog advanced since the previous HB from that pump (a live network thread with a dead controller must NOT keep the lease).
- `cmd` = motor command the pump currently wants (0 when not delivering).
### pump -> C (standby asks to take over)
`REQ id=B epoch=<new epoch = owner_epoch+1>`
### C -> pump (reply to every HB/REQ)
`ST owner=<A|B|none> epoch=<u32> you=<OWNER|STANDBY|FENCED> lease_left_ms=<float> owner_expired=<0|1> line_flow=<ml_h> order=<drug>:<rate>:<vtbi>`

## Lease rules (C)
- LEASE_MS = 250 (v1 used 50; raised because the test host pauses whole guests for ~60-110 ms).  Owner's lease is renewed by an HB with matching epoch AND advanced prog.
- On expiry: C immediately sets cut[owner]=1 (drive interlock opens, that pump's motor contributes 0 to the line from that instant), records t_cut, marks owner_expired=1.
- Grant: on REQ from the other pump with epoch = owner_epoch+1 AND cut[old owner]=1 -> owner=new, epoch++, record t_grant. New owner's motor contributes once it sends HB with role=ACTIVE and cmd>0.
- Stale: any HB with epoch < current epoch -> reply you=FENCED; its cmd is ignored forever (cut stays). A fenced pump must stop its motor locally and become STANDBY with the new epoch.
- Initial: first ACTIVE HB with epoch=1 when owner=none gets the lease.

## Line model (C, 1 kHz loop)
- flow = sum over pumps p with (p == owner and not cut[p] and lease valid) of first-order lag(cmd_p, tau=50 ms). ANY non-owner or cut pump contributes 0 (interlock) EXCEPT in the `--no-interlock` mode (baseline: no C fencing, each pump's cmd counts while it believes it is ACTIVE) used to demonstrate split-brain double delivery.
- Metrics per fault episode: t_fault (set by injector), t_detect (lease expiry), t_cut, t_grant, t_flow_restored (flow back >= 90% of order rate), no_delivery_ms (flow < 50% of rate), overdelivery_ms (flow > 150% of rate), dual_active_ms (both pumps' cmd counted), stale_rejected (count).
- C exposes JSON telemetry on TCP 0.0.0.0:9600 (one client, newline JSON at 20 Hz: owner, epoch, lease_left, cut flags, per-pump role/cmd/last_hb_age_ms, line_flow, current episode metrics) and accepts control lines on the same socket: `fault partition A` / `fault heal` (C drops HBs from A / resumes), `mode interlock|nointerlock`, `episode start <label>`, `episode end`.

## twinlink (QNX, per pump, priority 55: above control 50, below guardian 60)
- Config: `twinlink <id A|B> <initial role ACTIVE|STANDBY>`.
- Every 2 ms (timer pulse): send HB with st->cycles as prog, cmd = hw->motor_cmd_ml_h if role ACTIVE else 0.
- On reply: if you=FENCED -> role=STANDBY, locally force motor 0 (hw->motor_cmd_ml_h=0, hw->clamp_closed=1), adopt new epoch. If role STANDBY and owner_expired=1 -> send REQ with epoch+1; on you=OWNER -> role=ACTIVE and start the infusion locally with the order from C (`order=` field) by writing `start <drug> <rate> <vtbi>` to /dev/infusion.
- If no reply from C for 150 ms while ACTIVE (must stay below LEASE_MS; own guest pauses >20 ms are discounted) -> the pump can't confirm it holds the lease: stop locally (fail-silent).
- In twin mode the local guardian's FAIL_HOLD takeover is disabled for the twin pair (the peer is the fail-operational path); guardian still safe-stops on hardware faults.

## Faults to inject (bench)
1. kill -9 A's controller (infusiond) -> prog stops -> lease expires -> B takes over.
2. Freeze VM A (QEMU monitor `stop`), later `cont` -> A wakes with stale epoch -> must be FENCED, no double delivery.
3. Partition A from C (`fault partition A`) -> A must stop itself within 100 ms (no reply), B takes over; then heal.
4. Network partition A<->C with --no-interlock baseline -> shows dual delivery (split brain) to motivate the lease.
5. Controller hang with network alive (fault hang_ctrl on A) -> prog stalls -> lease expires.
