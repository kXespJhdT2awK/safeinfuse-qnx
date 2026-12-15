#!/usr/bin/env python3
"""Synthesize a replay JSONL for scene.html (offline testing / fallback video).

Each line = {"src":"A|B|C", "_t": seconds_from_start, ...original-format json}.
Field names follow arbiter.py telemetry() and mock_twin_pump.py telem().

Timeline (s):  0 normal (A owner) | 8 freeze VM A -> lease expiry, cut A, B takes over
              16 A resumes with stale epoch -> FENCED -> STANDBY
              24 partition B from arbiter -> B fail-silent, cut B, A takes over | 32 heal
              34 mode nointerlock | 36 partition A -> B takes over while A keeps pumping
              (double dose) | 44 heal, mode interlock | 48 end
Usage: python3 make_replay.py [out.jsonl]
"""
import json
import sys

RATE = 100.0
LEASE = 250.0
out = []


def emit(t, src, obj):
    o = {"src": src, "_t": round(t, 3)}
    o.update(obj)
    out.append(o)


class P:
    def __init__(self, pid, role, epoch):
        self.id, self.role, self.epoch = pid, role, epoch
        self.cmd = RATE if role == "ACTIVE" else 0.0
        self.x = self.cmd
        self.prog = 0
        self.last_hb = 0.0
        self.frozen = False


A, B = P("A", "ACTIVE", 1), P("B", "STANDBY", 0)
st = {"owner": "A", "epoch": 1, "deadline": LEASE / 1000, "expired": 0,
      "cut": {"A": 0, "B": 0}, "part": {"A": 0, "B": 0}, "mode": "interlock", "stale": 0}
pumps = {"A": A, "B": B}


def ev(t, name, **kw):
    o = {"type": "event", "t_ms": round(t * 1000, 1), "event": name}
    o.update(kw)
    o["text"] = " ".join([name] + ["%s=%s" % (k, v) for k, v in sorted(kw.items())])
    emit(t, "C", o)


dt = 0.05
t = 0.0
woke_at = None
while t < 48.0:
    # ---- fault script ----
    if abs(t - 8.0) < 1e-6:
        A.frozen = True
        emit(t, "A", {"type": "vm", "action": "freeze", "ok": True, "ms": 120})
    if abs(t - 16.0) < 1e-6:
        A.frozen = False
        woke_at = t
        emit(t, "A", {"type": "vm", "action": "resume", "ok": True, "ms": 110})
    if abs(t - 24.0) < 1e-6:
        st["part"]["B"] = 1
        ev(t, "fault", what="partition", pump="B")
    if abs(t - 32.0) < 1e-6:
        st["part"]["B"] = 0
        ev(t, "fault", what="heal")
    if abs(t - 34.0) < 1e-6:
        st["mode"] = "nointerlock"
        ev(t, "mode", mode="nointerlock")
    if abs(t - 36.0) < 1e-6:
        st["part"]["A"] = 1
        ev(t, "fault", what="partition", pump="A")
    if abs(t - 44.0) < 1e-6:
        st["part"]["A"] = 0
        ev(t, "fault", what="heal")
    if abs(t - 45.0) < 1e-6:
        # back to a clean interlocked state for looping
        st["mode"] = "interlock"
        ev(t, "mode", mode="interlock")
        B.role, B.cmd = "STANDBY", 0.0
        st["owner"], st["cut"] = "A", {"A": 0, "B": 0}
        st["expired"] = 0
        st["deadline"] = t + LEASE / 1000

    # ---- pumps ----
    for p in (A, B):
        if p.frozen:
            continue
        p.prog += 50
        if st["part"][p.id] == 0:
            p.last_hb = t
        q = pumps["B" if p.id == "A" else "A"]
        # fail-silent when partitioned while ACTIVE (interlock mode only)
        if st["part"][p.id] and p.role == "ACTIVE" and st["mode"] == "interlock":
            p.role, p.cmd = "STANDBY", 0.0
            ev(t, "role", pump=p.id, role="STANDBY", epoch=p.epoch)
        # woken stale pump
        if woke_at is not None and p.id == "A":
            if t - woke_at < 0.06:
                p.role = "ACTIVE"
            elif t - woke_at < 1.5:
                if p.role != "FENCED":
                    st["stale"] += 1
                    ev(t, "stale", pump="A", epoch=p.epoch, current=st["epoch"])
                p.role, p.cmd = "FENCED", 0.0
            else:
                p.role, p.cmd, p.epoch = "STANDBY", 0.0, st["epoch"]
                woke_at = None
                ev(t, "role", pump="A", role="STANDBY", epoch=p.epoch)
        if st["owner"] == p.id and st["part"][p.id] == 0 and not st["expired"]:
            st["deadline"] = t + LEASE / 1000
        # standby asks to take over
        if p.role == "STANDBY" and st["expired"] and st["owner"] == q.id and st["part"][p.id] == 0:
            if st["cut"][q.id] or st["mode"] == "nointerlock":
                st["owner"], st["epoch"], st["expired"] = p.id, st["epoch"] + 1, 0
                st["cut"][p.id] = 0
                st["deadline"] = t + LEASE / 1000
                p.role, p.cmd, p.epoch = "ACTIVE", RATE, st["epoch"]
                ev(t, "grant", pump=p.id, epoch=st["epoch"], how="REQ")
                ev(t, "role", pump=p.id, role="ACTIVE", epoch=p.epoch)

    # ---- arbiter lease ----
    if st["owner"] != "none" and not st["expired"] and t > st["deadline"]:
        o = st["owner"]
        st["expired"] = 1
        ev(t, "lease_expired", owner=o, epoch=st["epoch"])
        if st["mode"] == "interlock":
            st["cut"][o] = 1
            ev(t, "cut", pump=o, epoch=st["epoch"])
        else:
            # baseline: no fencing; let the standby REQ through at once
            pass

    flow = 0.0
    n = 0
    for p in (A, B):
        if st["mode"] == "interlock":
            counted = (p.id == st["owner"] and not st["cut"][p.id] and not st["expired"] and p.role == "ACTIVE")
        else:
            counted = p.role == "ACTIVE"
        target = p.cmd if counted else 0.0
        p.x += (target - p.x) * min(1.0, dt / 0.05 * 0.6)
        p.counted = counted
        flow += p.x
        n += counted
    # C telemetry at 20 Hz
    cpumps = {}
    for p in (A, B):
        cpumps[p.id] = {"role": p.role, "cmd": p.cmd, "epoch": p.epoch, "prog": p.prog,
                        "last_hb_age_ms": round((t - p.last_hb) * 1000, 1),
                        "last_seen_age_ms": round((t - p.last_hb) * 1000 if p.frozen else 1.0, 1),
                        "counted": int(p.counted), "flow": round(p.x, 3)}
    emit(t, "C", {"type": "arbiter", "t_ms": round(t * 1000, 1), "owner": st["owner"],
                  "epoch": st["epoch"],
                  "lease_left_ms": 0.0 if st["expired"] else round(max(0, st["deadline"] - t) * 1000, 1),
                  "owner_expired": st["expired"], "mode": st["mode"], "cut": dict(st["cut"]),
                  "partition": dict(st["part"]), "pumps": cpumps, "line_flow": round(flow, 3),
                  "order": {"drug": "heparin", "rate": RATE, "vtbi": 50.0},
                  "stale_total": st["stale"], "episode": None})
    # pump telemetry at 10 Hz
    if int(round(t / dt)) % 2 == 0:
        for p in (A, B):
            if p.frozen:
                continue
            emit(t, p.id, {"type": "telemetry", "t_ms": round(t * 1000), "state": "RUNNING" if p.cmd > 0 else "IDLE",
                           "drug": "heparin", "rate_set_ml_h": RATE, "flow_ml_h": round(p.x, 3),
                           "motor_cmd_ml_h": p.cmd, "twin_role": p.role, "twin_epoch": p.epoch,
                           "twin_owner": st["owner"], "twin_lease_left_ms": 200.0, "cycles": p.prog})
    t = round(t + dt, 3)

path = sys.argv[1] if len(sys.argv) > 1 else "replay_sample.jsonl"
with open(path, "w") as f:
    for o in out:
        f.write(json.dumps(o, separators=(",", ":")) + "\n")
print(path, len(out), "lines")
