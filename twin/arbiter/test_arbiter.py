#!/usr/bin/env python3
"""End-to-end test: arbiter.py + two fake_pump.py on 127.0.0.1. Run: python3 test_arbiter.py"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def _free_port(kind):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    n = s.getsockname()[1]
    s.close()
    return n


UDP, TCP = _free_port(socket.SOCK_DGRAM), _free_port(socket.SOCK_STREAM)
LEASE = 50.0
RESULTS = []


class Proc(object):
    def __init__(self, args):
        self.p = subprocess.Popen([PY, "-u"] + args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, cwd=HERE, text=True, bufsize=1)
        self.lines = []
        threading.Thread(target=self._rd, daemon=True).start()

    def _rd(self):
        for line in self.p.stdout:
            try:
                self.lines.append(json.loads(line))
            except ValueError:
                self.lines.append({"raw": line.rstrip()})

    def send(self, s):
        self.p.stdin.write(s + "\n")
        self.p.stdin.flush()

    def events(self, ev):
        return [d for d in self.lines if d.get("ev") == ev]

    def kill(self):
        try:
            self.p.kill()
            self.p.wait(2)
        except Exception:
            pass


class Ctl(object):
    def __init__(self):
        for _ in range(50):
            try:
                self.s = socket.create_connection(("127.0.0.1", TCP), timeout=2)
                break
            except OSError:
                time.sleep(0.05)
        self.buf = b""
        self.tel = None
        self.msgs = []
        self.lock = threading.Lock()
        threading.Thread(target=self._rd, daemon=True).start()

    def _rd(self):
        self.s.settimeout(None)
        while True:
            try:
                d = self.s.recv(65536)
            except OSError:
                return
            if not d:
                return
            self.buf += d
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                o = json.loads(line)
                with self.lock:
                    if o.get("type") == "arbiter":
                        self.tel = o
                    else:
                        self.msgs.append(o)

    def send(self, line):
        self.s.sendall((line + "\n").encode())

    def wait_type(self, typ, timeout=2.0):
        t_end = time.time() + timeout
        while time.time() < t_end:
            with self.lock:
                for m in self.msgs:
                    if m.get("type") == typ:
                        self.msgs.remove(m)
                        return m
            time.sleep(0.01)
        raise AssertionError("no %s message" % typ)

    def wait_tel(self, pred, timeout=2.0, what="condition"):
        t_end = time.time() + timeout
        while time.time() < t_end:
            t = self.tel
            if t is not None and pred(t):
                return t
            time.sleep(0.01)
        raise AssertionError("timeout waiting for %s; last=%s" % (what, json.dumps(self.tel)))


def setup(nointerlock=False):
    args = ["arbiter.py", "--udp-port", str(UDP), "--tcp-port", str(TCP), "--lease-ms", str(LEASE)]
    if nointerlock:
        args.append("--no-interlock")
    arb = Proc(args)
    time.sleep(0.3)
    ctl = Ctl()
    a = Proc(["fake_pump.py", "--id", "A", "--role", "ACTIVE", "--port", str(UDP)])
    b = Proc(["fake_pump.py", "--id", "B", "--role", "STANDBY", "--port", str(UDP)])
    ctl.wait_tel(lambda t: t["owner"] == "A" and t["line_flow"] > 95 and t["pumps"]["B"]["epoch"] == 1,
                 3.0, "A owner, steady flow")
    time.sleep(0.3)
    return arb, ctl, a, b


def episode(ctl, label, inject, hold_s=0.8):
    ctl.send("episode start " + label)
    ctl.wait_type("ack")
    t_inj = time.monotonic()
    inject()
    time.sleep(hold_s)
    ctl.send("episode end")
    ep = ctl.wait_type("episode")
    return ep, t_inj


def report(name, ep, extra=None):
    keys = ["mode", "detect_ms", "cut_ms", "grant_ms", "grant_to", "restored_ms", "no_delivery_ms",
            "overdelivery_ms", "dual_active_ms", "stale_rejected"]
    row = dict((k, ep.get(k)) for k in keys)
    if extra:
        row.update(extra)
    RESULTS.append((name, row))
    print("%-22s %s" % (name, json.dumps(row)))


def scenario(name, fn, nointerlock=False):
    procs = setup(nointerlock)
    try:
        fn(*procs)
        print("PASS", name)
        return True
    except AssertionError as e:
        print("FAIL", name, e)
        return False
    finally:
        for p in (procs[2], procs[3], procs[0]):
            p.kill()
        time.sleep(0.2)


def t_ctrl_death(arb, ctl, a, b):
    ep, _ = episode(ctl, "ctrl_death", lambda: a.send("die"))
    report("1 ctrl_death", ep)
    assert ep["grant_to"] == "B", ep
    assert ep["detect_ms"] <= LEASE + 15, ep
    assert ep["grant_ms"] <= LEASE + 25, ep
    assert ep["cut_ms"] <= ep["grant_ms"], ep
    assert ep["dual_active_ms"] == 0 and ep["overdelivery_ms"] == 0, ep
    assert ep["restored_ms"] is not None, ep
    t = ctl.wait_tel(lambda t: t["owner"] == "B", 1.0, "B owner")
    assert t["pumps"]["A"]["role"] == "STANDBY", t


def t_freeze(arb, ctl, a, b):
    ep, _ = episode(ctl, "freeze", lambda: a.send("freeze 300"), hold_s=1.0)
    report("2 freeze_resume", ep)
    assert ep["grant_to"] == "B", ep
    assert ep["stale_rejected"] >= 1, ep
    assert ep["dual_active_ms"] == 0 and ep["overdelivery_ms"] == 0, ep
    assert a.events("fenced"), "A never FENCED"
    t = ctl.wait_tel(lambda t: t["pumps"]["A"]["role"] == "STANDBY" and t["pumps"]["A"]["epoch"] == 2,
                     1.0, "A standby epoch2")
    assert t["owner"] == "B" and t["cut"]["A"] == 1


def partition(ctl, a, b, nointerlock):
    ep, t_inj = episode(ctl, "partition_A" + ("_nointerlock" if nointerlock else ""),
                        lambda: ctl.send("fault partition A"))
    fs = a.events("failsilent")
    assert fs, "A did not fail-silent"
    stop_ms = (fs[0]["t"] - t_inj) * 1000.0
    return ep, stop_ms


def t_partition(arb, ctl, a, b):
    ep, stop_ms = partition(ctl, a, b, False)
    report("3 partition", ep, {"A_selfstop_ms": round(stop_ms, 1)})
    assert stop_ms <= 100 + 30, stop_ms
    assert ep["grant_to"] == "B" and ep["dual_active_ms"] == 0, ep
    ctl.send("fault heal")
    t = ctl.wait_tel(lambda t: t["pumps"]["A"]["epoch"] == 2 and t["pumps"]["A"]["role"] == "STANDBY"
                     and (t["pumps"]["A"]["last_hb_age_ms"] or 999) < 20, 1.0, "A rejoined standby")
    assert t["owner"] == "B"


def t_partition_baseline(arb, ctl, a, b):
    ep, stop_ms = partition(ctl, a, b, True)
    report("4 partition_nointerl", ep, {"A_selfstop_ms": round(stop_ms, 1)})
    assert ep["mode"] == "nointerlock"
    assert ep["dual_active_ms"] > 0, ep


def t_hang(arb, ctl, a, b):
    ep, _ = episode(ctl, "hang_ctrl", lambda: a.send("hang"))
    report("5 hang_ctrl", ep)
    assert ep["grant_to"] == "B" and ep["grant_ms"] <= LEASE + 25, ep
    assert ep["dual_active_ms"] == 0, ep


def t_double_failover(arb, ctl, a, b):
    ep1, _ = episode(ctl, "freeze_A", lambda: a.send("freeze 300"), hold_s=1.0)
    assert ep1["grant_to"] == "B", ep1
    ctl.wait_tel(lambda t: t["pumps"]["A"]["role"] == "STANDBY" and t["pumps"]["A"]["epoch"] == 2,
                 1.0, "A standby epoch2")
    ep, _ = episode(ctl, "freeze_B_after", lambda: b.send("freeze 300"), hold_s=1.0)
    report("6 second_failover", ep)
    assert ep["grant_to"] == "A" and ep["grant_ms"] <= LEASE + 25, ep
    assert ep["dual_active_ms"] == 0 and ep["overdelivery_ms"] == 0, ep
    t = ctl.wait_tel(lambda t: t["owner"] == "A" and t["epoch"] == 3 and t["line_flow"] > 90, 1.0, "A owner e3")


def t_freeze_baseline(arb, ctl, a, b):
    ep, _ = episode(ctl, "freeze_nointerlock", lambda: a.send("freeze 300"), hold_s=1.0)
    report("(4b) freeze_nointerl", ep)
    assert ep["dual_active_ms"] > 0, ep


if __name__ == "__main__":
    ok = True
    ok &= scenario("ctrl_death", t_ctrl_death)
    ok &= scenario("freeze", t_freeze)
    ok &= scenario("partition", t_partition)
    ok &= scenario("partition_nointerlock", t_partition_baseline, nointerlock=True)
    ok &= scenario("hang_ctrl", t_hang)
    ok &= scenario("second_failover", t_double_failover)
    ok &= scenario("freeze_nointerlock", t_freeze_baseline, nointerlock=True)
    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)
