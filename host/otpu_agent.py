"""Guest-side XDMA agent for openTPU.

The openTPU host stack is Linux-only: it opens ``/dev/xdma0_user``, ``_h2c_0`` and
``_c2h_0`` and mmaps BAR0. On this stand the card sits in the Windows guest, so
this agent holds those three handles open (one process, not one per transfer) and
serves the four primitives a transport needs over one TCP connection:

    reg_read(off)            reg_write(off, val)      reg_read_many(offs)
    mem_read(ch, off, n)     mem_write(ch, off, data) poll(off, mask, val, to)

It connects *out* to the Linux host, which is the direction this stand allows
(the guest reaches 192.168.3.13; nothing listens on the guest). One connection
carries request/response both ways.

Polling is served here on purpose: a register read on an open handle costs ~8 us
locally, while a network round trip costs hundreds. ``POLL`` spins on the guest
and replies once, so a model run's wait costs one round trip instead of
thousands.

Run (the launcher passes the device base path):
    python otpu_agent.py --host 192.168.3.13 --port 9555 --dev "\\\\?\\pci#..."
"""
from __future__ import annotations

import argparse
import ctypes
import socket
import struct
import sys
import time
from ctypes import wintypes

MAGIC = b"OTP1"
OP_PING, OP_REG_READ, OP_REG_WRITE, OP_REG_READ_MANY = 1, 2, 3, 4
OP_MEM_READ, OP_MEM_WRITE, OP_POLL = 5, 6, 7

GENERIC_READ, GENERIC_WRITE, OPEN_EXISTING = 0x80000000, 0x40000000, 3
FILE_SHARE_RW = 0x00000003
DMA_CHUNK = 8 << 20            # the driver's per-call ceiling (measured: 8 MiB ok, 16 fails)

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = wintypes.HANDLE
k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong,
                                 ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.CloseHandle.argtypes = [wintypes.HANDLE]


def _check(ok, what: str) -> None:
    if not ok:
        raise OSError(ctypes.get_last_error(), what)


def open_dev(path: str, write: bool):
    h = k32.CreateFileW(path, GENERIC_READ | (GENERIC_WRITE if write else 0), FILE_SHARE_RW,
                        None, OPEN_EXISTING, 0, None)
    if h == wintypes.HANDLE(-1).value or not h:
        raise OSError(ctypes.get_last_error(), f"CreateFileW {path}")
    return h


def _seek(h, off: int) -> None:
    _check(k32.SetFilePointerEx(h, ctypes.c_longlong(off),
                                ctypes.byref(ctypes.c_longlong()), 0), "SetFilePointerEx")


def dev_read(h, off: int, n: int) -> bytes:
    _seek(h, off)
    buf = ctypes.create_string_buffer(n)
    got = wintypes.DWORD()
    _check(k32.ReadFile(h, buf, n, ctypes.byref(got), None), "ReadFile")
    if got.value != n:
        raise OSError(0, f"short read {got.value}/{n} at {off:#x}")
    return buf.raw[:n]


def dev_write(h, off: int, data: bytes) -> None:
    _seek(h, off)
    put = wintypes.DWORD()
    _check(k32.WriteFile(h, data, len(data), ctypes.byref(put), None), "WriteFile")
    if put.value != len(data):
        raise OSError(0, f"short write {put.value}/{len(data)} at {off:#x}")


class Card:
    def __init__(self, base: str):
        self.user = open_dev(base + r"\user", write=True)
        self.h2c = open_dev(base + r"\h2c_0", write=True)
        self.c2h = open_dev(base + r"\c2h_0", write=False)

    # ---- registers
    def reg_read(self, off: int) -> int:
        return struct.unpack("<I", dev_read(self.user, off, 4))[0]

    def reg_write(self, off: int, val: int) -> None:
        dev_write(self.user, off, struct.pack("<I", val & 0xFFFFFFFF))

    # ---- memory
    def mem_read(self, ch: int, off: int, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            k = min(DMA_CHUNK, n - len(out))
            out += dev_read(self.c2h, off + len(out), k)
        return bytes(out)

    def mem_write(self, ch: int, off: int, data: bytes) -> None:
        pos = 0
        while pos < len(data):
            k = min(DMA_CHUNK, len(data) - pos)
            dev_write(self.h2c, off + pos, data[pos:pos + k])
            pos += k

    def poll(self, off: int, mask: int, val: int, timeout: float) -> int:
        """Spin on the guest (~8 us per read) and reply once: the network round trip
        is paid per poll, not per read."""
        t0 = time.perf_counter()
        while True:
            v = self.reg_read(off)
            if (v & mask) == val:
                return v
            if time.perf_counter() - t0 > timeout:
                return v
            time.sleep(0.00002)


def _recv(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf += chunk
    return buf


def serve(card: Card, sock: socket.socket) -> None:
    while True:
        if _recv(sock, 4) != MAGIC:
            raise ConnectionError("bad magic")
        op = _recv(sock, 1)[0]
        if op == OP_PING:
            sock.sendall(b"\x00PONG")
        elif op == OP_REG_READ:
            off = struct.unpack("<I", _recv(sock, 4))[0]
            sock.sendall(b"\x00" + struct.pack("<I", card.reg_read(off)))
        elif op == OP_REG_WRITE:
            off, val = struct.unpack("<II", _recv(sock, 8))
            card.reg_write(off, val)
            sock.sendall(b"\x00")
        elif op == OP_REG_READ_MANY:
            n = struct.unpack("<H", _recv(sock, 2))[0]
            offs = struct.unpack(f"<{n}I", _recv(sock, 4 * n))
            sock.sendall(b"\x00" + struct.pack(f"<{n}I", *[card.reg_read(o) for o in offs]))
        elif op == OP_MEM_READ:
            ch, off, n = struct.unpack("<BIQ", _recv(sock, 13))
            sock.sendall(b"\x00" + card.mem_read(ch, off, n))
        elif op == OP_MEM_WRITE:
            ch, off, n = struct.unpack("<BIQ", _recv(sock, 13))
            card.mem_write(ch, off, _recv(sock, n))
            sock.sendall(b"\x00")
        elif op == OP_POLL:
            off, mask, val, to = struct.unpack("<IIII", _recv(sock, 16))
            sock.sendall(b"\x00" + struct.pack("<I", card.poll(off, mask, val, to / 1000.0)))
        else:
            sock.sendall(b"\x01")
            raise ConnectionError(f"bad op {op}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="XDMA agent for openTPU")
    ap.add_argument("--host", required=True, help="Linux host to connect back to")
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument("--dev", required=True, help=r"device base path (\?\pci#...#{guid})")
    ap.add_argument("--retry", type=float, default=600.0)
    ap.add_argument("--sessions", type=int, default=0, help="0: reconnect forever")
    args = ap.parse_args(argv)

    card = Card(args.dev)
    print(f"agent: user/h2c/c2h open, ID={card.reg_read(0x00):#010x}", flush=True)

    served = 0
    while args.sessions == 0 or served < args.sessions:
        t0 = time.time()
        s = None
        while s is None:
            try:
                s = socket.create_connection((args.host, args.port), timeout=10)
            except OSError as e:
                if time.time() - t0 > args.retry:
                    print(f"agent: cannot reach {args.host}:{args.port}: {e}", flush=True)
                    return 1
                time.sleep(1)
        # The protocol is small request/response messages: Nagle would hold a reply
        # waiting for an ACK, and the host's next request is small too. With it on,
        # a register read costs a timer tick (~10 ms) instead of a round trip.
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for opt, val in ((socket.SO_RCVBUF, 4 << 20), (socket.SO_SNDBUF, 4 << 20)):
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, val)
            except OSError:
                pass
        s.settimeout(None)
        print("agent: connected", flush=True)
        try:
            serve(card, s)
            print("agent: session ended cleanly", flush=True)
        except (ConnectionError, OSError) as e:
            print(f"agent: session ended: {e}", flush=True)
        finally:
            s.close()
        served += 1
        if args.sessions == 0:
            time.sleep(0.5)          # the next session's listener may not be up yet
    return 0


if __name__ == "__main__":
    sys.exit(main())
