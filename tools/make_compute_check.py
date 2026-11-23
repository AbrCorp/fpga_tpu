"""Build an openTPU compute check for the card and export exactly what the guest must replay.

This does not reimplement the host. It drives openTPU's own ``Board`` against a
*recording* transport and dumps the byte-exact per-channel writes and the
register sequence the real host issues, so the guest replays the genuine
protocol instead of a hand-rolled guess.

It mirrors ``opentpu.host.checks.run_demo`` exactly:

  * the image is ``demo_image()`` laid out for the board's real address map
    (DATA 0, W8 0x10000, SC 0x20000, zeros up to PROG_AT), so every beat the
    program reads was written by the host -- an ECC card hangs on a read of a
    beat never written since power-up;
  * the program is ``[ld(ZERO_AT, 0, TMEM_WORDS)] + demo_program()``: the
    leading load clears TMEM from the zero block, so a program that stores a
    word it never wrote compares the same as the simulator (which starts at 0);
  * the oracle is openTPU's bit-exact ISA simulator, run on the same image.

    PYTHONPATH=external/openTPU venv/bin/python tools/make_compute_check.py
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import numpy as np

from opentpu.host import regs as R
from opentpu.host.board import Board, device_aw, device_config, device_wc_win
from opentpu.host.checks import PROG_AT, ZERO_AT, demo_image, demo_program
from opentpu.isasim import Machine

OUT_DIR = Path("/tmp/opencode/otpu_compute")

# The card's registers, read from the guest with xdma_rw (user node, BAR0).
CARD_REGS = {
    0x00: 0x4F545055,   # ID = "OTPU"
    0x04: 0x00800408,   # VERSION: D=128, MCOLS=4, LANES=8
    0x0C: 0x00000068,   # STATUS: WR_IDLE | CALIB0 | CALIB1
    0x3C: 0x00000005,   # REGMAP = 5
    0x40: 0xEF0A0EFF,   # CAPS
    0x44: 0x000208D5,   # CORE_KHZ = 133333
    0x48: 0xD84DB557,   # BUILD_ID
    0x4C: 0x80000A39,   # TEMP
    0x54: 0x0000042A,   # DDR_MTS = 1066
    0x58: 0x00000010,   # ACT_ROWS = 16
    0x5C: 0x00000000,   # CAPS2
    0x80: 0x00000001,   # CFG_SLICES
    0x84: 0x00010000,   # CFG_TMEM
    0x88: 0x00008000,   # CFG_IMEM
    0x8C: 0x00000080,   # CFG_ACT
    0x90: 0x001F0220,   # CFG_DRAM
    0x94: 0x01080232,   # CFG_UARCH
    0x98: 0x00000001,   # CFG_PLATFORM
    0x9C: 0x4FFD1E17,   # CFG_HASH
}

ST_HALTED, ST_WR_IDLE, ST_CALIB0, ST_CALIB1, ST_RUN = 1, 8, 32, 64, 128
IDLE = ST_WR_IDLE | ST_CALIB0 | ST_CALIB1                 # 0x68, the card's idle status
RUNNING = IDLE | ST_RUN                                   # 0xE8
HALTED = IDLE | ST_RUN | ST_HALTED                        # 0xE9


class RecTransport:
    """A transport that records instead of transferring.

    ``mem_write`` receives what Board has already split per channel, so the recorded
    blobs are byte-identical to what the card must be sent. Register writes are
    recorded in order: that is the sequence the guest replays.
    """

    bases = (0x0000_0000, 0x8000_0000)
    threaded = False
    streams = True
    keeps_state = True
    poll_exact = True
    ecc = True

    def __init__(self, regs: dict[int, int]):
        self.regs = dict(regs)
        self.script: list[tuple[int, int]] = []
        self.chan: dict[int, bytearray] = {}
        self._phase = "pre"

    # ---- registers
    def reg_read(self, off: int) -> int:
        if off == R.R_STATUS:
            return {"pre": IDLE, "load": IDLE, "run": RUNNING, "wait": HALTED}[self._phase]
        return self.regs.get(off, R.UNMAPPED)

    def reg_read_many(self, offs):
        return [self.reg_read(o) for o in offs]

    def reg_write(self, off: int, val: int) -> None:
        self.regs[off] = val
        self.script.append((off, val))
        if off == R.R_CTRL:
            if val == R.CTRL_LOAD:
                self._phase = "load"
            elif val == R.CTRL_RUN:
                self._phase = "run"

    def poll(self, off: int, mask: int, val: int, timeout: float = 600.0,
             expect: float = 0.0) -> int:
        st = self.reg_read(off)
        if (st & mask) != val:
            raise TimeoutError(f"recording transport: status {st:#x} lacks {val:#x}")
        return st

    # ---- memory
    def mem_write(self, ch: int, off: int, data) -> None:
        a = np.ascontiguousarray(data, np.uint8).reshape(-1)
        buf = self.chan.setdefault(ch, bytearray())
        if len(buf) < off + len(a):
            buf.extend(b"\0" * (off + len(a) - len(buf)))
        buf[off:off + len(a)] = a.tobytes()

    def mem_read(self, ch: int, off: int, n: int, out=None):
        buf = self.chan.get(ch, bytearray())
        b = np.frombuffer(bytes(buf[off:off + n]), np.uint8)
        if len(b) < n:
            b = np.concatenate([b, np.zeros(n - len(b), np.uint8)])
        if out is not None:
            out[:] = b
            return out
        return b

    def close(self) -> None:
        pass


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    rec = RecTransport(CARD_REGS)
    board = Board(transport=rec, check=False, calibrate=False, lock=False)
    info = board.info()
    cfg = device_config(info)
    board._info = info
    print(f"card: D={info['D']} MCOLS={info['MCOLS']} LANES={info['LANES']} "
          f"regmap={info['regmap']} hash={info['cfg']['hash']:#x}")
    print(f"config: S={cfg.S} TMEM={cfg.TMEM_WORDS} ACT_ROWS={cfg.ACT_ROWS} "
          f"SEQ_WC={cfg.SEQ_WC} DRAM={cfg.DRAM_BYTES}")
    aw = device_aw(info)
    print(f"derived: AW={aw} WC_WIN={device_wc_win(info, aw)}")

    from opentpu import isa as I
    img = demo_image()                                    # PROG_AT bytes, zeros below ZERO_AT
    prog = [I.ld(ZERO_AT, 0, cfg.TMEM_WORDS)] + demo_program(cfg)

    # Oracle: the same image and program on the bit-exact ISA simulator (8 MiB of
    # DRAM, as run_demo uses; the program never addresses above PROG_AT).
    ref = np.zeros(min(cfg.DRAM_BYTES, 1 << 23), np.uint8)
    ref[:len(img)] = img
    machine = Machine(dataclasses.replace(cfg, DRAM_BYTES=len(ref)), [prog], [ref]).run()
    want = machine.slices[0].dram[:PROG_AT]
    print(f"oracle: {machine.slices[0].icount} instructions retired")

    # Drive the real host path: image, program (wait entries included), start, wait.
    board.write(0, img)
    board.write(ZERO_AT, np.zeros(4 * cfg.TMEM_WORDS, np.uint8))
    board.load(PROG_AT, prog)
    rec._phase = "pre"
    board.start()
    n_start = len(rec.script)          # everything up to and including CTRL = RUN
    rec._phase = "wait"
    board.wait(timeout=60.0)

    wdir = OUT_DIR / "writes"
    wdir.mkdir(exist_ok=True)
    for f in wdir.glob("*.bin"):
        f.unlink()
    chans = {}
    for c, buf in sorted(rec.chan.items()):
        n = -(-len(buf) // 64) * 64
        (wdir / f"ch{c}.bin").write_bytes(bytes(buf[:n]))
        chans[c] = {"card_addr": c * 0x8000_0000, "bytes": n}
        print(f"ch{c}: {n} bytes @ {chans[c]['card_addr']:#x}")

    # Only the start protocol: Board.wait's trailing CTRL = 0 would stop the card.
    start_script = rec.script[:n_start]
    (OUT_DIR / "script.json").write_text(json.dumps(
        [{"addr": a, "val": v} for a, v in start_script], indent=2) + "\n")
    (OUT_DIR / "expected.bin").write_bytes(want.tobytes())
    (OUT_DIR / "meta.json").write_text(json.dumps({
        "prog_at": PROG_AT,
        "icount": int(machine.slices[0].icount),
        "want_nonzero": int(np.count_nonzero(want)),
        "channels": {str(k): v for k, v in sorted(chans.items())},
        "reg_writes": len(start_script),
        # CAPS bit7: chunk m's two beats swap channels when m is odd. The checker needs it
        # to merge the read-back; a plain interleave makes even untouched inputs look wrong.
        "chash": board.chash,
        "beat": board.beat,
        "nch": board.nch,
    }, indent=2) + "\n")
    print(f"wrote {OUT_DIR} ({len(start_script)} register writes to RUN)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
