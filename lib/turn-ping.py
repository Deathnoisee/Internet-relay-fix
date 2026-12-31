#!/usr/bin/env python3
"""How far away is a TURN/STUN server over UDP? No account needed.   python3 turn-ping.py [host] [port]
Try ports 3478 and 53, and put the one with more answering source ports in turn.env.
Run it at 21:00 and compare with 15:00. A few ms = the server is in Algiers; 60+ ms or losses = it is in Europe.
Many source ports may get no answer at all (seen on turn.cloudflare.com); the bridge picks one that does."""
import os, select, socket, struct, sys, time

host, port = (sys.argv[1] if len(sys.argv) > 1 else "turn.cloudflare.com"), int(sys.argv[2]) if len(sys.argv) > 2 else 3478
ip = socket.gethostbyname(host)


def ask(s):
    tid = os.urandom(12)
    s.send(struct.pack("!HHI", 1, 0, 0x2112A442) + tid)          # STUN Binding request
    return tid


socks, good = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(96)], set()
for s in socks:
    s.connect((ip, port))
for _ in range(3):
    for s in socks:
        ask(s)
    end = time.monotonic() + 0.7
    while (left := end - time.monotonic()) > 0:
        for s in select.select(socks, [], [], left)[0]:
            try:
                m = s.recv(2048)
                if m[:2] == b"\x01\x01" and m[4:8] == b"\x21\x12\xa4\x42":   # really STUN, not a hijacked DNS reply
                    good.add(s)
            except OSError:
                pass
print(f"{host} -> {ip}: {len(good)} of {len(socks)} source ports answered", end="")
if not good:
    sys.exit(". Unreachable from here.")

s, rtt, n = good.pop(), [], 100
for _ in range(n):
    t, tid = time.monotonic(), ask(s)
    while (left := t + 0.5 - time.monotonic()) > 0:
        s.settimeout(left)
        try:
            if s.recv(2048)[8:20] == tid:
                rtt.append((time.monotonic() - t) * 1000)
                break
        except OSError:
            break
    time.sleep(0.05)
rtt.sort()
print(f"; on one of them {n - len(rtt)}% lost", end="")
print(f", median {rtt[len(rtt) // 2]:.1f} ms, p95 {rtt[int(len(rtt) * .95)]:.1f} ms, max {rtt[-1]:.1f} ms" if rtt else "")
