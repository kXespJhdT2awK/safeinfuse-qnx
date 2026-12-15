#!/usr/bin/env python3
"""SafeInfuse fault-injection benchmark (host side, Python 3 stdlib only).

Connects to the telemd TCP endpoint (newline-delimited JSON out, text commands in),
runs repeatable trials and records what the QNX side reports: latency_us in event
lines, state / flow / interrupted_ms / jitter in telemetry lines.

  python3 tools/bench.py --host 127.0.0.1 --port 7001 --env "QNX 8.0, QEMU x86_64, 4 vCPU"
  python3 tools/bench.py --trials kill_norepi --n 5 --mono --env "..."   # monolithic baseline
  python3 tools/bench.py --summarize-only                                   # rebuild docs/results.md

Trials: occlusion, kill_heparin, kill_norepi, hang_norepi, jitter, dose_limit.
Per-trial rows go to docs/bench_<trial>[_mono].csv; docs/results.md is rebuilt from
every docs/bench_*.csv present, so isolated and monolithic runs sit side by side.

telemd serves ONE client at a time: stop dashboard/bridge.py before running this.
"""
import argparse
import csv
import datetime
import glob
import json
import os
import re
import socket
import statistics
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs")
ALL_TRIALS = ["occlusion", "kill_heparin", "kill_norepi", "hang_norepi", "deadlock_norepi", "jitter",
              "dose_limit"]
PRESSURE_ACK_OK = 400.0
SLACK = 0.0                   # extra seconds on every host-side wait, for slow links (--slack)       # guardian refuses ack while pressure > 0.8 * 500 mmHg


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- link
class Link:
    """Background reader over the telemd socket; keeps event log + telemetry history."""

    def __init__(self, host, port, verbose=False):
        self.host, self.port, self.verbose = host, port, verbose
        self.cv = threading.Condition()
        self.events = []          # (host_t, dict)
        self.telem = []           # (host_t, dict), trimmed
        self.last = None          # latest telemetry dict
        self.sock = None
        self.alive = False
        self.ctrl_faults = []     # host times of kill_ctrl / hang_ctrl injections
        self._connect()

    def _connect(self):
        for attempt in range(5):
            try:
                s = socket.create_connection((self.host, self.port), timeout=3)
                s.settimeout(None)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sock, self.alive = s, True
                threading.Thread(target=self._reader, daemon=True).start()
                if self.wait_telem(lambda t: True, 3.0 + SLACK) is None:
                    raise ConnectionError("connected but no telemetry within 3 s "
                                          "(telemd serves one client: is bridge.py still attached?)")
                return
            except (OSError, ConnectionError) as e:
                log(f"connect {self.host}:{self.port} failed ({e}); retry {attempt + 1}/5")
                self.close()
                time.sleep(1.0)
        raise SystemExit(f"cannot get telemetry from {self.host}:{self.port}")

    def close(self):
        self.alive = False
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _reader(self):
        sock, buf = self.sock, b""
        while self.alive:
            try:
                d = sock.recv(65536)
            except OSError:
                d = b""
            if not d:
                break
            buf += d
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    m = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                now = time.monotonic()
                with self.cv:
                    if m.get("type") == "event":
                        self.events.append((now, m))
                        if self.verbose:
                            log(f"  ev {m.get('source')}/{m.get('level')}: {m.get('text')} "
                                f"lat={m.get('latency_us')}")
                    elif m.get("type") == "telemetry":
                        self.last = m
                        self.telem.append((now, m))
                        if len(self.telem) > 20000:
                            del self.telem[:10000]
                    self.cv.notify_all()
        with self.cv:
            if sock is self.sock:
                self.alive = False
            self.cv.notify_all()

    def send(self, cmd):
        for _ in range(3):
            if not self.alive:
                log("link lost; reconnecting")
                self.close()
                self._connect()
            try:
                self.sock.sendall((cmd + "\n").encode())
                if cmd in ("fault kill_ctrl", "fault hang_ctrl", "fault deadlock_ctrl"):
                    self.ctrl_faults.append(time.monotonic())
                if self.verbose:
                    log(f"  >> {cmd}")
                return time.monotonic()
            except OSError:
                self.alive = False
        raise SystemExit("cannot send to telemd")

    def mark(self):
        with self.cv:
            return len(self.events)

    def events_since(self, idx):
        with self.cv:
            return list(self.events[idx:])

    def wait_event(self, pred, since, timeout):
        """First event at index >= since matching pred, or None after timeout."""
        end = time.monotonic() + timeout
        i = since
        with self.cv:
            while True:
                while i < len(self.events):
                    t, e = self.events[i]
                    i += 1
                    if pred(e):
                        return t, e
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cv.wait(min(left, 0.2))

    def wait_telem(self, pred, timeout, after=None):
        """Wait for telemetry matching pred (the current one counts unless it predates `after`)."""
        end = time.monotonic() + timeout
        with self.cv:
            while True:
                if self.telem and (after is None or self.telem[-1][0] > after) and pred(self.last):
                    return self.last
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cv.wait(min(left, 0.2))

    def fresh(self, timeout=1.0):
        """Telemetry received after this call (so it reflects commands already sent)."""
        t0 = time.monotonic()
        end = t0 + timeout
        with self.cv:
            while True:
                if self.telem and self.telem[-1][0] > t0:
                    return self.telem[-1][1]
                left = end - time.monotonic()
                if left <= 0:
                    return self.last
                self.cv.wait(min(left, 0.2))

    def age(self):
        """Seconds since the last telemetry line (inf if none yet)."""
        with self.cv:
            return time.monotonic() - self.telem[-1][0] if self.telem else float("inf")

    def telem_between(self, t0, t1=None):
        with self.cv:
            return [m for (t, m) in self.telem if t >= t0 and (t1 is None or t <= t1)]


def is_alarm_event(e):
    return e.get("level") == "alarm"


def lat(e):
    v = e.get("latency_us") if e else None
    return float(v) if isinstance(v, (int, float)) else None


# --------------------------------------------------------------------------- reset
def reset(L, a):
    """Bring the pump to STOPPED / alarm NONE / controller alive. Returns True on success."""
    if (L.last or {}).get("load", "none") != "none":
        L.send("load off")
    L.send("fault clear")
    # monolithic: a hung controller stays "alive" but answers nothing; recovery is external and slow
    end = time.monotonic() + (max(a.reset_timeout, a.mono_wait) if a.mono else a.reset_timeout)
    told = False
    while time.monotonic() < end:
        t = L.fresh(0.5) or {}
        if L.age() > 5.0 + SLACK:
            raise SystemExit("telemetry stopped for >5 s (telemd starved or link dead); "
                             "check the target (e.g. `slay loadgen`) and rerun")
        st, al = t.get("state"), t.get("alarm")
        alive = t.get("ctrl_alive", True)
        if alive and "cycles" in t:
            # a hung controller can still be "alive" (and its resmgr may even answer): require the
            # control loop itself to make progress
            c0 = t.get("cycles")
            t2 = L.fresh(0.5) or {}
            alive = t2.get("cycles") != c0
        p = float(t.get("pressure_mmHg", 0) or 0)
        if st == "STOPPED" and al == "NONE" and alive and p < PRESSURE_ACK_OK:
            return True
        if not alive:
            if a.mono and not told:
                log(f"  controller is dead or hung (monolithic: nobody restarts it). Waiting up to "
                    f"{a.mono_wait:.0f} s for the operator to restart the QNX side (./start.sh mono)")
                end = max(end, time.monotonic() + a.mono_wait)
                told = True
            time.sleep(0.3)
            continue
        if st == "RUNNING":
            L.send("stop")
        elif st == "GUARDIAN_HOLD":
            L.send("ack")
        elif p >= PRESSURE_ACK_OK:
            pass                                # let the line pressure bleed off first
        elif st == "SAFE_STOP" or al != "NONE":
            L.send("ack")
        time.sleep(0.4)
    t = L.last or {}
    log(f"  reset FAILED: state={t.get('state')} alarm={t.get('alarm')} "
        f"alive={t.get('ctrl_alive')} p={t.get('pressure_mmHg')}")
    return False


def start_infusion(L, a, drug, rate):
    m = L.mark()
    L.send(f"start {drug} {rate:g} {a.vtbi:g}")
    t = L.wait_telem(lambda t: t.get("state") == "RUNNING" and t.get("drug") == drug
                     and abs(float(t.get("rate_set_ml_h", 0)) - rate) < 0.01, 3.0 + SLACK)
    if t is None:
        refused = [e.get("text") for _, e in L.events_since(m)
                   if re.search(r"refus|reject|unavailable", e.get("text", ""), re.I)]
        log(f"  start {drug} {rate} did not reach RUNNING {refused[:1]}")
        return False
    time.sleep(a.settle)
    # the fault must hit a steadily running pump: an alarm before it would be misattributed
    pre = [e for _, e in L.events_since(m) if is_alarm_event(e)]
    t = L.fresh() or {}
    if pre or t.get("state") != "RUNNING":
        why = pre[0].get("text", "") if pre else f"state {t.get('state')} before fault"
        log(f"  alarm before fault injection: {why}")
        return "spurious: " + why
    return True


def wait_alarm(L, m, a):
    """First alarm event after mark m. The --timeout window starts when the target echoes the fault
    command ("fault injected"), so a slow link does not eat into the detection window."""
    echo = L.wait_event(lambda e: "fault injected" in e.get("text", "").lower(), m, 3.0 + SLACK)
    base = echo[0] if echo else time.monotonic()
    return L.wait_event(is_alarm_event, m, max(0.0, base + a.timeout - time.monotonic()))


def wait_restart(L, restarts_before, timeout):
    return L.wait_telem(lambda t: t.get("ctrl_alive") and
                        int(t.get("ctrl_restarts", 0)) > restarts_before, timeout)


# --------------------------------------------------------------------------- trials
def trial_occlusion(L, a, i):
    r = {"detected": 0, "latency_us": "", "host_rtt_ms": "", "alarm": "", "state": "",
         "peak_pressure_mmHg": "", "acked": 0, "pass": 0, "note": ""}
    ok = start_infusion(L, a, "heparin", 12)
    if ok is not True:
        return {"retry": ok} if ok else dict(r, note="start failed")
    m = L.mark()
    t_inj = L.send("fault occlusion")
    hit = wait_alarm(L, m, a)
    if hit and "OCCLUSION" not in hit[1].get("text", "").upper():
        return {"retry": "unrelated alarm during fault window: " + hit[1].get("text", "")}
    if hit:
        r["detected"], r["latency_us"] = 1, lat(hit[1]) if lat(hit[1]) is not None else ""
        if lat(hit[1]) is None:
            r["note"] = "alarm event carried no latency_us"
        r["host_rtt_ms"] = round((hit[0] - t_inj) * 1000, 1)
    else:
        r["note"] = f"no detection within {a.timeout:g} s"
    time.sleep(0.5)
    t = L.fresh() or {}
    r["alarm"], r["state"] = t.get("alarm"), t.get("state")
    L.send("fault clear")
    t_clear = time.monotonic()
    L.wait_telem(lambda t: float(t.get("pressure_mmHg", 1e9)) < PRESSURE_ACK_OK, a.timeout * 3 + SLACK)
    r["peak_pressure_mmHg"] = max((float(x.get("pressure_mmHg", 0)) for x in L.telem_between(t_inj)),
                                  default="")
    ok = None
    for _ in range(3):              # a slow link (e.g. the Azure tunnel) can delay the ack's effect
        L.send("ack")
        ok = L.wait_telem(lambda t: t.get("state") == "STOPPED" and t.get("alarm") == "NONE", 3.0 + SLACK)
        if ok:
            break
    r["acked"] = int(ok is not None)
    r["recovery_s"] = round(time.monotonic() - t_clear, 2)
    r["pass"] = int(r["detected"] and r["alarm"] == "OCCLUSION" and r["state"] == "SAFE_STOP"
                    and r["acked"])
    return r


def trial_controller(L, a, i, drug, rate, fault):
    """kill_ctrl / hang_ctrl during an infusion; policy decides SAFE_STOP vs GUARDIAN_HOLD."""
    hold = drug in ("norepinephrine", "propofol")
    r = {"detected": 0, "latency_us": "", "host_rtt_ms": "", "alarm": "", "state": "",
         "interrupted_before_ms": "", "interrupted_delta_ms": "", "flow_after_ml_h": "",
         "flow_min_ml_h": "", "flow_mean_ml_h": "", "flow_min_from_fault_ml_h": "",
         "restarted": 0, "handback": "",
         "pass": 0, "note": ""}
    ok = start_infusion(L, a, drug, rate)
    if ok is not True:
        return {"retry": ok} if ok else dict(r, note="start failed")
    t0 = L.fresh() or {}
    intr0 = float(t0.get("interrupted_ms", 0) or 0)
    restarts0 = int(t0.get("ctrl_restarts", 0) or 0)
    r["interrupted_before_ms"] = intr0
    m = L.mark()
    t_inj = L.send(f"fault {fault}")
    hit = wait_alarm(L, m, a)
    if hit and "CONTROLLER_LOST" not in hit[1].get("text", "").upper():
        return {"retry": "unrelated alarm during fault window: " + hit[1].get("text", "")}
    if hit:
        r["detected"] = 1
        r["latency_us"] = lat(hit[1]) if lat(hit[1]) is not None else ""
        r["host_rtt_ms"] = round((hit[0] - t_inj) * 1000, 1)
        t_det = hit[0]
    else:
        r["note"] = f"no detection within {a.timeout:g} s"
        t_det = time.monotonic()
    # observe the pump for hold_s after detection (without detection: sample at the timeout)
    if hit:
        time.sleep(max(0.0, t_det + a.hold_s - time.monotonic()))
    else:
        t_det = t_inj
    t = L.fresh() or {}
    r["alarm"], r["state"] = t.get("alarm"), t.get("state")
    r["flow_after_ml_h"] = t.get("flow_ml_h")
    win = [x for x in L.telem_between(t_det + 0.2)]
    flows = [float(x.get("flow_ml_h", 0)) for x in win]
    if flows:
        r["flow_min_ml_h"] = round(min(flows), 2)
        r["flow_mean_ml_h"] = round(statistics.mean(flows), 2)
    # whole window: from the fault command until 1 s after detection (host arrival times), so a dip
    # during detection and take-over is not missed
    full = [float(x.get("flow_ml_h", 0)) for x in L.telem_between(t_inj, t_det + 1.0)]
    if full:
        r["flow_min_from_fault_ml_h"] = round(min(full), 2)
    r["interrupted_delta_ms"] = float(t.get("interrupted_ms", 0) or 0) - intr0
    if not hit:
        # monolithic baseline: nothing noticed; report how long delivery has been interrupted
        r["pass"] = 0
        return r
    rs = wait_restart(L, restarts0, a.restart_timeout + SLACK)
    r["restarted"] = int(rs is not None)
    if hold:
        ok = None
        if rs is not None:
            for _ in range(3):
                L.send("ack")
                ok = L.wait_telem(lambda t: t.get("state") == "RUNNING" and t.get("alarm") == "NONE", 2.0 + SLACK)
                if ok:
                    break
        r["handback"] = int(ok is not None)
        # interrupted_ms over the whole hold, up to hand-back
        r["interrupted_delta_ms"] = float((L.fresh() or {}).get("interrupted_ms", 0) or 0) - intr0
        r["pass"] = int(r["state"] == "GUARDIAN_HOLD" and r["alarm"] == "CONTROLLER_LOST"
                        and r["interrupted_delta_ms"] == 0
                        and r["flow_min_from_fault_ml_h"] != ""
                        and r["flow_min_from_fault_ml_h"] >= 0.75 * rate
                        and r["handback"] == 1)
    else:
        r["pass"] = int(r["state"] == "SAFE_STOP" and r["alarm"] == "CONTROLLER_LOST"
                        and float(r["flow_after_ml_h"] or 0) < 0.5)
    return r


def trial_jitter(L, a, i):
    r = {}
    ok = start_infusion(L, a, "heparin", 12)
    if ok is not True:
        return {"retry": ok} if ok else {"pass": 0, "note": "start failed"}
    for phase in ("off", "on"):
        L.send(f"load {phase}")
        if phase == "on":
            L.wait_telem(lambda t: t.get("load", "none") != "none", 2.0 + SLACK)
        m = L.mark()
        time.sleep(1.5)                      # let a full 1 s jitter window pass after the switch
        t0 = time.monotonic()
        time.sleep(a.jitter_s)
        win = L.telem_between(t0)
        late = [e for _, e in L.events_since(m) if "late" in e.get("text", "")]
        mx = [float(x["jitter_us"]["max"]) for x in win if "jitter_us" in x]
        p99 = [float(x["jitter_us"]["p99"]) for x in win if "jitter_us" in x]
        mean = [float(x["jitter_us"]["mean"]) for x in win if "jitter_us" in x]
        # sum distinct 1 s histogram windows -> p99 over the whole phase (5 us bins, upper edge)
        hist, prev = None, None
        for x in win:
            h = x.get("hist")
            if h and h != prev:
                hist = h[:] if hist is None else [p + q for p, q in zip(hist, h)]
                prev = h
        hp99 = ""
        if hist and sum(hist):
            tot, acc = sum(hist), 0
            for k, c in enumerate(hist):
                acc += c
                if acc * 100 >= tot * 99:
                    hp99 = (k + 1) * 5.0
                    break
        # stall-free view: group samples into published 1 s windows (hist changes), keep a window only
        # if sys_stalls did not move while it and the window before it were being published
        groups, prev = [], None
        for x in win:
            h = x.get("hist")
            if h and h != prev:
                groups.append([])
                prev = h
            if groups:
                groups[-1].append(x)
        clean = []
        for k in range(1, len(groups)):
            ss = {x.get("sys_stalls") for x in groups[k - 1] + groups[k]}
            if len(ss) == 1 and None not in ss:
                clean.append(groups[k][0])
        r[f"{phase}_windows"] = max(0, len(groups) - 1)
        r[f"{phase}_clean_windows"] = len(clean)
        if clean:
            ch = [sum(c) for c in zip(*[x["hist"] for x in clean])]
            tot, acc, cp99 = sum(ch), 0, ""
            for k, c in enumerate(ch):
                acc += c
                if tot and acc * 100 >= tot * 99:
                    cp99 = (k + 1) * 5.0
                    break
            r[f"{phase}_clean_max_us"] = max(float(x["jitter_us"]["max"]) for x in clean)
            r[f"{phase}_clean_hist_p99_us"] = cp99
            r[f"{phase}_clean_mean_us"] = round(statistics.mean(float(x["jitter_us"]["mean"])
                                                                for x in clean), 3)
        r[f"{phase}_max_us"] = max(mx) if mx else ""
        r[f"{phase}_p99_us"] = max(p99) if p99 else ""
        r[f"{phase}_hist_p99_us"] = hp99
        r[f"{phase}_mean_us"] = round(statistics.mean(mean), 3) if mean else ""
        r[f"{phase}_late_events"] = len(late)
        r[f"{phase}_samples"] = len(win)
        r[f"{phase}_load"] = (win[-1].get("load") if win else "")
    t_off = L.send("load off")
    notes = []
    if not r.get("on_samples"):
        # loadgen used to spin every CPU above telemd; if telemetry stops entirely, say so
        notes.append("no telemetry while load on (telemd starved by the CPU hog)")
    if L.wait_telem(lambda t: t.get("load", "none") == "none", a.timeout * 3 + SLACK, after=t_off) is None:
        r["abort"] = ("load generator still running and telemd not answering 'load off'; "
                      "on the target run `slay loadgen`, then rerun")
    r["pass"] = int(r.get("on_load") not in ("none", "", None) and
                    r.get("off_max_us") != "" and r.get("on_max_us") != "")
    if not r["pass"] and not notes:
        notes.append("load generator did not report 'hog'")
    r["note"] = "; ".join(notes)
    return r


def trial_dose(L, a, i):
    r = {"refused_event": 0, "not_running": 0, "text": "", "pass": 0}
    m = L.mark()
    L.send("start heparin 80 50")
    hit = L.wait_event(lambda e: re.search(r"refus|reject", e.get("text", ""), re.I), m, 3.0 + SLACK)
    if hit:
        r["refused_event"], r["text"] = 1, hit[1].get("text", "")[:120]
    time.sleep(0.3)
    t = L.fresh() or {}
    r["not_running"] = int(not (t.get("state") == "RUNNING" and
                                abs(float(t.get("rate_set_ml_h", 0)) - 80) < 0.01))
    r["pass"] = int(r["refused_event"] and r["not_running"])
    return r


TRIALS = {
    "occlusion": trial_occlusion,
    "kill_heparin": lambda L, a, i: trial_controller(L, a, i, "heparin", 12, "kill_ctrl"),
    "kill_norepi": lambda L, a, i: trial_controller(L, a, i, "norepinephrine", 8, "kill_ctrl"),
    "hang_norepi": lambda L, a, i: trial_controller(L, a, i, "norepinephrine", 8, "hang_ctrl"),
    "deadlock_norepi": lambda L, a, i: trial_controller(L, a, i, "norepinephrine", 8, "deadlock_ctrl"),
    "jitter": trial_jitter,
    "dose_limit": trial_dose,
}


# --------------------------------------------------------------------------- output
TAG = ""


def csv_path(name, mono):
    return os.path.join(DOCS, f"bench_{name}{TAG}{'_mono' if mono else ''}.csv")


def write_csv(path, rows):
    keys = []
    for r in rows:
        for k in r:
            if k not in keys:
                keys.append(k)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def _nums(rows, key):
    out = []
    for r in rows:
        try:
            out.append(float(r.get(key, "")))
        except (TypeError, ValueError):
            pass
    return out


def _pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def _f(v, d=1):
    return "-" if v is None or v == "" else f"{v:.{d}f}"


def write_session_stats(L, a, mode, run_at, duration_s):
    """Count CONTROLLER_LOST alarms that no injected controller fault explains (false alarms)."""
    lost = [(t, e) for t, e in L.events_since(0)
            if is_alarm_event(e) and "CONTROLLER_LOST" in e.get("text", "").upper()]
    unsolicited = [(t, e) for t, e in lost
                   if not any(0 <= t - f <= a.timeout + SLACK for f in L.ctrl_faults)]
    row = {"mode": mode, "run_at": run_at, "env": a.env, "session_s": round(duration_s, 1),
           "ctrl_faults_injected": len(L.ctrl_faults), "controller_lost_alarms": len(lost),
           "unsolicited_controller_lost": len(unsolicited),
           "unsolicited_texts": " | ".join(e.get("text", "")[:90] for _, e in unsolicited)}
    last = L.last or {}
    s0, s1 = getattr(L, "stalls_start", None), last.get("sys_stalls")
    if isinstance(s0, (int, float)) and isinstance(s1, (int, float)):
        row["sys_stalls"] = int(s1 - s0)
        row["sys_stalls_per_min"] = round((s1 - s0) / (duration_s / 60.0), 2) if duration_s > 0 else ""
        row["sys_stall_max_us"] = last.get("sys_stall_max_us", "")
    path = os.path.join(DOCS, f"session_{'mono' if a.mono else 'isolated'}{TAG}.csv")
    write_csv(path, [row])
    log(f"session: {len(unsolicited)} unsolicited CONTROLLER_LOST alarm(s) in {duration_s:.0f} s "
        f"({len(L.ctrl_faults)} controller faults injected)")


def _p99(v):
    """Histogram has 20 bins of 5 us; the last bin collects everything >= 95 us."""
    return "-" if v is None else (">= 95" if v >= 100 else f"{v:.1f}")


def summarize():
    files = sorted(glob.glob(os.path.join(DOCS, "bench_*.csv")))
    order = {n: k for k, n in enumerate(ALL_TRIALS)}
    data = []
    for p in files:
        name = os.path.basename(p)[6:-4]
        mono = name.endswith("_mono")
        base = name[:-5] if mono else name
        label = ""
        for t in ALL_TRIALS:                      # e.g. kill_norepi_before_pumphw_fix -> kill_norepi
            if base.startswith(t + "_"):
                label = base[len(t) + 1:].replace("_", " ")
                base = t
                break
        with open(p, newline="") as f:
            rows = list(csv.DictReader(f))
        if rows:
            data.append((order.get(base, 99), mono, label, base, name, rows))
    data.sort()
    envs = sorted({(r.get("mode", ""), r.get("env", ""), r.get("run_at", "")[:16])
                   for *_, rows in data for r in rows[:1]})

    L = ["## Benchmark results (generated by tools/bench.py)", ""]
    L.append("Environment of each run:")
    L.append("")
    for mode, env, at in envs:
        L.append(f"- {mode}, {at}: {env or '(no --env given)'}")
    L += ["", "Detection latency is `latency_us` as reported by the QNX side (fault injection "
          "to safety action, measured with `ClockCycles()`). Host RTT is wall time on the Mac "
          "from sending the fault command to receiving the alarm event, for reference only "
          "(for occlusion it includes the time the line pressure takes to build up).", ""]
    L.append("| trial | mode | n | detected | pass | latency median (us) | p95 (us) | max (us) "
             "| host RTT median (ms) | notes |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    jit = []
    for _, mono, label, base, name, rows in data:
        mode = rows[0].get("mode", "mono" if mono else "isolated")
        if label:
            mode += f" ({label})"
        n = len(rows)
        if base == "jitter":
            jit.append((mode, rows))
            continue
        passes = sum(int(float(r.get("pass") or 0)) for r in rows)
        if base == "dose_limit":
            L.append(f"| {base} | {mode} | {n} | - | {passes}/{n} | - | - | - | - | "
                     f"refused event {sum(int(r.get('refused_event') or 0) for r in rows)}/{n} |")
            continue
        det = sum(int(float(r.get("detected") or 0)) for r in rows)
        ls, rt = _nums(rows, "latency_us"), _nums(rows, "host_rtt_ms")
        notes = []
        if base == "occlusion":
            pk = _nums(rows, "peak_pressure_mmHg")
            if pk:
                notes.append(f"peak pressure median {_f(_pct(pk, 50))} mmHg")
        else:
            di = _nums(rows, "interrupted_delta_ms")
            if di:
                notes.append(f"interrupted_ms delta max {_f(max(di), 0)}")
            if "norepi" in base:
                ff = _nums(rows, "flow_min_from_fault_ml_h")
                fm = _nums(rows, "flow_min_ml_h")
                if ff:
                    notes.append(f"flow min from fault to detection + 1 s {_f(min(ff), 2)} ml/h")
                elif fm:
                    ref = "detection" if det else "the fault (nothing was detected)"
                    notes.append(f"flow min from 0.2 s after {ref} {_f(min(fm), 2)} ml/h")
                hb = sum(int(r.get("handback") or 0) for r in rows)
                notes.append(f"hand-back {hb}/{n}")
            else:
                fa = _nums(rows, "flow_after_ml_h")
                if fa:
                    notes.append(f"flow after max {_f(max(fa), 2)} ml/h")
            st = sorted({r.get("state", "") for r in rows})
            notes.append("state " + "/".join(s for s in st if s))
        st_runs = [r for r in rows if float(r.get("sys_stalls_during_run") or 0) > 0]
        if st_runs:
            bad = sum(1 for r in st_runs if not int(float(r.get("pass") or 0)))
            notes.append(f"{len(st_runs)} run(s) overlapped a guest stall ({bad} of them failed)")
        pf = sum(int(float(r.get("prefault_alarms") or 0)) for r in rows)
        if pf:
            notes.append(f"{pf} run(s) discarded and repeated: an alarm unrelated to the injected "
                         "fault fired first (see prefault_text in the CSV)")
        undet = n - det
        if undet:
            notes.append(f"{undet} not detected within timeout")
        L.append(f"| {base} | {mode} | {n} | {det}/{n} | {passes}/{n} | {_f(_pct(ls, 50))} | "
                 f"{_f(_pct(ls, 95))} | {_f(max(ls) if ls else None)} | {_f(_pct(rt, 50))} | "
                 f"{'; '.join(notes)} |")
    if any(mono for _, mono, *_ in data):
        L += ["", "Monolithic baseline (`./start.sh mono`, run on the build before the code review, separate 2-vCPU "
              "guest): the safety checks "
              "run as a thread inside the controller process, so a kill takes them down with it and a runaway "
              "loop leaves nothing that watches the heartbeat. There was no automatic detection: no alarm, "
              "the state stayed RUNNING while the motor stopped, and `interrupted_ms` grew for the whole 5 s "
              "observation window. The controller was restarted by an external operator script (standing in "
              "for a clinician noticing the pump) after at least 20 s without control-loop progress."]
    for mode, rows in jit:
        L += ["", f"Control-loop jitter, heparin 12 ml/h, {mode}, {len(rows)} runs "
              f"({rows[0].get('jitter_s', '')} s per phase; 1 kHz loop, |period error| in us):", ""]
        L.append("Windows in which the guardian counted a guest stall are dominated by the host pausing the "
                 "whole guest (the loop then sees one huge period and a burst of back-to-back ticks), so they "
                 "are shown separately. The histogram tops out at a >= 95 us bin.")
        L.append("")
        L.append("| CPU hog (loadgen, prio 19) | max (us) | p99 of 1 s windows, max (us) "
                 "| p99 from summed histogram (us) | mean (us) | late-period events |")
        L.append("|---|---|---|---|---|---|")
        for ph, label in (("off", "off, stall-free windows"), ("on", "on, stall-free windows")):
            cw, aw = _nums(rows, f"{ph}_clean_windows"), _nums(rows, f"{ph}_windows")
            if not cw:
                continue
            mx, hp = _nums(rows, f"{ph}_clean_max_us"), _nums(rows, f"{ph}_clean_hist_p99_us")
            mn = _nums(rows, f"{ph}_clean_mean_us")
            L.append(f"| {label} ({int(sum(cw))} of {int(sum(aw))} windows) | {_f(max(mx) if mx else None)} | - | "
                     f"{_p99(max(hp) if hp else None)} | {_f(statistics.mean(mn) if mn else None, 2)} | - |")
        for ph, label in (("off", "off, all windows"), ("on", "on, all windows")):
            mx, p9 = _nums(rows, f"{ph}_max_us"), _nums(rows, f"{ph}_p99_us")
            hp, mn = _nums(rows, f"{ph}_hist_p99_us"), _nums(rows, f"{ph}_mean_us")
            lt = _nums(rows, f"{ph}_late_events")
            L.append(f"| {label} | {_f(max(mx) if mx else None)} | {_p99(max(p9) if p9 else None)} | "
                     f"{_p99(max(hp) if hp else None)} | {_f(statistics.mean(mn) if mn else None, 2)} | "
                     f"{int(sum(lt)) if lt else '-'} |")
    for p in sorted(glob.glob(os.path.join(DOCS, "session_*.csv"))):
        slabel = os.path.basename(p)[8:-4].replace("_", " ")
        with open(p, newline="") as f:
            for r in csv.DictReader(f):
                L += ["", f"False-alarm check ({slabel}, whole session of {r.get('session_s')} s): "
                      f"{r.get('unsolicited_controller_lost')} CONTROLLER_LOST alarm(s) not explained by an "
                      f"injected controller fault ({r.get('controller_lost_alarms')} CONTROLLER_LOST alarms "
                      f"in total, {r.get('ctrl_faults_injected')} kill/hang faults injected)."]
                if r.get("sys_stalls", "") != "":
                    L += ["", f"Whole-guest stalls counted by the guardian over the same session: "
                          f"{r.get('sys_stalls')} ({r.get('sys_stalls_per_min')} per minute). "
                          f"`sys_stall_max_us` = {r.get('sys_stall_max_us')} us is the longest counted stall "
                          "since the guardian started, not per session."]
    if glob.glob(os.path.join(DOCS, "session_*.csv")):
        L += ["", "How stalls are counted, and why the control loop saw longer ones: the guardian counts a "
              "stall only when its own 1 ms tick arrives more than 3 ms late *and* the priority-62 hardware "
              "model advanced by less than half of that gap, i.e. only when the whole guest was paused. "
              "On the 2-vCPU guest the control loop's period errors reached 112-115 ms in a few 1 s windows "
              "while the longest counted stall was 63 ms. We read this (inference, not measured directly) as "
              "the host pausing one vCPU at a time as well: if the control loop's vCPU is paused while the "
              "hardware model keeps running on the other, the guardian rightly does not count it as a whole-"
              "guest stall. The tens-of-milliseconds errors fell in windows with a counted stall or in the "
              "partial window at the start of a phase (not used for the stall-free rows), but even the "
              "stall-free windows still contain isolated errors of up to about 3 ms. This nested VM therefore "
              "cannot support microsecond-level jitter claims; what the jitter trial does show is that the "
              "1 kHz loop kept running, and telemetry and commands stayed responsive, under the CPU hog."]
    block = "\n".join(L) + "\n"

    path = os.path.join(DOCS, "results.md")
    begin, end = "<!-- bench:begin -->", "<!-- bench:end -->"
    old = open(path).read() if os.path.exists(path) else "# SafeInfuse results\n\n"
    if begin in old and end in old:
        new = old[:old.index(begin) + len(begin)] + "\n" + block + old[old.index(end):]
    else:
        new = old.rstrip() + "\n\n" + begin + "\n" + block + end + "\n"
    with open(path, "w") as f:
        f.write(new)
    log(f"wrote {path}")


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7001)
    ap.add_argument("--n", type=int, default=30, help="repetitions per trial (default 30)")
    ap.add_argument("--n-jitter", type=int, default=None,
                    help="repetitions of the jitter trial (default: same as --n; each run is ~25 s)")
    ap.add_argument("--trials", default=",".join(ALL_TRIALS),
                    help="comma list from: " + ",".join(ALL_TRIALS) + " (name:N overrides --n)")
    ap.add_argument("--env", default="", help="environment line written to results.md")
    ap.add_argument("--mono", action="store_true",
                    help="label output as monolithic baseline (QNX side runs ./start.sh mono)")
    ap.add_argument("--timeout", type=float, default=5.0, help="seconds to wait for an alarm (default 5)")
    ap.add_argument("--settle", type=float, default=1.5, help="seconds of steady infusion before a fault")
    ap.add_argument("--hold-s", type=float, default=1.0, help="seconds to observe the pump after detection")
    ap.add_argument("--restart-timeout", type=float, default=10.0)
    ap.add_argument("--reset-timeout", type=float, default=15.0)
    ap.add_argument("--mono-wait", type=float, default=120.0,
                    help="monolithic: seconds to wait for the operator to restart a dead controller")
    ap.add_argument("--jitter-s", type=float, default=10.0, help="seconds per load phase (default 10)")
    ap.add_argument("--vtbi", type=float, default=50.0)
    ap.add_argument("--max-retries", type=int, default=5,
                    help="re-run a trial at most this often when an alarm fires before the fault")
    ap.add_argument("--slack", type=float, default=0.0,
                    help="extra seconds on every host-side wait, for a slow link (e.g. a tunnelled target)")
    ap.add_argument("--tag", default="",
                    help="label for this run's files, e.g. 'replica' -> docs/bench_<trial>_replica.csv "
                         "(keeps runs against different targets apart)")
    ap.add_argument("--summarize-only", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every event line")
    a = ap.parse_args()
    global TAG, SLACK
    SLACK = a.slack
    TAG = "_" + re.sub(r"[^A-Za-z0-9]+", "_", a.tag).strip("_") if a.tag else ""
    os.makedirs(DOCS, exist_ok=True)
    if a.summarize_only:
        summarize()
        return
    spec = [t.strip().split(":") for t in a.trials.split(",") if t.strip()]
    trials = [t[0] for t in spec]
    n_override = {t[0]: int(t[1]) for t in spec if len(t) > 1}
    bad = [t for t in trials if t not in TRIALS]
    if bad:
        ap.error(f"unknown trial(s): {bad}")

    mode = "monolithic" if a.mono else "isolated"
    run_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    L = Link(a.host, a.port, a.verbose)
    log(f"connected to {a.host}:{a.port}; mode={mode}; trials={trials}")
    total_spurious = []
    t_session = time.monotonic()
    L.stalls_start = (L.last or {}).get("sys_stalls")
    try:
        for name in trials:
            n = n_override.get(name, (a.n_jitter or a.n) if name == "jitter" else a.n)
            rows, path = [], csv_path(name, a.mono)
            log(f"== {name} x{n} ({mode})")
            for i in range(n):
                if not reset(L, a):
                    log(f"  {name}: could not reset the pump; stopping this trial after {i} runs")
                    break
                stalls0 = (L.last or {}).get("sys_stalls")
                spurious = []
                while True:
                    t_start = time.monotonic()
                    try:
                        r = TRIALS[name](L, a, i)
                    except Exception as e:  # keep going; one broken run must not lose the rest
                        r = {"pass": 0, "note": f"exception: {e!r}"}
                    if "retry" not in r:
                        break
                    spurious.append(r["retry"])
                    total_spurious.append((name, r["retry"]))
                    if len(spurious) >= a.max_retries or not reset(L, a):
                        r = {"pass": 0, "note": f"gave up after {len(spurious)} unrelated alarms"}
                        break
                r["prefault_alarms"] = len(spurious)
                stalls1 = (L.fresh() or {}).get("sys_stalls")
                if isinstance(stalls0, (int, float)) and isinstance(stalls1, (int, float)):
                    r["sys_stalls_during_run"] = int(stalls1 - stalls0)
                if spurious:
                    r["prefault_text"] = spurious[-1][:120]
                row = {"trial": name, "mode": mode, "run": i + 1, "run_at": run_at, "env": a.env,
                       "duration_s": round(time.monotonic() - t_start, 2)}
                if name == "jitter":
                    row["jitter_s"] = a.jitter_s
                row.update(r)
                rows.append(row)
                write_csv(path, rows)            # incremental: a crash keeps what was measured
                brief = {k: row.get(k) for k in ("latency_us", "state", "alarm", "interrupted_delta_ms",
                                                  "flow_min_ml_h", "on_max_us", "off_max_us", "pass", "note")
                         if row.get(k) not in (None, "")}
                log(f"  {name} {i + 1}/{n}: {brief}")
                if row.get("abort"):
                    raise SystemExit(row["abort"])
            log(f"  -> {path}")
        reset(L, a)
    except KeyboardInterrupt:
        log("interrupted; summarizing what was recorded")
    finally:
        try:
            L.send("load off")
        except SystemExit:
            pass
        L.close()
        write_session_stats(L, a, mode, run_at, time.monotonic() - t_session)
        if total_spurious:
            log(f"{len(total_spurious)} run(s) repeated because an unrelated alarm fired first")
        summarize()


if __name__ == "__main__":
    main()
