#!/usr/bin/env python3
"""TwinPump Arbiter C: IV line model + independent drive interlock (lease/fencing).

Spec: twin/SPEC.md v1. Python 3 stdlib only, single thread (selectors), 1 kHz loop.

UDP 0.0.0.0:9500   pump <-> C text protocol (HB / REQ -> ST)
TCP 0.0.0.0:9600   JSON lines telemetry (20 Hz, type "arbiter") + events + control lines.
Control lines: fault partition A|B, fault heal [A|B], fault mark, mode interlock|nointerlock,
               episode start <label>, episode end, status, reset
"""
import argparse
import json
import selectors
import socket
import sys
import time

PUMPS = ("A", "B")
TAU_S = 0.050
TICK_S = 0.001
TELEM_S = 0.050


def other(p):
    return "B" if p == "A" else "A"


def parse_kv(tokens):
    d = {}
    for t in tokens:
        if "=" in t:
            k, v = t.split("=", 1)
            d[k] = v
    return d


class Pump(object):
    def __init__(self, pid):
        self.id = pid
        self.addr = None
        self.role = "STANDBY"
        self.cmd = 0.0          # last cmd known (physical motor command)
        self.epoch = 0
        self.prog = None        # last prog seen (accepted HB)
        self.last_hb = None     # monotonic of last accepted HB
        self.last_seen = None   # monotonic of last HB incl. dropped (partition)
        self.drug = ""
        self.rate = 0.0
        self.vtbi = 0.0
        self.x = 0.0            # lag state (ml/h contributed to the line)
        self.counted = False
        self.epoch_stale = False
        self.stale_logged = False


class Arbiter(object):
    def __init__(self, lease_ms, interlock):
        self.lease_s = lease_ms / 1000.0
        self.lease_ms = lease_ms
        self.interlock = interlock
        self.t0 = time.monotonic()
        self.clients = {}       # sock -> {"in": bytes, "out": bytes}
        self.reset_state()

    # ------------------------------------------------------------------ state
    def reset_state(self):
        self.pumps = dict((p, Pump(p)) for p in PUMPS)
        self.owner = None
        self.epoch = 0
        self.deadline = 0.0
        self.owner_expired = 0
        self.cut = {"A": 0, "B": 0}
        self.partition = {"A": 0, "B": 0}
        self.order = {"drug": "none", "rate": 0.0, "vtbi": 0.0}
        self.line_flow = 0.0
        self.stale_total = 0
        self.ep = self.new_episode("none", None)
        self.ep["active"] = False

    def new_episode(self, label, t_fault):
        return {"label": label, "active": True, "t_fault": t_fault,
                "t_detect": None, "t_cut": None, "t_grant": None, "t_flow_restored": None,
                "no_delivery_ms": 0.0, "overdelivery_ms": 0.0, "dual_active_ms": 0.0,
                "stale_rejected": 0, "stale_hb": 0, "grant_to": None,
                "mode": self.mode_name()}

    def mode_name(self):
        return "interlock" if self.interlock else "nointerlock"

    def ms(self, t):
        return round((t - self.t0) * 1000.0, 3)

    def ep_rel(self, key):
        t = self.ep.get(key)
        tf = self.ep.get("t_fault")
        if t is None or tf is None:
            return None
        return round((t - tf) * 1000.0, 3)

    def episode_view(self):
        e = self.ep
        return {"label": e["label"], "active": e["active"], "mode": e["mode"],
                "detect_ms": self.ep_rel("t_detect"), "cut_ms": self.ep_rel("t_cut"),
                "grant_ms": self.ep_rel("t_grant"), "restored_ms": self.ep_rel("t_flow_restored"),
                "grant_to": e["grant_to"],
                "no_delivery_ms": round(e["no_delivery_ms"], 1),
                "overdelivery_ms": round(e["overdelivery_ms"], 1),
                "dual_active_ms": round(e["dual_active_ms"], 1),
                "stale_rejected": e["stale_rejected"], "stale_hb": e["stale_hb"],
                "lease_ms": self.lease_ms}

    # ------------------------------------------------------------------ output
    def broadcast(self, obj):
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        for s, c in list(self.clients.items()):
            c["out"] += line
            if len(c["out"]) > 4 * 1024 * 1024:
                self.drop_client(s)
            else:
                self.flush_client(s)

    def event(self, now, name, **kw):
        obj = {"type": "event", "t_ms": self.ms(now), "event": name}
        obj.update(kw)
        parts = [name] + ["%s=%s" % (k, v) for k, v in sorted(kw.items())]
        obj["text"] = " ".join(parts)
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
        self.broadcast(obj)

    def telemetry(self, now):
        pumps = {}
        for p, s in self.pumps.items():
            pumps[p] = {"role": s.role, "cmd": s.cmd, "epoch": s.epoch, "prog": s.prog,
                        "last_hb_age_ms": None if s.last_hb is None else round((now - s.last_hb) * 1000.0, 1),
                        "last_seen_age_ms": None if s.last_seen is None else round((now - s.last_seen) * 1000.0, 1),
                        "counted": int(s.counted), "flow": round(s.x, 3)}
        return {"type": "arbiter", "t_ms": self.ms(now), "owner": self.owner or "none",
                "epoch": self.epoch, "lease_left_ms": round(self.lease_left(now), 2),
                "owner_expired": self.owner_expired, "mode": self.mode_name(),
                "cut": dict(self.cut), "partition": dict(self.partition), "pumps": pumps,
                "line_flow": round(self.line_flow, 3), "order": dict(self.order),
                "stale_total": self.stale_total, "episode": self.episode_view()}

    def lease_left(self, now):
        if self.owner is None or self.owner_expired:
            return 0.0
        return max(0.0, (self.deadline - now) * 1000.0)

    # ------------------------------------------------------------------ lease
    def check_lease(self, now):
        if self.owner is None or self.owner_expired:
            return
        if now >= self.deadline:
            self.owner_expired = 1
            o = self.owner
            late = round((now - self.deadline) * 1000.0, 3)
            if self.ep["active"] and self.ep["t_detect"] is None:
                self.ep["t_detect"] = now
            self.event(now, "lease_expired", owner=o, epoch=self.epoch, late_ms=late)
            if self.interlock:
                self.cut[o] = 1
                self.pumps[o].x = 0.0
                if self.ep["active"] and self.ep["t_cut"] is None:
                    self.ep["t_cut"] = now
                self.event(now, "cut", pump=o, epoch=self.epoch)

    def grant(self, now, p, how):
        old = self.owner
        self.owner = p
        self.epoch += 1
        self.cut[p] = 0
        self.owner_expired = 0
        self.deadline = now + self.lease_s
        self.pumps[p].prog = None  # renewal needs prog advance from here on
        if self.ep["active"] and self.ep["t_grant"] is None and old is not None:
            self.ep["t_grant"] = now
            self.ep["grant_to"] = p
        self.event(now, "grant", pump=p, epoch=self.epoch, prev=old or "none", via=how)

    def reply(self, sock, addr, p):
        s = self.pumps[p]
        if p == self.owner and not self.cut[p]:
            you = "OWNER"
        elif self.interlock and (s.epoch_stale or
                                 (self.cut[p] and (s.role == "ACTIVE" or s.cmd > 0))):
            # stale epoch, or a cut pump that still claims to deliver -> must stop locally.
            # A cut pump already in STANDBY gets STANDBY so it can REQ a later grant.
            you = "FENCED"
        else:
            you = "STANDBY"
        msg = "ST owner=%s epoch=%d you=%s lease_left_ms=%.2f owner_expired=%d line_flow=%.3f order=%s:%g:%g" % (
            self.owner or "none", self.epoch, you, self.lease_left(time.monotonic()),
            self.owner_expired, self.line_flow, self.order["drug"] or "none",
            self.order["rate"], self.order["vtbi"])
        try:
            sock.sendto(msg.encode(), addr)
        except OSError:
            pass

    def on_udp(self, sock, data, addr, now):
        try:
            text = data.decode("ascii", "replace").strip()
        except Exception:
            return
        tok = text.split()
        if not tok:
            return
        kind = tok[0]
        kv = parse_kv(tok[1:])
        p = kv.get("id")
        if p not in self.pumps:
            return
        s = self.pumps[p]
        self.check_lease(now)
        try:
            ep = int(kv.get("epoch", "0"))
        except ValueError:
            return
        if kind == "HB":
            role = kv.get("role", "STANDBY")
            try:
                cmd = float(kv.get("cmd", "0"))
                prog = int(kv.get("prog", "0"))
            except ValueError:
                return
            # physical facts (the motor/line is physical, not networked)
            s.last_seen = now
            if self.partition[p]:
                # network partition: C never sees this HB as a lease message, no reply.
                # The physical motor command still drives the line model.
                s.cmd = cmd
                s.role = role
                return
            s.addr = addr
            s.last_hb = now
            s.drug = kv.get("drug", s.drug)
            try:
                s.rate = float(kv.get("rate", s.rate))
                s.vtbi = float(kv.get("vtbi", s.vtbi))
            except ValueError:
                pass
            s.epoch_stale = False
            stale = (self.owner is not None and ep < self.epoch)
            if stale and self.interlock:
                s.epoch_stale = True
                self.stale_total += 1
                if self.ep["active"]:
                    self.ep["stale_hb"] += 1
                if role == "ACTIVE" or cmd > 0:
                    if self.ep["active"]:
                        self.ep["stale_rejected"] += 1
                    if not s.stale_logged:
                        s.stale_logged = True
                        self.event(now, "stale_rejected", pump=p, hb_epoch=ep, epoch=self.epoch, cmd=cmd)
                # cmd ignored for the line; motor counted as 0 (interlock). keep physical value for telemetry.
                s.cmd = cmd
                s.role = role
                s.epoch = ep
                s.prog = prog
                self.reply(sock, addr, p)
                return
            s.stale_logged = False
            prev_role = s.role
            s.cmd = cmd
            s.role = role
            s.epoch = ep
            if self.owner is None and self.epoch == 0 and role == "ACTIVE" and ep == 1:
                s.prog = prog
                self.epoch = 0
                self.grant(now, p, "initial")
            elif p == self.owner and ep == self.epoch:
                if (role == "ACTIVE" and not self.owner_expired and not self.cut[p]
                        and s.prog is not None and prog > s.prog):
                    self.deadline = now + self.lease_s
                s.prog = prog
            else:
                s.prog = prog
            if prev_role != role:
                self.event(now, "role", pump=p, role=role, epoch=ep)
            if self.owner == p and (s.rate > 0 or s.drug):
                if s.rate > 0:
                    self.order = {"drug": s.drug or "none", "rate": s.rate, "vtbi": s.vtbi}
            self.reply(sock, addr, p)
        elif kind == "REQ":
            if self.partition[p]:
                return
            s.addr = addr
            s.epoch_stale = False
            ok_cut = self.cut.get(self.owner, 0) if self.owner else 1
            if (self.owner is not None and p != self.owner and self.owner_expired
                    and ep == self.epoch + 1 and (ok_cut or not self.interlock)):
                self.grant(now, p, "req")
            elif self.owner is None and self.epoch > 0 and ep == self.epoch + 1:
                self.grant(now, p, "req")
            self.reply(sock, addr, p)

    # ------------------------------------------------------------------ line model
    def tick(self, now, dt):
        self.check_lease(now)
        a = min(1.0, dt / TAU_S)
        n_counted = 0
        flow = 0.0
        for p, s in self.pumps.items():
            if self.interlock:
                counted = (p == self.owner and not self.cut[p] and not self.owner_expired
                           and s.role == "ACTIVE" and not s.epoch_stale)
            else:
                counted = (s.role == "ACTIVE")
            s.counted = counted
            if counted:
                s.x += (s.cmd - s.x) * a
                if s.cmd > 0:
                    n_counted += 1
            else:
                if self.interlock:
                    s.x = 0.0          # drive interlock: contributes 0 from this instant
                else:
                    s.x += (0.0 - s.x) * a
            flow += s.x
        self.line_flow = flow
        e = self.ep
        if e["active"] and e["t_fault"] is not None:
            dms = dt * 1000.0
            rate = self.order["rate"]
            if rate > 0:
                if flow < 0.5 * rate:
                    e["no_delivery_ms"] += dms
                if flow > 1.5 * rate:
                    e["overdelivery_ms"] += dms
                if (e["t_grant"] is not None and e["t_flow_restored"] is None and flow >= 0.9 * rate):
                    e["t_flow_restored"] = now
                    self.event(now, "flow_restored", flow=round(flow, 2),
                               restored_ms=self.ep_rel("t_flow_restored"))
            if n_counted >= 2:
                e["dual_active_ms"] += dms

    # ------------------------------------------------------------------ TCP
    def drop_client(self, s):
        try:
            self.sel.unregister(s)
        except Exception:
            pass
        try:
            s.close()
        except Exception:
            pass
        self.clients.pop(s, None)

    def flush_client(self, s):
        c = self.clients.get(s)
        if not c or not c["out"]:
            return
        try:
            n = s.send(c["out"])
            c["out"] = c["out"][n:]
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            self.drop_client(s)

    def control(self, s, line, now):
        tok = line.strip().split()
        if not tok:
            return
        cmd = " ".join(tok)
        ok = True
        if tok[0] == "fault" and len(tok) >= 2:
            if tok[1] == "partition" and len(tok) >= 3 and tok[2] in PUMPS:
                self.partition[tok[2]] = 1
                self.event(now, "partition", pump=tok[2])
            elif tok[1] == "heal":
                targets = [tok[2]] if len(tok) >= 3 and tok[2] in PUMPS else list(PUMPS)
                for p in targets:
                    self.partition[p] = 0
                self.event(now, "heal", pumps=",".join(targets))
            elif tok[1] == "mark":
                self.ep["t_fault"] = now
                self.event(now, "fault_mark", label=self.ep["label"])
            else:
                ok = False
        elif tok[0] == "mode" and len(tok) >= 2 and tok[1] in ("interlock", "nointerlock"):
            self.interlock = (tok[1] == "interlock")
            self.event(now, "mode", mode=self.mode_name())
        elif tok[0] == "episode" and len(tok) >= 2 and tok[1] == "start":
            label = " ".join(tok[2:]) or "episode"
            self.ep = self.new_episode(label, now)
            self.event(now, "episode_start", label=label, mode=self.mode_name())
        elif tok[0] == "episode" and len(tok) >= 2 and tok[1] == "end":
            self.ep["active"] = False
            out = {"type": "episode", "t_ms": self.ms(now)}
            out.update(self.episode_view())
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
            self.broadcast(out)
        elif tok[0] == "status":
            self.broadcast(self.telemetry(now))
        elif tok[0] == "reset":
            self.reset_state()
            self.event(now, "reset")
        else:
            ok = False
        ack = {"type": "ack", "cmd": cmd, "ok": ok}
        if s in self.clients:
            self.clients[s]["out"] += (json.dumps(ack) + "\n").encode()
            self.flush_client(s)

    # ------------------------------------------------------------------ main loop
    def run(self, udp_port, tcp_port):
        self.sel = selectors.DefaultSelector()
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            u.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except OSError:
            pass
        u.bind(("0.0.0.0", udp_port))
        u.setblocking(False)
        t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        t.bind(("0.0.0.0", tcp_port))
        t.listen(8)
        t.setblocking(False)
        self.sel.register(u, selectors.EVENT_READ, "udp")
        self.sel.register(t, selectors.EVENT_READ, "listen")
        now = time.monotonic()
        self.event(now, "start", udp=udp_port, tcp=tcp_port, lease_ms=self.lease_ms, mode=self.mode_name())
        last_tick = now
        next_tick = now + TICK_S
        next_tel = now + TELEM_S
        while True:
            timeout = max(0.0, next_tick - time.monotonic())
            for key, _ in self.sel.select(timeout):
                tag = key.data
                if tag == "udp":
                    for _i in range(256):
                        try:
                            data, addr = u.recvfrom(2048)
                        except (BlockingIOError, InterruptedError):
                            break
                        except OSError:
                            break
                        self.on_udp(u, data, addr, time.monotonic())
                elif tag == "listen":
                    try:
                        cs, caddr = t.accept()
                    except OSError:
                        continue
                    cs.setblocking(False)
                    cs.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.clients[cs] = {"in": b"", "out": b""}
                    self.sel.register(cs, selectors.EVENT_READ, "client")
                    self.event(time.monotonic(), "client_connected", peer="%s:%d" % caddr, n=len(self.clients))
                else:
                    cs = key.fileobj
                    try:
                        data = cs.recv(4096)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        data = b""
                    if not data:
                        self.drop_client(cs)
                        continue
                    c = self.clients[cs]
                    c["in"] += data
                    while b"\n" in c["in"]:
                        line, c["in"] = c["in"].split(b"\n", 1)
                        self.control(cs, line.decode("utf-8", "replace"), time.monotonic())
                        if cs not in self.clients:
                            break
            now = time.monotonic()
            if now >= next_tick:
                dt = min(now - last_tick, 0.05)
                last_tick = now
                self.tick(now, dt)
                next_tick += TICK_S
                if next_tick < now:
                    next_tick = now + TICK_S
            if now >= next_tel:
                next_tel += TELEM_S
                if next_tel < now:
                    next_tel = now + TELEM_S
                if self.clients:
                    self.broadcast(self.telemetry(now))
                for cs in list(self.clients):
                    self.flush_client(cs)


def main():
    ap = argparse.ArgumentParser(description="TwinPump arbiter C (line + interlock)")
    ap.add_argument("--lease-ms", type=float, default=50.0)
    ap.add_argument("--udp-port", type=int, default=9500)
    ap.add_argument("--tcp-port", type=int, default=9600)
    ap.add_argument("--no-interlock", action="store_true", help="baseline: no lease fencing (split-brain demo)")
    a = ap.parse_args()
    arb = Arbiter(a.lease_ms, not a.no_interlock)
    try:
        arb.run(a.udp_port, a.tcp_port)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
