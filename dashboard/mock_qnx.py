#!/usr/bin/env python3
"""Mock of the QNX `telemd` endpoint, for UI development without QEMU.

Listens on 127.0.0.1:7001 (same host port the QEMU forward uses), streams telemetry at 20 Hz and reacts to the same
text commands as the real system:
  start <drug> <rate> <vtbi> | stop | ack | fault occlusion|freeflow|air|kill_ctrl|hang_ctrl|clear
  load on|off

Usage: python3 mock_qnx.py [--port 7001] [--speed 1.0]
  --speed multiplies volume accumulation so VTBI completion can be demoed quickly.
"""
import argparse
import json
import random
import socket
import threading
import time

DRUGS = {  # soft, hard (ml/h), policy on controller failure
    "heparin": (25, 40, "fail_safe_stop"), "insulin": (10, 15, "fail_safe_stop"),
    "norepinephrine": (30, 60, "fail_operational"), "propofol": (40, 60, "fail_operational"),
    "saline": (250, 500, "fail_safe_stop"),
}
OCCL_LIMIT = 500.0
HZ = 20


class Sim:
    def __init__(self, speed):
        self.lock = threading.Lock()
        self.speed = speed
        self.t0 = time.monotonic()
        self.state, self.alarm = "STOPPED", "NONE"
        self.drug, self.rate, self.vtbi = "heparin", 0.0, 50.0
        self.flow, self.pressure, self.volume = 0.0, 18.0, 0.0
        self.clamp = False
        self.pid, self.alive, self.restarts = random.randint(20000, 40000), True, 0
        self.cycles = 0
        self.load = "none"
        self.fault = None          # active injected fault
        self.fault_t = 0.0
        self.restart_at = None
        self.jmax = 0.0
        self.seq = 0
        self.events = []           # pending event lines
        self.window = []           # recent period errors (us)
        self.interrupted_ms = 0    # motor watchdog stops (delivery interruption)
        self.motor_wd = False

    def now_ms(self):
        return int((time.monotonic() - self.t0) * 1000)

    def event(self, source, level, text, latency_us=None):
        self.seq += 1
        e = {"type": "event", "seq": self.seq, "t_ms": self.now_ms(),
             "source": source, "level": level, "text": text}
        if latency_us is not None:
            e["latency_us"] = round(latency_us, 1)
        self.events.append(json.dumps(e))

    def policy(self):
        return DRUGS.get(self.drug, (0, 0, "none"))[2]

    def controller_failure(self, alarm, how, latency_us):
        """Controller died/hung. Policy depends on the running drug."""
        self.alive = False
        self.restart_at = time.monotonic() + 1.0
        if self.state == "RUNNING" and self.policy() == "fail_operational":
            self.state, self.alarm = "GUARDIAN_HOLD", alarm
            self.event("guardian", "alarm",
                       f"{alarm}: controller process {how} -> {self.drug} must not stop: "
                       f"guardian holds {self.rate:.1f} ml/h (took over in {latency_us/1000:.2f} ms)",
                       latency_us)
        elif self.state in ("RUNNING", "GUARDIAN_HOLD"):
            self.safe_stop(alarm, "guardian",
                           f"{alarm}: controller process {how} -> {self.drug} is fail-safe: "
                           f"clamp closed, infusion stopped ({latency_us/1000:.2f} ms)", latency_us)
        else:
            self.event("guardian", "warn", f"Controller process {how} while idle; restarting")

    def safe_stop(self, alarm, source, text, latency_us):
        self.state, self.alarm = "SAFE_STOP", alarm
        self.clamp = True
        self.event(source, "alarm", text, latency_us)
        self.event("pumphw", "info", "Clamp closed, motor de-energised")

    # ---------------- commands ----------------
    def command(self, line):
        p = line.strip().split()
        if not p:
            return
        with self.lock:
            self.event("telemd", "info", f"cmd: {' '.join(p)}")
            c = p[0]
            if c == "start":
                if self.state == "SAFE_STOP":
                    self.event("infusiond", "warn", "Start refused: acknowledge alarm first")
                    return
                try:
                    drug, rate, vtbi = p[1], float(p[2]), float(p[3])
                except (IndexError, ValueError):
                    self.event("infusiond", "warn", "Bad start command")
                    return
                soft, hard, _pol = DRUGS.get(drug, (100, 200, "none"))
                if rate > hard:
                    self.alarm = "DOSE_LIMIT"
                    self.event("infusiond", "alarm",
                               f"Start rejected: {drug} {rate:g} ml/h > hard limit {hard} ml/h")
                    return
                if rate > soft:
                    self.event("infusiond", "warn",
                               f"{drug} {rate:g} ml/h above soft limit {soft} ml/h (override)")
                self.drug, self.rate, self.vtbi = drug, rate, vtbi
                self.volume = 0.0
                self.state, self.alarm, self.clamp = "RUNNING", "NONE", False
                self.event("infusiond", "info",
                           f"Infusion started: {drug} {rate:g} ml/h, VTBI {vtbi:g} ml")
            elif c == "stop":
                if self.state in ("RUNNING", "GUARDIAN_HOLD"):
                    self.state = "STOPPED"
                self.event("infusiond", "info", "Infusion stopped by clinician")
            elif c == "ack":
                if self.state == "GUARDIAN_HOLD":
                    if not self.alive:
                        self.event("guardian", "warn", "Hand-back refused: controller not restarted yet")
                        return
                    self.state, self.alarm, self.fault = "RUNNING", "NONE", None
                    self.event("guardian", "info",
                               f"Clinician ack: control handed back to controller pid {self.pid}")
                elif self.state == "SAFE_STOP" or self.alarm != "NONE":
                    self.state, self.alarm, self.clamp = "STOPPED", "NONE", False
                    self.fault = None
                    self.event("guardian", "info", "Alarm acknowledged by clinician")
            elif c == "load" and len(p) > 1:
                self.load = "hog" if p[1] == "on" else "none"
                self.event("telemd", "warn" if self.load == "hog" else "info",
                           "CPU hog started (8 busy threads, lower priority)"
                           if self.load == "hog" else "CPU hog stopped")
            elif c == "fault" and len(p) > 1:
                f = p[1]
                if f == "clear":
                    self.fault = None
                    self.event("pumphw", "info", "Fault injection cleared")
                    return
                self.fault, self.fault_t = f, time.monotonic()
                self.event("pumphw", "warn", f"Fault injected: {f}")
                if f == "kill_ctrl":
                    self.event("infusiond", "warn", f"Controller pid {self.pid} killed (SIGKILL)")
                    self.controller_failure("CONTROLLER_LOST", "died",
                                            random.uniform(300, 600))
                    self.fault = None

    # ---------------- simulation step ----------------
    def step(self, dt):
        with self.lock:
            t = time.monotonic()
            running = self.state in ("RUNNING", "GUARDIAN_HOLD")
            target = self.rate if running and not self.clamp else 0.0
            # fault dynamics
            if self.fault == "occlusion":
                self.pressure += (260 + random.uniform(-20, 20)) * dt
                target *= max(0.0, 1 - (self.pressure - 50) / 600)
                if self.pressure > OCCL_LIMIT and self.state != "SAFE_STOP":
                    self.safe_stop("OCCLUSION", "guardian",
                                   f"Occlusion detected: {self.pressure:.1f} mmHg > "
                                   f"{OCCL_LIMIT:.0f} limit -> clamp closed",
                                   random.uniform(250, 420))
                    self.fault = "occlusion_held"
            elif self.fault == "freeflow":
                target = max(self.rate, 5) * 4.0
                if self.flow > max(self.rate, 5) * 1.5 and self.state != "SAFE_STOP":
                    self.safe_stop("FREE_FLOW", "guardian",
                                   f"Free flow: {self.flow:.1f} ml/h vs set {self.rate:g} "
                                   "-> clamp closed", random.uniform(300, 600))
                    self.fault = None
            elif self.fault == "air":
                if t - self.fault_t > 0.4 and self.state != "SAFE_STOP":
                    self.safe_stop("AIR_IN_LINE", "guardian",
                                   "Air-in-line: 120 uL bubble at sensor -> clamp closed",
                                   random.uniform(150, 350))
                    self.fault = None
            elif self.fault == "hang_ctrl":
                if t - self.fault_t > 0.05 and self.alive:
                    self.controller_failure("CONTROLLER_LOST",
                                            "hung (missed 5 ms heartbeat deadline)",
                                            random.uniform(5000, 5800))
                    self.fault = None
            if self.clamp:
                target = 0.0
            if not self.alive:
                target = 0.0 if self.clamp else target
            # controller restart
            if self.restart_at and t >= self.restart_at:
                self.restart_at = None
                old = self.pid
                self.pid = random.randint(20000, 40000)
                self.alive = True
                self.restarts += 1
                self.event("guardian", "info",
                           f"Controller restarted: pid {old} -> {self.pid} "
                           f"(restart #{self.restarts})" + {
                               "GUARDIAN_HOLD": "; guardian still delivering, ack to hand back",
                               "SAFE_STOP": "; pump held in SAFE_STOP"}.get(self.state, ""))
            # plant
            self.flow += (target - self.flow) * min(1.0, dt * 3.0)
            self.flow = max(0.0, self.flow + (random.gauss(0, 0.05) if target > 0 else 0))
            if self.fault not in ("occlusion", "occlusion_held"):
                base = 18 + self.flow * 1.6
                self.pressure += (base - self.pressure) * min(1.0, dt * 1.5)
                self.pressure += random.gauss(0, 0.6)
            elif self.fault == "occlusion_held":
                self.pressure += (OCCL_LIMIT + 40 - self.pressure) * dt * 0.3
            if running and self.state in ("RUNNING", "GUARDIAN_HOLD"):
                self.volume += self.flow * dt / 3600.0 * self.speed
                if self.volume >= self.vtbi:
                    self.volume = self.vtbi
                    self.state = "STOPPED"
                    self.event("infusiond", "info", f"VTBI {self.vtbi:g} ml reached, infusion complete")
            # real-time loop stats (1 kHz). Load barely changes jitter: that is the point.
            n = int(1000 * dt) if self.alive else 0
            self.cycles += n
            scale = 2.0 * (1.12 if self.load == "hog" else 1.0)
            samples = [random.expovariate(1 / scale) for _ in range(n)]
            if n and random.random() < 0.05:
                samples[0] = random.uniform(12, 24 if self.load == "hog" else 20)
            self.window = (self.window + samples)[-1000:]
            if samples:
                self.jmax = max(self.jmax, max(samples))
            w = sorted(self.window) or [0.0]
            hist = [0] * 20
            for s in self.window:
                hist[min(19, int(s // 5))] += 1
            telem = {
                "type": "telemetry", "t_ms": self.now_ms(), "state": self.state,
                "alarm": self.alarm, "drug": self.drug, "rate_set_ml_h": self.rate,
                "flow_ml_h": round(self.flow, 2), "pressure_mmHg": round(self.pressure, 1),
                "volume_ml": round(self.volume, 3), "vtbi_ml": self.vtbi,
                "clamp_closed": self.clamp, "ctrl_pid": self.pid, "ctrl_alive": self.alive,
                "ctrl_restarts": self.restarts, "loop_hz": 1000 if self.alive else 0,
                "cycles": self.cycles,
                "jitter_us": {"max": round(self.jmax, 1),
                              "p99": round(w[int(len(w) * 0.99) - 1 if len(w) > 1 else 0], 1),
                              "mean": round(sum(w) / len(w), 2)},
                "hist": hist, "load": self.load,
                "fail_policy": self.policy(), "interrupted_ms": self.interrupted_ms,
                "motor_wd_tripped": self.motor_wd,
            }
            out, self.events = self.events, []
            out.append(json.dumps(telem))
            return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7001)
    ap.add_argument("--speed", type=float, default=1.0)
    a = ap.parse_args()
    sim = Sim(a.speed)
    clients, clock = [], threading.Lock()

    def reader(conn):
        buf = b""
        try:
            while True:
                d = conn.recv(4096)
                if not d:
                    break
                buf += d
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    sim.command(line.decode("utf-8", "replace"))
        except OSError:
            pass

    def acceptor(srv):
        while True:
            conn, addr = srv.accept()
            print(f"[mock] client {addr}", flush=True)
            with clock:
                clients.append(conn)
            threading.Thread(target=reader, args=(conn,), daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.host, a.port))
    srv.listen(4)
    threading.Thread(target=acceptor, args=(srv,), daemon=True).start()
    print(f"[mock] telemd mock on {a.host}:{a.port}", flush=True)

    last = time.monotonic()
    try:
        while True:
            time.sleep(1 / HZ)
            now = time.monotonic()
            lines = sim.step(now - last)
            last = now
            data = ("\n".join(lines) + "\n").encode()
            with clock:
                for c in list(clients):
                    try:
                        c.sendall(data)
                    except OSError:
                        clients.remove(c)
                        c.close()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
