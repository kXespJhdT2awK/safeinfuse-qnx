#!/usr/bin/env python3
"""TwinPump fault bench (stdlib only).

Runs N trials per fault against pump A/B (telemd) and arbiter C, collects the arbiter's
episode metrics and writes CSV + JSONL + markdown summary to twin/results/.

Transport: if the dashboard bridge answers on --bridge (default http://127.0.0.1:8090),
everything goes through it (telemd accepts only ONE TCP client, so bench and dashboard
must share the bridge); VM freeze/resume/quit then use the bridge's configured commands.
Otherwise (or with --direct) the bench connects to A/B/C itself and runs the VM command
templates below locally.

Fault list (--faults, comma separated, default "kill_ctrl,freeze,partition,partition_noil"):
  kill_ctrl       kill -9 the owner's controller. Layer 1 (in-box guardian) must absorb it:
                  EXPECT no takeover, owner unchanged, line flow continuous.
  hang_ctrl       controller runaway loop; same expectation as kill_ctrl.
  freeze          QEMU monitor `stop` on the owner VM for --freeze-s (3 s), then `cont`.
                  EXPECT peer takes over; on wake the old owner is FENCED (stale epoch),
                  dual_active_ms == 0.
  partition       arbiter drops the owner's HBs (`fault partition X`), healed after 3 s.
                  EXPECT owner fail-silent stop (<=100 ms), peer takes over, dual == 0.
  partition_noil  same with `mode nointerlock` (baseline). With real timing (twinlink
                  fail-silent 150 ms < lease 250 ms) the victim stops itself before C grants,
                  so this baseline usually shows NO dual delivery.
  freeze_noil     freeze with `mode nointerlock` (baseline). The frozen owner wakes up still
                  believing it is ACTIVE while the peer delivers: EXPECT dual delivery > 0.
  poweroff        QEMU monitor `quit` on the owner VM (N=1 recommended; optional).
                  Restoring runs --restart-cmd and then waits up to --restart-wait s for the
                  pump to come back as STANDBY (start.sh twin <id> STANDBY must be run on the
                  serial console if restart.sh does not do it).

Role alternation: the fault is always injected on the CURRENT lease owner ("victim"); the
other pump is the standby. After a takeover the roles are swapped and the next trial hits
the new owner, so no VM restart is needed between trials (a frozen/partitioned pump comes
back FENCED -> STANDBY on its own).

Usage: python3 twin_bench.py [-n 5] [--faults ...] [--direct] [--host 127.0.0.1]
         [--a-port 7001 --b-port 7002 --c-port 9600] [--out ../results]
"""
import argparse
import csv
import http.client
import json
import os
import queue
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MON = ("ssh jumphost 'ssh kvmhost \"echo {verb} | socat - "
               "UNIX-CONNECT:/home/user/{vm}/output/mon.sock\"'")
DEFAULT_RESTART = "ssh jumphost 'ssh kvmhost \"cd ~/{vm} && ./restart.sh\"'"

DRUG, RATE, VTBI = "norepinephrine", 8.0, 50.0
EP_FIELDS = ["detect_ms", "cut_ms", "grant_ms", "restored_ms", "grant_to", "no_delivery_ms",
             "overdelivery_ms", "dual_active_ms", "stale_rejected", "stale_hb"]


def other(p):
    return "B" if p == "A" else "A"


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


class State:
    """Latest telemetry from A, B, C plus queues for C replies/episodes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pump = {"A": None, "B": None}
        self.pump_t = {"A": 0.0, "B": 0.0}
        self.arb = None
        self.arb_t = 0.0
        self.episodes = queue.Queue()
        self.acks = queue.Queue()
        self.events = []        # (t, src, obj)

    def feed(self, src, obj):
        now = time.monotonic()
        t = obj.get("type")
        with self.lock:
            if src in ("A", "B") and t == "telemetry":
                self.pump[src], self.pump_t[src] = obj, now
            elif src == "C" and t == "arbiter":
                self.arb, self.arb_t = obj, now
            elif src == "C" and t == "episode":
                self.episodes.put(obj)
            elif src == "C" and t == "ack":
                self.acks.put(obj)
            elif t == "event":
                self.events.append((now, src, obj))
                self.events = self.events[-2000:]

    def snap(self):
        with self.lock:
            return self.pump["A"], self.pump["B"], self.arb

    def fresh(self, p, age=1.5):
        with self.lock:
            return self.pump[p] is not None and time.monotonic() - self.pump_t[p] < age


class DirectLink:
    def __init__(self, name, host, port, st):
        self.name, self.host, self.port, self.st = name, host, port, st
        self.sock = None
        self.lk = threading.Lock()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                s = socket.create_connection((self.host, self.port), timeout=1.0)
                s.settimeout(3.0)
                with self.lk:
                    self.sock = s
                buf = b""
                while True:
                    d = s.recv(65536)
                    if not d:
                        raise ConnectionError("closed")
                    buf += d
                    while b"\n" in buf:
                        l, buf = buf.split(b"\n", 1)
                        try:
                            self.st.feed(self.name, json.loads(l))
                        except Exception:
                            pass
            except Exception:
                with self.lk:
                    self.sock = None
                time.sleep(0.5)

    def send(self, line):
        with self.lk:
            if not self.sock:
                return False
            try:
                self.sock.sendall((line + "\n").encode())
                return True
            except OSError:
                return False


class Transport:
    def __init__(self, a, st):
        self.a, self.st = a, st
        self.bridge = None
        if not a.direct:
            try:
                u = urllib.parse.urlparse(a.bridge)
                c = http.client.HTTPConnection(u.hostname, u.port, timeout=2)
                c.request("GET", "/status")
                r = c.getresponse()
                if r.status == 200:
                    json.loads(r.read())
                    self.bridge = u
            except Exception:
                self.bridge = None
        if self.bridge:
            log(f"transport: bridge {a.bridge}")
            threading.Thread(target=self.sse, daemon=True).start()
        else:
            log(f"transport: direct A:{a.a_port} B:{a.b_port} C:{a.c_port}")
            self.links = {"A": DirectLink("A", a.host, a.a_port, st),
                          "B": DirectLink("B", a.host, a.b_port, st),
                          "C": DirectLink("C", a.host, a.c_port, st)}

    def sse(self):
        while True:
            try:
                c = http.client.HTTPConnection(self.bridge.hostname, self.bridge.port, timeout=5)
                c.request("GET", "/events")
                r = c.getresponse()
                while True:
                    line = r.fp.readline()
                    if not line:
                        raise ConnectionError("eof")
                    line = line.decode("utf-8", "replace").strip()
                    if line.startswith("data: "):
                        try:
                            obj = json.loads(line[6:])
                        except Exception:
                            continue
                        self.st.feed(obj.get("src"), obj)
            except Exception:
                time.sleep(0.5)

    def _post(self, path, body=""):
        c = http.client.HTTPConnection(self.bridge.hostname, self.bridge.port, timeout=30)
        c.request("POST", path, body=body.encode())
        r = c.getresponse()
        data = r.read()
        try:
            return r.status == 200, json.loads(data)
        except Exception:
            return r.status == 200, {}

    def send(self, dst, line):
        if self.bridge:
            ok, _ = self._post(f"/cmd/{dst}", line)
        else:
            ok = self.links[dst].send(line)
        if not ok:
            log(f"  !! send to {dst} failed: {line}")
        return ok

    def vm(self, action, p):
        t0 = time.monotonic()
        if self.bridge:
            ok, j = self._post(f"/vm/{action}/{p}")
        else:
            tmpl = {"freeze": self.a.freeze_cmd, "resume": self.a.resume_cmd,
                    "quit": self.a.quit_cmd, "restart": self.a.restart_cmd}[action]
            cmd = tmpl.format(vm=self.a.vm_a if p == "A" else self.a.vm_b)
            try:
                r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
                ok = r.returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
        dt = (time.monotonic() - t0) * 1000
        log(f"  vm {action} {p}: {'ok' if ok else 'FAILED'} ({dt:.0f} ms)")
        return ok, dt

    def restart(self, p):
        """restart is never routed through the bridge (it has no endpoint for it)."""
        cmd = self.a.restart_cmd.format(vm=self.a.vm_a if p == "A" else self.a.vm_b)
        log(f"  restart {p}: {cmd}")
        try:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=180)
            return r.returncode == 0
        except subprocess.TimeoutExpired:
            return False

    def ctl(self, line, timeout=2.0):
        """Send a control line to C and wait for its ack."""
        while not self.st.acks.empty():
            self.st.acks.get_nowait()
        self.send("C", line)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                a = self.st.acks.get(timeout=0.1)
                if a.get("cmd", "").split()[:1] == line.split()[:1]:
                    return a.get("ok", True)
            except queue.Empty:
                pass
        log(f"  !! no ack from C for '{line}'")
        return False


def wait_until(pred, timeout, step=0.005):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


class Bench:
    def __init__(self, a):
        self.a = a
        self.st = State()
        self.tx = Transport(a, self.st)
        self.rows = []
        self.episodes = []

    def owner(self):
        _, _, c = self.st.snap()
        return c.get("owner") if c else None

    def line_flow(self):
        _, _, c = self.st.snap()
        return c.get("line_flow") if c else None

    def pump(self, p):
        a, b, _ = self.st.snap()
        return a if p == "A" else b

    def ensure_ready(self, timeout=20.0):
        """Owner ACTIVE + RUNNING norepinephrine 8 ml/h, flow in band for 2 s, peer STANDBY."""
        end = time.monotonic() + timeout
        sent_start = 0.0
        ok_since = None
        while time.monotonic() < end:
            o = self.owner()
            if o not in ("A", "B"):
                # nobody holds the lease: start on whichever pump says ACTIVE
                for p in ("A", "B"):
                    m = self.pump(p)
                    if m and m.get("twin_role") == "ACTIVE" and time.monotonic() - sent_start > 2:
                        self.tx.send(p, f"start {DRUG} {RATE:g} {VTBI:g}")
                        sent_start = time.monotonic()
                time.sleep(0.05)
                continue
            m, peer = self.pump(o), self.pump(other(o))
            if not m:
                time.sleep(0.05)
                continue
            # GUARDIAN_HOLD = layer-1 guardian holding the rate after a controller fault: still delivering
            running = (m.get("state") in ("RUNNING", "GUARDIAN_HOLD") and m.get("drug") == DRUG
                       and abs(float(m.get("rate_set_ml_h", 0)) - RATE) < 0.01)
            if not running and time.monotonic() - sent_start > 2:
                if m.get("state") in ("RUNNING", "GUARDIAN_HOLD"):
                    self.tx.send(o, "stop")
                    time.sleep(0.2)
                log(f"  start {DRUG} {RATE:g} ml/h on owner {o}")
                self.tx.send(o, f"start {DRUG} {RATE:g} {VTBI:g}")
                sent_start = time.monotonic()
            lf = self.line_flow() or 0.0
            good = (running and lf >= 0.9 * RATE and self.st.fresh(o) and self.st.fresh(other(o))
                    and peer and self.standby_ok(other(o)) and m.get("ctrl_alive") is True)
            if good:
                ok_since = ok_since or time.monotonic()
                if time.monotonic() - ok_since >= self.a.settle_s:
                    return o
            else:
                ok_since = None
            time.sleep(0.05)
        a, b, c = self.st.snap()
        log(f"  !! not ready: owner={self.owner()} flow={self.line_flow()} "
            f"A={a and (a.get('twin_role'), a.get('state'), a.get('ctrl_alive'))} "
            f"B={b and (b.get('twin_role'), b.get('state'), b.get('ctrl_alive'))}")
        return None

    def standby_ok(self, p):
        """STANDBY, or a FENCED label with C's current epoch (older twinlink kept the FENCED label
        after a self-stop but still sends REQ when the owner expires)."""
        m = self.pump(p)
        _, _, c = self.st.snap()
        if not m:
            return False
        if m.get("twin_role") == "STANDBY":
            return True
        return (m.get("twin_role") == "FENCED" and c is not None
                and m.get("twin_epoch") == c.get("epoch") and not (c.get("cut") or {}).get(p))

    def end_episode(self):
        while not self.st.episodes.empty():
            self.st.episodes.get_nowait()
        self.tx.send("C", "episode end")
        try:
            return self.st.episodes.get(timeout=3.0)
        except queue.Empty:
            _, _, c = self.st.snap()
            log("  !! no episode line; using last telemetry episode")
            return dict(c.get("episode", {})) if c else {}

    def trial(self, fault, i):
        victim = self.ensure_ready()
        if not victim:
            return None
        peer = other(victim)
        noil = fault.endswith("_noil")
        self.tx.ctl("mode nointerlock" if noil else "mode interlock")
        label = f"{fault}#{i}:{victim}"
        log(f"trial {label}  victim={victim} (owner) peer={peer}")
        expect_takeover = fault not in ("kill_ctrl", "hang_ctrl")
        flows = []
        owner_change_ms = None
        inject_ms = None
        ok = True

        self.tx.ctl(f"episode start {label}")
        t0 = time.monotonic()
        if fault in ("kill_ctrl", "hang_ctrl"):
            self.tx.send(victim, f"fault {fault}")
        elif fault.startswith("partition"):
            self.tx.send("C", f"fault partition {victim}")
        elif fault.startswith("freeze"):
            ok, inject_ms = self.tx.vm("freeze", victim)
        elif fault == "poweroff":
            ok, inject_ms = self.tx.vm("quit", victim)
        if inject_ms is None:
            inject_ms = (time.monotonic() - t0) * 1000

        # observe: takeover + restoration (timeout 5 s), sampling flow
        hold_s = self.a.freeze_s if fault.startswith("freeze") or fault.startswith("partition") else 0
        restored_at = None
        obs_end = t0 + max(5.0, hold_s)
        while time.monotonic() < obs_end:
            o, lf = self.owner(), self.line_flow()
            el = time.monotonic() - t0
            if lf is not None:
                flows.append(lf)
            if owner_change_ms is None and o == peer:
                owner_change_ms = el * 1000
            if restored_at is None and o == peer and lf is not None and lf >= 0.9 * RATE:
                restored_at = el * 1000
            if not expect_takeover and el >= 3.0:
                break
            if expect_takeover and restored_at is not None and el >= hold_s:
                break
            time.sleep(0.005)
        if expect_takeover and restored_at is None:
            log(f"  !! no takeover+restore within {obs_end - t0:.1f} s")
        # undo the fault while the episode is still open (stale epoch is measured here)
        if fault.startswith("freeze"):
            rem = t0 + self.a.freeze_s - time.monotonic()
            if rem > 0:
                time.sleep(rem)
            self.tx.vm("resume", victim)
        elif fault.startswith("partition"):
            self.tx.ctl("fault heal")
        t_end = time.monotonic() + self.a.post_s
        while time.monotonic() < t_end:
            lf = self.line_flow()
            if lf is not None:
                flows.append(lf)
            time.sleep(0.01)
        ep = self.end_episode()
        if noil:
            self.tx.ctl("mode interlock")
        vm_ = self.pump(victim)
        row = {"trial": i, "fault": fault, "mode": "nointerlock" if noil else "interlock",
               "victim": victim, "peer": peer, "owner_after": self.owner(),
               "takeover": self.owner() == peer, "expect_takeover": expect_takeover,
               "inject_ok": ok, "inject_cmd_ms": round(inject_ms, 1),
               "bench_owner_change_ms": None if owner_change_ms is None else round(owner_change_ms, 1),
               "bench_restored_ms": None if restored_at is None else round(restored_at, 1),
               "flow_min": round(min(flows), 3) if flows else None,
               "flow_max": round(max(flows), 3) if flows else None,
               "victim_role_after": vm_.get("twin_role") if vm_ else None,
               "victim_state_after": vm_.get("state") if vm_ else None}
        for k in EP_FIELDS:
            row[k] = ep.get(k)
        d = ep.get("detect_ms")
        for k in ("cut_ms", "grant_ms", "restored_ms"):
            v = ep.get(k)
            row[k.replace("_ms", "_after_detect_ms")] = (round(v - d, 1) if isinstance(v, (int, float))
                                                        and isinstance(d, (int, float)) else None)
        row["pass"] = self.judge(row) if ok else "INJECT_FAILED"
        log("  -> " + ", ".join(f"{k}={row[k]}" for k in
                                ("takeover", "detect_ms", "cut_ms", "grant_ms", "restored_ms",
                                 "no_delivery_ms", "dual_active_ms", "stale_rejected", "pass")))
        self.rows.append(row)
        ep = dict(ep)
        ep["bench"] = row
        self.episodes.append(ep)
        self.restore(fault, victim)
        return row

    @staticmethod
    def judge(r):
        dual = r.get("dual_active_ms") or 0
        if r["mode"] == "nointerlock":
            return "HAZARD_SHOWN" if dual > 0 or (r.get("overdelivery_ms") or 0) > 0 else "no_dual_seen"
        if not r["expect_takeover"]:
            ok = (not r["takeover"]) and (r.get("no_delivery_ms") or 0) == 0 and dual == 0
            return "PASS" if ok else "FAIL"
        ok = r["takeover"] and dual == 0 and r.get("restored_ms") is not None
        return "PASS" if ok else "FAIL"

    def restore(self, fault, victim):
        if fault == "poweroff":
            log(f"  power-loss restore of {victim}: running restart command")
            self.tx.restart(victim)
            log(f"  waiting up to {self.a.restart_wait:.0f} s for {victim} to report STANDBY "
                f"(run './start.sh twin {victim} STANDBY' on its serial console if needed)")
            wait_until(lambda: self.st.fresh(victim) and
                       (self.pump(victim) or {}).get("twin_role") == "STANDBY", self.a.restart_wait, 0.2)
        # victim must be a healthy standby (or still owner after a layer-1 fault)
        def healthy():
            m = self.pump(victim)
            return self.st.fresh(victim) and m and m.get("ctrl_alive") is True and \
                (m.get("twin_role") == "ACTIVE" or self.standby_ok(victim))
        if not wait_until(healthy, 15.0, 0.05):
            m = self.pump(victim)
            log(f"  !! {victim} not healthy after restore: "
                f"{m and (m.get('twin_role'), m.get('ctrl_alive'), m.get('state'))}")
        time.sleep(0.5)

    def run(self):
        if not wait_until(lambda: self.st.arb is not None, 5.0, 0.05):
            log("!! no arbiter telemetry; abort")
            return
        for f in self.a.faults:
            n = 1 if f == "poweroff" else self.a.n
            if f.endswith("_noil"):
                n = self.a.n_noil
            n = self.a.n_per.get(f, n)
            for i in range(1, n + 1):
                if self.trial(f, i) is None:
                    log(f"!! trial {f}#{i} could not start; skipping rest of {f}")
                    break
        self.tx.ctl("mode interlock")
        self.write()

    def write(self):
        os.makedirs(self.a.out, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        base = os.path.join(self.a.out, f"twin_bench_{ts}{self.a.tag}")
        if not self.rows:
            log("no rows")
            return
        cols = list(self.rows[0].keys())
        with open(base + ".csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(self.rows)
        with open(base + "_episodes.jsonl", "w") as f:
            for e in self.episodes:
                f.write(json.dumps(e) + "\n")
        with open(base + ".md", "w") as f:
            f.write(self.summary(ts))
        log(f"wrote {base}.csv / .md / _episodes.jsonl")

    def summary(self, ts):
        def stat(vals):
            v = [x for x in vals if isinstance(x, (int, float))]
            if not v:
                return "--"
            return f"{statistics.median(v):.1f} / {max(v):.1f}"
        out = [f"# TwinPump fault bench ({ts})", "",
               f"Transport: {'bridge ' + self.a.bridge if self.tx.bridge else 'direct'}. "
               f"Order {DRUG} {RATE:g} ml/h. Each trial: owner infusing in band for "
               f"{self.a.settle_s:g} s, `episode start` on C, inject on the current owner, observe "
               f"takeover (5 s timeout), undo freeze/partition at {self.a.freeze_s:g} s, wait "
               f"{self.a.post_s:g} s, `episode end`. Times are ms from t_fault. t_fault is set by "
               f"`episode start` on C, sent immediately BEFORE the inject command is issued; for VM "
               f"faults (freeze/poweroff) the QEMU monitor is reached over SSH, so detect/cut/grant/"
               f"restored from t_fault include that path (inject_cmd_ms = round trip of the monitor "
               f"command). The 'after detect' columns are measured from lease expiry on C and do not "
               f"depend on the injection path. Cells are median / max.", "",
               "| fault | mode | n | takeover | detect | cut | grant | flow restored | grant after detect | restored after detect | no-delivery | dual-delivery | over-delivery | stale rejected | inject cmd | verdict |",
               "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        groups = {}
        for r in self.rows:
            groups.setdefault((r["fault"], r["mode"]), []).append(r)
        for (fault, mode), rs in groups.items():
            g = lambda k: [r.get(k) for r in rs]
            verdicts = {}
            for r in rs:
                verdicts[r["pass"]] = verdicts.get(r["pass"], 0) + 1
            out.append(f"| {fault} | {mode} | {len(rs)} | {sum(1 for r in rs if r['takeover'])}/{len(rs)} | "
                       f"{stat(g('detect_ms'))} | {stat(g('cut_ms'))} | {stat(g('grant_ms'))} | "
                       f"{stat(g('restored_ms'))} | {stat(g('grant_after_detect_ms'))} | {stat(g('restored_after_detect_ms'))} | {stat(g('no_delivery_ms'))} | {stat(g('dual_active_ms'))} | "
                       f"{stat(g('overdelivery_ms'))} | {stat(g('stale_rejected'))} | {stat(g('inject_cmd_ms'))} | "
                       f"{', '.join(f'{k} {v}' for k, v in verdicts.items())} |")
        out += ["", "Expectations: kill_ctrl/hang_ctrl are absorbed in-box by the local guardian "
                "(layer 1), so no takeover, no-delivery 0 and dual 0. freeze/partition/poweroff "
                "are whole-box failures handled by the peer (layer 2): takeover, dual-delivery 0, "
                "and the old owner returns FENCED (stale epoch rejected). The *_noil rows are the "
                "baseline with C's drive interlock off (`mode nointerlock`). freeze_noil is the "
                "split-brain case: the frozen owner wakes still ACTIVE with its last motor command "
                "while the peer delivers, so dual delivery appears; that is the hazard the lease and "
                "interlock prevent. partition_noil normally shows no dual delivery because twinlink's "
                "fail-silent timer (150 ms) stops the cut-off pump before the 250 ms lease expires.", "",
                "Roles alternate: each fault hits the current lease owner, so after a takeover "
                "the next trial targets the other pump; no VM restarts are needed except for "
                "poweroff.", "", "## Trials", "",
                "| # | fault | victim | takeover | detect | cut | grant | restored | no-deliv | dual | stale | victim after | verdict |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        f1 = lambda v: "--" if v is None else (f"{v:.1f}" if isinstance(v, float) else str(v))
        for r in self.rows:
            out.append(f"| {r['trial']} | {r['fault']} | {r['victim']} | {r['takeover']} | {f1(r['detect_ms'])} | "
                       f"{f1(r['cut_ms'])} | {f1(r['grant_ms'])} | {f1(r['restored_ms'])} | "
                       f"{f1(r['no_delivery_ms'])} | {f1(r['dual_active_ms'])} | {f1(r['stale_rejected'])} | "
                       f"{r['victim_role_after']} | {r['pass']} |")
        return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", type=int, default=5, help="trials per fault")
    ap.add_argument("--n-noil", type=int, default=3, help="trials for the nointerlock baseline")
    ap.add_argument("--n-per", default="", help="per-fault N, e.g. freeze=10,partition=10,kill_ctrl=5")
    ap.add_argument("--faults", default="kill_ctrl,freeze,partition,partition_noil",
                    help="comma list of kill_ctrl,hang_ctrl,freeze,partition,partition_noil,freeze_noil,poweroff")
    ap.add_argument("--bridge", default="http://127.0.0.1:8090")
    ap.add_argument("--direct", action="store_true", help="don't use the bridge")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--a-port", type=int, default=7001)
    ap.add_argument("--b-port", type=int, default=7002)
    ap.add_argument("--c-port", type=int, default=9600)
    ap.add_argument("--vm-a", default="qnxvm")
    ap.add_argument("--vm-b", default="qnxvm2")
    ap.add_argument("--freeze-cmd", default=DEFAULT_MON.replace("{verb}", "stop"))
    ap.add_argument("--resume-cmd", default=DEFAULT_MON.replace("{verb}", "cont"))
    ap.add_argument("--quit-cmd", default=DEFAULT_MON.replace("{verb}", "quit"))
    ap.add_argument("--restart-cmd", default=DEFAULT_RESTART, help="power-loss restore, {vm} substituted")
    ap.add_argument("--restart-wait", type=float, default=120.0)
    ap.add_argument("--freeze-s", type=float, default=3.0, help="freeze / partition duration")
    ap.add_argument("--post-s", type=float, default=2.0, help="wait after undoing the fault")
    ap.add_argument("--settle-s", type=float, default=2.0, help="in-band infusion before inject")
    ap.add_argument("--out", default=os.path.normpath(os.path.join(HERE, "..", "results")))
    ap.add_argument("--tag", default="", help="suffix for output file names")
    a = ap.parse_args()
    a.faults = [f.strip() for f in a.faults.split(",") if f.strip()]
    a.n_per = {k: int(v) for k, v in (x.split("=") for x in a.n_per.split(",") if "=" in x)}
    Bench(a).run()


if __name__ == "__main__":
    main()
