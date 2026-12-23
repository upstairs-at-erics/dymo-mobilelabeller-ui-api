#!/usr/bin/env python3
"""Read-only RFCOMM probe for the DYMO MobileLabeler.

Connects to MLS CmdPort (channel 2) and MLS DataPort (channel 3), listens for
any spontaneous data, then sends only read-only DYMO status queries:
  ESC A  (1b 41) status
  ESC V  (1b 56) firmware/model revision
  ESC @  (1b 40) reset (no tape feed on DYMO), followed by ESC A
Never sends print, raster or feed commands.
"""
import argparse
import socket
import sys
import time

ADDR = "F8:5A:00:00:58:01"
CHANNELS = {2: "MLS CmdPort", 3: "MLS DataPort"}
QUERIES = [
    ("ESC A", b"\x1bA"),
    ("ESC V", b"\x1bV"),
    ("ESC @ + ESC A", b"\x1b@\x1bA"),
]


def fmt(data: bytes) -> str:
    if not data:
        return "(nothing)"
    hexs = " ".join(f"{b:02x}" for b in data)
    asc = "".join(chr(b) if 32 <= b < 127 else "." for b in data)
    return f"{len(data)} bytes | hex: {hexs} | ascii: {asc}"


def read_for(sock, seconds: float) -> bytes:
    buf = bytearray()
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            break
        sock.settimeout(left)
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        except OSError as e:
            print(f"    read error: {e}")
            break
        if not chunk:
            print("    remote closed the connection")
            break
        buf += chunk
        # keep listening a little longer for trailing bytes
        end = min(end, time.monotonic() + 1.0)
    return bytes(buf)


def probe(channel: int, listen: float, wait: float, send: bool) -> None:
    name = CHANNELS.get(channel, "?")
    print(f"\n=== Channel {channel} ({name}) ===")
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    s.settimeout(15)
    t0 = time.monotonic()
    try:
        s.connect((ADDR, channel))
    except OSError as e:
        print(f"  connect FAILED after {time.monotonic()-t0:.1f}s: {e}")
        s.close()
        return
    print(f"  connected in {time.monotonic()-t0:.1f}s")
    try:
        print(f"  spontaneous data ({listen:.0f}s listen): {fmt(read_for(s, listen))}")
        if send:
            for label, q in QUERIES:
                try:
                    s.sendall(q)
                except OSError as e:
                    print(f"  {label}: send failed: {e}")
                    break
                resp = read_for(s, wait)
                print(f"  {label} ({q.hex(' ')}) -> {fmt(resp)}")
    finally:
        s.close()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-c", "--channel", type=int, action="append", help="channel(s) to probe (default 2 and 3)")
    p.add_argument("--listen", type=float, default=3.0, help="seconds to listen after connecting")
    p.add_argument("--wait", type=float, default=3.0, help="seconds to wait for each reply")
    p.add_argument("--no-send", action="store_true", help="only listen, send nothing")
    a = p.parse_args()
    print(f"DYMO MobileLabeler {ADDR} - read-only probe")
    for ch in a.channel or [2, 3]:
        probe(ch, a.listen, a.wait, not a.no_send)
        time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
