#!/usr/bin/env python3
"""Send a shell command to the QNX serial console and print what comes back.
usage: sercmd.py "<command>" [seconds_to_read]"""
import socket, sys, time, os
sock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output", "ser.sock")
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(sock_path)
s.settimeout(0.2)
wait = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
s.sendall((sys.argv[1] + "\r\n").encode())
end = time.time() + wait
buf = b""
while time.time() < end:
    try:
        d = s.recv(65536)
        if d: buf += d
    except socket.timeout:
        pass
s.close()
sys.stdout.write(buf.decode("utf-8", "replace"))
