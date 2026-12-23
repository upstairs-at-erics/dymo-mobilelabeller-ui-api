#!/usr/bin/env python3
"""Read-only follow-up: query status on MLS CmdPort (ch 2) and see whether
replies to commands sent on MLS DataPort (ch 3) come back on ch 2.
Only sends ESC A [param], ESC V. No print/feed."""
import socket, time

ADDR = "F8:5A:00:00:58:01"

def fmt(d):
    if not d: return "(nothing)"
    return f"{len(d)} bytes | " + " ".join(f"{b:02x}" for b in d) + " | " + "".join(chr(b) if 32 <= b < 127 else "." for b in d)

def rd(sock, secs):
    buf = bytearray(); end = time.monotonic() + secs
    while True:
        left = end - time.monotonic()
        if left <= 0: break
        sock.settimeout(left)
        try: c = sock.recv(4096)
        except socket.timeout: break
        except OSError as e: print("   read error", e); break
        if not c: print("   remote closed"); break
        buf += c; end = min(end, time.monotonic() + 1.0)
    return bytes(buf)

def conn(ch):
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    s.settimeout(15); s.connect((ADDR, ch)); return s

cmd = conn(2); print("ch2 connected")
for label, q in [("ESC A", b"\x1bA"), ("ESC A 00", b"\x1bA\x00"), ("ESC A 01", b"\x1bA\x01"), ("ESC V", b"\x1bV")]:
    cmd.sendall(q); print(f"ch2 <- {label}: {fmt(rd(cmd, 3))}")
try:
    data = conn(3); print("ch3 connected")
    for label, q in [("ESC A", b"\x1bA"), ("ESC V", b"\x1bV")]:
        data.sendall(q)
        print(f"ch3 <- {label}: reply on ch3: {fmt(rd(data, 3))}")
        print(f"                  reply on ch2: {fmt(rd(cmd, 1.5))}")
    data.close()
except OSError as e:
    print("ch3 connect failed:", e)
cmd.close()
