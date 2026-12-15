#!/usr/bin/env python3
"""Mock of one QNX twin pump for testing the UI/bench without VMs (stdlib only).

Speaks BOTH sides like the real guest:
  - twinlink UDP to arbiter C (HB every 2 ms, REQ, ST handling, fail-silent 100 ms)
  - telemd TCP (newline JSON telemetry 20 Hz + events; commands start/stop/fault ...)

Layer 1 (in-box guardian): `fault kill_ctrl` / `fault hang_ctrl` kill the controller,
the local guardian keeps the motor at the set rate and keeps prog advancing, so the
lease is kept (no failover); the controller is restarted after --restart-ms.
Whole-box faults are done from outside the process, like a VM:
  freeze = kill -STOP <pid>, resume = kill -CONT <pid>, power loss = kill -9 <pid>.
The pid is written to --pidfile.

Usage: mock_twin_pump.py --id A --role ACTIVE --telemd-port 7001 [--arb 127.0.0.1:9500]
"""
import argparse
import json
import os
import select
import socket
import threading
import time

PERIOD = 0.002
NOREPLY_S = 0.100


def now_ms():
    return int(time.monotonic() * 1000)


class Pump:
    def __init__(self, a):
        self.a = a
        self.id = a.id
        self.role = a.role
        self.epoch = 1 if a.role == "ACTIVE" else 0
        self.owner = "none"
        self.lease_left = 0.0
        self.drug, self.rate, self.vtbi = "", 0.0, 0.0
        self.state = "IDLE"
        self.motor = 0.0
        self.flow = 0.0
        self.volume = 0.0
        self.cycles = 0
        self.ctrl_alive = True
        self.ctrl_pid = 1000 + (0 if a.id == "A" else 500)
        self.ctrl_restarts = 0
        self.ctrl_dead_t = None
        self.seq = 0
        self.last_reply = time.monotonic()
        self.lock = threading.Lock()
        self.events = []
        self.ev_seq = 0
        self.arb = (a.arb.split(":")[0], int(a.arb.split(":")[1]))
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setblocking(False)
        if a.role == "ACTIVE" and a.autostart:
            self.start_infusion(a.drug, a.rate, a.vtbi)

    def ev(self, source, level, text):
        with self.lock:
            self.ev_seq += 1
            self.events.append({"type": "event", "seq": self.ev_seq, "t_ms": now_ms(),
                                "source": source, "level": level, "text": text,
                                "latency_us": None})
            self.events = self.events[-200:]

    def start_infusion(self, drug, rate, vtbi):
        self.drug, self.rate, self.vtbi = drug, float(rate), float(vtbi)
        self.state = "RUNNING"
        self.volume = 0.0
        self.ev("infusiond", "info", f"start {drug} {rate} ml/h vtbi {vtbi} ml")

    def stop_infusion(self, why):
        if self.state != "IDLE":
            self.ev("infusiond", "info", f"stopped ({why})")
        self.state = "IDLE"
        self.motor = 0.0

    # ---- controller + guardian (1 kHz) ----
    def control_loop(self):
        nxt = time.monotonic()
        while True:
            nxt += 0.001
            dt = nxt - time.monotonic()
            if dt > 0:
                time.sleep(dt)
            else:
                nxt = time.monotonic()
            with self.lock:
                if not self.ctrl_alive:
                    # guardian holds the last rate (FAIL_HOLD), advances prog, restarts ctrl
                    self.cycles += 1
                    if time.monotonic() - self.ctrl_dead_t > self.a.restart_ms / 1000:
                        self.ctrl_alive = True
                        self.ctrl_restarts += 1
                        self.ctrl_pid += 1
                        restarted = True
                    else:
                        restarted = False
                else:
                    self.cycles += 1
                    restarted = False
                if self.role == "ACTIVE" and self.state == "RUNNING":
                    self.motor = self.rate
                elif self.role != "ACTIVE":
                    self.motor = 0.0
                    if self.state == "RUNNING":
                        self.state = "IDLE"
                self.flow += (self.motor - self.flow) * (0.001 / 0.05)
                self.volume += self.flow / 3600.0 / 1000.0
            if restarted:
                self.ev("guardian", "info", f"controller restarted (pid {self.ctrl_pid}); rate held meanwhile")

    def fault(self, what):
        with self.lock:
            if what in ("kill_ctrl", "hang_ctrl") and self.ctrl_alive:
                self.ctrl_alive = False
                self.ctrl_dead_t = time.monotonic()
                msg = f"fault injected: {'kill -9' if what == 'kill_ctrl' else 'runaway loop in'} controller pid {self.ctrl_pid}"
            else:
                msg = f"fault {what} ignored"
        self.ev("telemd", "info", msg)
        if what in ("kill_ctrl", "hang_ctrl"):
            self.ev("guardian", "alarm", "controller lost: guardian holds rate (in-box layer 1)")

    # ---- twinlink (2 ms) ----
    def twinlink_loop(self):
        nxt = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= nxt:
                nxt = max(nxt + PERIOD, now)
                with self.lock:
                    self.seq += 1
                    cmd = self.motor if self.role == "ACTIVE" else 0.0
                    hb = (f"HB id={self.id} epoch={self.epoch} seq={self.seq} role={self.role} "
                          f"cmd={cmd:.3f} prog={self.cycles} drug={self.drug or 'none'} "
                          f"rate={self.rate:g} vtbi={self.vtbi:g}")
                    failsilent = self.role == "ACTIVE" and now - self.last_reply > NOREPLY_S
                    if failsilent:
                        self.role = "STANDBY"
                        self.motor = 0.0
                        self.state = "IDLE"
                try:
                    self.udp.sendto(hb.encode(), self.arb)
                except OSError:
                    pass
                if failsilent:
                    self.ev("twinlink", "alarm", "no reply from arbiter for 100 ms: stopped motor (fail-silent)")
            r, _, _ = select.select([self.udp], [], [], max(0.0, nxt - time.monotonic()))
            if r:
                for _ in range(64):
                    try:
                        data = self.udp.recv(2048)
                    except (BlockingIOError, OSError):
                        break
                    tok = data.decode("ascii", "replace").split()
                    if tok and tok[0] == "ST":
                        self.on_st(dict(t.split("=", 1) for t in tok[1:] if "=" in t))

    def on_st(self, d):
        evs = []
        with self.lock:
            self.last_reply = time.monotonic()
            self.owner = d.get("owner", "none")
            try:
                self.lease_left = float(d.get("lease_left_ms", 0))
                ep = int(d.get("epoch", self.epoch))
            except ValueError:
                ep = self.epoch
            you = d.get("you")
            if you == "FENCED":
                if self.role != "STANDBY" or self.motor:
                    evs.append(("twinlink", "alarm", f"FENCED by arbiter (stale epoch {self.epoch} < {ep}): motor 0, now STANDBY"))
                self.role = "STANDBY"
                self.motor = 0.0
                self.state = "IDLE"
                self.epoch = ep
            elif self.role == "STANDBY":
                self.epoch = ep
                if you == "OWNER":
                    o = d.get("order", "none:0:0").split(":")
                    self.role = "ACTIVE"
                    evs.append(("twinlink", "info", f"lease granted (epoch {ep}): taking over order {d.get('order')}"))
                    try:
                        if len(o) == 3 and float(o[1]) > 0:
                            self.drug, self.rate, self.vtbi = o[0], float(o[1]), float(o[2])
                            self.state = "RUNNING"
                    except ValueError:
                        pass
                elif d.get("owner_expired") == "1" and self.owner not in (self.id, "none"):
                    try:
                        self.udp.sendto(f"REQ id={self.id} epoch={ep + 1}".encode(), self.arb)
                    except OSError:
                        pass
            elif self.role == "ACTIVE" and you == "STANDBY" and self.owner not in (self.id, "none"):
                pass
        for e in evs:
            self.ev(*e)

    # ---- telemd ----
    def telem(self):
        with self.lock:
            return {"type": "telemetry", "t_ms": now_ms(), "state": self.state, "alarm": "none",
                    "drug": self.drug, "rate_set_ml_h": self.rate, "flow_ml_h": round(self.flow, 3),
                    "pressure_mmHg": 40.0, "volume_ml": round(self.volume, 4), "vtbi_ml": self.vtbi,
                    "clamp_closed": self.motor == 0, "ctrl_pid": self.ctrl_pid if self.ctrl_alive else -1,
                    "ctrl_alive": self.ctrl_alive, "ctrl_restarts": self.ctrl_restarts,
                    "loop_hz": 1000, "cycles": self.cycles, "motor_cmd_ml_h": self.motor,
                    "twin_role": self.role, "twin_epoch": self.epoch, "twin_owner": self.owner,
                    "twin_lease_left_ms": round(self.lease_left, 1),
                    "twin_reply_age_ms": round((time.monotonic() - self.last_reply) * 1000, 1)}

    def handle_cmd(self, line):
        tok = line.split()
        if not tok:
            return
        if tok[0] == "start" and len(tok) >= 4:
            with self.lock:
                if self.role != "ACTIVE":
                    pass
                self.start_infusion(tok[1], tok[2], tok[3])
        elif tok[0] == "stop":
            with self.lock:
                self.stop_infusion("operator")
        elif tok[0] == "fault" and len(tok) > 1:
            self.fault(tok[1])

    def serve(self, c):
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self.lock:
            seen = self.ev_seq
        buf = b""
        last = 0
        try:
            while True:
                r, _, _ = select.select([c], [], [], 0.05)
                if r:
                    d = c.recv(4096)
                    if not d:
                        return
                    buf += d
                    while b"\n" in buf:
                        l, buf = buf.split(b"\n", 1)
                        self.handle_cmd(l.decode(errors="replace").strip())
                with self.lock:
                    new = [e for e in self.events if e["seq"] > seen]
                    seen = self.ev_seq
                out = "".join(json.dumps(e) + "\n" for e in new)
                if time.monotonic() - last >= 0.05:
                    last = time.monotonic()
                    out += json.dumps(self.telem()) + "\n"
                if out:
                    c.sendall(out.encode())
        except OSError:
            pass
        finally:
            c.close()

    def telemd_loop(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.a.telemd_port))
        s.listen(4)
        while True:
            c, _ = s.accept()
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", required=True, choices=["A", "B"])
    ap.add_argument("--role", default="STANDBY", choices=["ACTIVE", "STANDBY"])
    ap.add_argument("--telemd-port", type=int, required=True)
    ap.add_argument("--arb", default="127.0.0.1:9500")
    ap.add_argument("--restart-ms", type=float, default=500)
    ap.add_argument("--autostart", action="store_true", help="ACTIVE pump starts infusing at boot")
    ap.add_argument("--drug", default="norepinephrine")
    ap.add_argument("--rate", type=float, default=8.0)
    ap.add_argument("--vtbi", type=float, default=50.0)
    ap.add_argument("--pidfile")
    a = ap.parse_args()
    if a.pidfile:
        with open(a.pidfile, "w") as f:
            f.write(str(os.getpid()))
    p = Pump(a)
    for fn in (p.control_loop, p.twinlink_loop, p.telemd_loop):
        threading.Thread(target=fn, daemon=True).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
