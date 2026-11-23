"""Run openTPU's host stack on Windows, beside the card.

Why here: the card sits in the Windows guest, and a register read on a handle open in
that guest costs ~8 us. Over TCP to the Linux host the same read measured a full timer
tick (10 ms), which no model run can absorb. So the host stack runs in the guest.

openTPU is written for Linux. This module supplies the few pieces it needs and then
runs an openTPU tool unchanged:

  * ``fcntl``            - a stub module (flock is a no-op: one process owns the card)
  * ``os.getuid`` etc.   - 0, so the run directory's ownership checks pass
  * ``os.O_NOFOLLOW``    - 0 (the constant does not exist on Windows)
  * ``os.pread/pwrite``  - seek + read/write
  * ``runstate`` paths   - a plain directory instead of /tmp/otpu
  * ``XdmaTransport``    - WinXdmaTransport below: the XDMA driver's three device
                           interfaces through ctypes, with persistent handles

Usage:
    python win_host.py --selfcheck
    python win_host.py chat --model lfm2 --backend board --dev /dev/xdma0 --prompt "..." --plain
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys
import time
import types
from ctypes import wintypes

# --------------------------------------------------------------------------- shims


def _install_posix_shims() -> None:
    if "fcntl" not in sys.modules:
        m = types.ModuleType("fcntl")
        m.LOCK_SH, m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 1, 2, 4, 8

        def flock(fd, op):          # one process owns the card here
            return None

        m.flock = flock
        sys.modules["fcntl"] = m

    if not hasattr(os, "getuid"):
        os.getuid = lambda: 0
        os.geteuid = lambda: 0
    # open(2) flags the host stack passes; on Windows they have no meaning, so 0
    # keeps the call valid (read_shared uses O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC).
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_DIRECT", "O_NONBLOCK", "O_BINARY"):
        if not hasattr(os, name):
            setattr(os, name, 0)
    if not hasattr(os, "fchmod"):
        os.fchmod = lambda fd, mode: None

    if not hasattr(os, "pread"):
        def pread(fd, n, off):
            os.lseek(fd, off, os.SEEK_SET)
            return os.read(fd, n)

        def pwrite(fd, data, off):
            os.lseek(fd, off, os.SEEK_SET)
            return os.write(fd, data)

        os.pread, os.pwrite = pread, pwrite

    if not hasattr(os, "readinto"):
        def readinto(fd, mv):
            b = os.read(fd, len(mv))
            mv[:len(b)] = b
            return len(b)

        os.readinto = readinto

    # The run directory: a normal directory, made by a plain version of the helper.
    base = os.environ.get("OTPU_RUN_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "otpu-run")
    os.environ["OTPU_RUN_DIR"] = base
    os.makedirs(base, exist_ok=True)

    from opentpu.host import runstate

    def ensure_run_dir():
        d = runstate.run_dir()
        d.mkdir(parents=True, exist_ok=True)
        return d

    def open_shared(path, mode=0o666):
        return os.open(str(path), os.O_RDWR | os.O_CREAT, 0o666)

    runstate.ensure_run_dir = ensure_run_dir
    runstate.open_shared = open_shared


# ------------------------------------------------------------------- the transport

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

GENERIC_READ, GENERIC_WRITE, OPEN_EXISTING = 0x80000000, 0x40000000, 3
FILE_SHARE_RW = 3
DMA_CHUNK = 8 << 20              # the driver's per-call ceiling (measured)
XDMA_GUID = "{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}"


def _device_base() -> str:
    """The XDMA device's interface base path, from the PnP instance id."""
    import subprocess
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '*VEN_10EE*' } | "
         "Select-Object -First 1).InstanceId"],
        capture_output=True, text=True, timeout=60)
    inst = (out.stdout or "").strip()
    if not inst:
        raise RuntimeError("no XDMA device (VEN_10EE) present")
    return "\\\\?\\" + inst.lower().replace("\\", "#") + "#" + XDMA_GUID


def _check(ok, what):
    if not ok:
        raise OSError(ctypes.get_last_error(), what)


def _open(path, write):
    h = k32.CreateFileW(path, GENERIC_READ | (GENERIC_WRITE if write else 0), FILE_SHARE_RW,
                        None, OPEN_EXISTING, 0, None)
    if h == wintypes.HANDLE(-1).value or not h:
        raise OSError(ctypes.get_last_error(), f"CreateFileW {path}")
    return h


def _read(h, off, n):
    _check(k32.SetFilePointerEx(h, ctypes.c_longlong(off),
                                ctypes.byref(ctypes.c_longlong()), 0), "SetFilePointerEx")
    buf = ctypes.create_string_buffer(n)
    got = wintypes.DWORD()
    _check(k32.ReadFile(h, buf, n, ctypes.byref(got), None), "ReadFile")
    if got.value != n:
        raise OSError(0, f"short read {got.value}/{n} at {off:#x}")
    return buf.raw[:n]


def _write(h, off, data):
    _check(k32.SetFilePointerEx(h, ctypes.c_longlong(off),
                                ctypes.byref(ctypes.c_longlong()), 0), "SetFilePointerEx")
    put = wintypes.DWORD()
    _check(k32.WriteFile(h, data, len(data), ctypes.byref(put), None), "WriteFile")
    if put.value != len(data):
        raise OSError(0, f"short write {put.value}/{len(data)} at {off:#x}")


class WinXdmaTransport:
    """XdmaTransport's interface over the XDMA driver's Windows device interfaces."""

    bases = (0x0000_0000, 0x8000_0000)
    threaded = False        # synchronous calls: no worker pool, no overlapped DMA
    streams = False
    keeps_state = True
    poll_exact = False
    ecc = True
    run_h2c = 4096
    host_idle = 0.0

    def __init__(self, dev="/dev/xdma0", dma=True):
        import numpy as np
        self.np = np
        self.dev = dev
        self.devname = os.path.basename(dev.rstrip("/")) or "xdma0"
        base = _device_base()
        self.user = _open(base + r"\user", write=True)
        self.h2c = _open(base + r"\h2c_0", write=True)
        self.c2h = _open(base + r"\c2h_0", write=False)
        self._otpu_lock = None

    # ---- registers
    def reg_read(self, off):
        return struct.unpack("<I", _read(self.user, off, 4))[0]

    def reg_write(self, off, val):
        _write(self.user, off, struct.pack("<I", int(val) & 0xFFFFFFFF))

    def reg_read_many(self, offs):
        return [self.reg_read(o) for o in offs]

    def poll(self, off, mask, val, timeout=600.0, expect=0.0):
        t0 = time.perf_counter()
        while True:
            v = self.reg_read(off)
            if (v & mask) == val:
                return v
            if time.perf_counter() - t0 > timeout:
                raise TimeoutError(f"poll {off:#x}: {v:#x} lacks {val:#x} after {timeout:g}s")
            time.sleep(20e-6)

    # ---- memory
    def _base(self, ch):
        """The channel's card address. XdmaTransport places channel c at bases[c]
        (channel_map: c x the bytes a slice addresses per channel); a transport that
        ignored it would write every channel over channel 0, and only a test that
        compares channels against each other (the self-test's pattern stage) would see it."""
        return self.bases[ch]

    def mem_read(self, ch, off, n, out=None):
        np = self.np
        base = self._base(ch) + off
        if n >= 64 << 10:
            buf = bytearray(n)
            pos = 0
            while pos < n:
                k = min(DMA_CHUNK, n - pos)
                buf[pos:pos + k] = _read(self.c2h, base + pos, k)
                pos += k
            a = np.frombuffer(bytes(buf), np.uint8)
        else:
            a = np.frombuffer(_read(self.c2h, base, n), np.uint8)
        if out is not None:
            out[:] = a
            return out
        return a

    def mem_write(self, ch, off, data):
        """Board splits per channel and widens unaligned ranges to whole beats, so this
        receives beat-aligned runs; it still merges an odd range to be safe."""
        np = self.np
        a = np.ascontiguousarray(data, np.uint8).reshape(-1)
        if len(a) == 0:
            return
        base = self._base(ch) + off
        beat = 64
        if off % beat or len(a) % beat:
            o0 = off // beat * beat
            o1 = -(-(off + len(a)) // beat) * beat
            cur = bytearray(_read(self.c2h, self._base(ch) + o0, o1 - o0))
            cur[off - o0:off - o0 + len(a)] = a.tobytes()
            a, base = np.frombuffer(bytes(cur), np.uint8), self._base(ch) + o0
        raw = a.tobytes()
        pos = 0
        while pos < len(raw):
            k = min(DMA_CHUNK, len(raw) - pos)
            _write(self.h2c, base + pos, raw[pos:pos + k])
            pos += k

    def close(self):
        for name in ("user", "h2c", "c2h"):
            h = getattr(self, name, None)
            if h:
                try:
                    k32.CloseHandle(h)
                except OSError:
                    pass
                setattr(self, name, None)


def _install_transport() -> None:
    from opentpu.host import board as BD
    BD.XdmaTransport = WinXdmaTransport


# ------------------------------------------------------------------------- entry

def _prep() -> None:
    _install_posix_shims()
    _install_transport()


def selfcheck() -> int:
    from opentpu.host import regs as R
    from opentpu.host.board import Board, device_config
    t = WinXdmaTransport()
    print(f"ID       {t.reg_read(R.R_ID):#010x}")
    print(f"BUILD_ID {t.reg_read(R.R_BUILD_ID):#010x}")
    b = Board(transport=t, check=True, calibrate=False)
    info = b.info()
    cfg = device_config(info)
    print(f"config   D={info['D']} MCOLS={info['MCOLS']} LANES={info['LANES']} "
          f"S={cfg.S} TMEM={cfg.TMEM_WORDS} DRAM={cfg.DRAM_BYTES}")
    print(f"status   {info['status']:#04x} calibrated={info['calibrated']} "
          f"core_khz={info['core_khz']}")
    b.close()
    return 0


def demo() -> int:
    """openTPU's "every unit" program, run here against the Windows transport.

    This is the self-test's kernel stage: a program that uses DMA (aligned and
    unaligned), the VPU's simple and composite lanes, the quantizer, the MXU and QST
    byte writes, with its DRAM compared against the bit-exact ISA simulator. It is
    the same check that passed byte for byte on the Linux host, so a pass here proves
    the Windows transport (channel addresses, wait entries, load/run) is equivalent.
    """
    from opentpu.host.board import Board, device_config
    from opentpu.host.checks import run_demo
    t = WinXdmaTransport()
    b = Board(transport=t, check=True, calibrate=True)
    try:
        cfg = device_config(b.info())
        print(f"demo: MCOLS={cfg.MCOLS} LANES={cfg.LANES} TMEM={cfg.TMEM_WORDS} "
              f"SEQ_WC={cfg.SEQ_WC}", flush=True)
        ok, msg, st = run_demo(b, cfg)
        print(("DEMO_PASS " if ok else "DEMO_FAIL ") + msg, flush=True)
        print(f"  cycles={st.get('cycles')} instructions={st.get('instructions')}", flush=True)
        return 0 if ok else 1
    finally:
        b.close()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    _prep()
    cmd, rest = argv[0], argv[1:]
    if cmd == "selfcheck":
        return selfcheck()
    if cmd == "demo":
        return demo()
    if cmd == "chat":
        from opentpu.host.chat import main as chat_main
        return chat_main(rest)
    if cmd == "selftest":
        from opentpu.host.selftest import main as st_main
        return st_main(rest)
    print(f"unknown command {cmd!r} (selfcheck | demo | chat | selftest)")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
