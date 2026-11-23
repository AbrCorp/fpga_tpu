"""Linux-side transport for a card that lives in the Windows guest.

openTPU's host stack wants ``/dev/xdma0_{user,h2c_0,c2h_0}``. On this stand the card
is in the DTB (a Windows machine), so ``host/otpu_agent.py`` runs there holding those
handles open and connects *out* to this host; this module accepts that connection
and presents the same four primitives ``XdmaTransport`` does.

That is enough for the whole host stack: ``Board``, ``BoardBackend``, ``otpu-chat
--backend board`` only ever call ``reg_read`` / ``reg_write`` / ``reg_read_many`` /
``mem_read`` / ``mem_write`` / ``poll`` on the transport.

    # guest:  C:\\xdma\\py\\python.exe C:\\xdma\\otpu_agent.py --host 192.168.3.13 --port 9555 --dev ...
    # linux:  venv/bin/python host/bridge_transport.py --port 9555 --check
"""
from __future__ import annotations

import argparse
import socket
import struct
import threading
import time

import numpy as np

MAGIC = b"OTP1"
OP_PING, OP_REG_READ, OP_REG_WRITE, OP_REG_READ_MANY = 1, 2, 3, 4
OP_MEM_READ, OP_MEM_WRITE, OP_POLL = 5, 6, 7

BEAT = 64
BASE = (0x0000_0000, 0x8000_0000)
DMA_CHUNK = 8 << 20


class BridgeTransport:
    """The card over the guest agent's socket (see host/otpu_agent.py).

    ``threaded``/``streams`` are off: every call is synchronous, which keeps the
    protocol simple and avoids overlapping DMA on one connection. ``run_h2c`` stays
    at 4 KiB because XDMA's H2C engine laps its read buffer when the card holds up
    writes mid-run (docs/host.md, "XDMA's H2C overrun").
    """

    bases = BASE
    threaded = False
    streams = False
    keeps_state = True
    poll_exact = False
    ecc = True
    run_h2c = 4096
    host_idle = 0.0

    def __init__(self, sock: socket.socket, name: str = "bridge"):
        self.sock = sock
        self.devname = name
        self._lock = threading.Lock()
        self.stats = {"calls": 0, "bytes_in": 0, "bytes_out": 0}
        self.sock.settimeout(None)

    # ---------------------------------------------------------------- plumbing
    def _send(self, op: int, payload: bytes = b"") -> None:
        self.sock.sendall(MAGIC + bytes([op]) + payload)

    def _recv(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("guest agent closed the connection")
            buf += chunk
        return buf

    def _reply(self) -> bytes:
        st = self._recv(1)[0]
        if st != 0:
            raise RuntimeError(f"guest agent error {st}")
        return b""

    def _call(self, op: int, payload: bytes, nresp: int) -> bytes:
        with self._lock:
            self._send(op, payload)
            self.stats["calls"] += 1
            self._reply()
            return self._recv(nresp) if nresp else b""

    # --------------------------------------------------------------- registers
    def reg_read(self, off: int) -> int:
        return struct.unpack("<I", self._call(OP_REG_READ, struct.pack("<I", off), 4))[0]

    def reg_write(self, off: int, val: int) -> None:
        self._call(OP_REG_WRITE, struct.pack("<II", off, val & 0xFFFFFFFF), 0)

    def reg_read_many(self, offs) -> list[int]:
        offs = list(offs)
        payload = struct.pack("<H", len(offs)) + struct.pack(f"<{len(offs)}I", *offs)
        raw = self._call(OP_REG_READ_MANY, payload, 4 * len(offs))
        return list(struct.unpack(f"<{len(offs)}I", raw))

    # ------------------------------------------------------------------ memory
    def mem_read(self, ch: int, off: int, n: int, out=None):
        raw = self._call(OP_MEM_READ, struct.pack("<BIQ", ch, off, n), n)
        self.stats["bytes_in"] += n
        a = np.frombuffer(raw, np.uint8)
        if out is not None:
            out[:] = a
            return out
        return a

    def mem_write(self, ch: int, off: int, data) -> None:
        a = np.ascontiguousarray(data, np.uint8).reshape(-1).tobytes()
        with self._lock:
            self._send(OP_MEM_WRITE, struct.pack("<BIQ", ch, off, len(a)) + a)
            self.stats["calls"] += 1
            self.stats["bytes_out"] += len(a)
            self._reply()

    def poll(self, off: int, mask: int, val: int, timeout: float = 600.0,
             expect: float = 0.0) -> int:
        """The guest spins locally and replies once, so a wait costs one round trip."""
        ms = max(1, min(int(timeout * 1000), 2**31 - 1))
        raw = self._call(OP_POLL, struct.pack("<IIII", off, mask, val, ms), 4)
        got = struct.unpack("<I", raw)[0]
        if (got & mask) != val:
            raise TimeoutError(f"poll {off:#x}: {got:#x} lacks {val:#x} after {timeout:g}s")
        return got

    # ------------------------------------------------------------------ misc
    def ping(self) -> bool:
        with self._lock:
            self._send(OP_PING)
            return self._recv(5) == b"\x00PONG"

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def accept(port: int, timeout: float = 600.0, host: str = "0.0.0.0") -> BridgeTransport:
    """Listen for the guest agent (it connects out) and return the transport."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(1)
    srv.settimeout(5.0)
    t0 = time.time()
    print(f"bridge: waiting for the guest agent on :{port}", flush=True)
    try:
        while True:
            try:
                conn, addr = srv.accept()
                break
            except socket.timeout:
                if time.time() - t0 > timeout:
                    raise TimeoutError("no guest agent connected")
                continue
    finally:
        srv.close()
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print(f"bridge: guest agent connected from {addr[0]}", flush=True)
    return BridgeTransport(conn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Accept the guest XDMA agent and check the card")
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--check", action="store_true", help="read the identity registers")
    args = ap.parse_args(argv)

    t = accept(args.port, args.timeout)
    if not t.ping():
        print("bridge: ping failed")
        return 1
    if args.check:
        from opentpu.host import regs as R
        from opentpu.host.board import Board, device_config
        b = Board(transport=t, check=False, calibrate=False, lock=False)
        info = b.info()
        cfg = device_config(info)
        print(f"ID       {t.reg_read(R.R_ID):#010x}")
        print(f"BUILD_ID {info['build_id']:#010x}")
        print(f"config   D={info['D']} MCOLS={info['MCOLS']} LANES={info['LANES']} "
              f"S={cfg.S} TMEM={cfg.TMEM_WORDS} DRAM={cfg.DRAM_BYTES}")
        print(f"status   {info['status']:#04x} calibrated={info['calibrated']}")
    print(f"bridge: ok calls={t.stats['calls']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
