"""Compare the card's compute result with the bit-exact ISA oracle.

The card interleaves logical memory across two channels in 64-byte beats, so the
read-back comes as two channel images. This merges them back into logical order
and diffs against ``expected.bin`` (the ISA simulator's DRAM), reporting the
first differing words with their addresses.

    python tools/check_compute.py /tmp/opencode/otpu_compute/back
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Compare card compute result with the oracle")
    p.add_argument("back", help="directory holding read_ch0.bin / read_ch1.bin")
    p.add_argument("--ref", default="/tmp/opencode/otpu_compute",
                   help="directory holding expected.bin and meta.json")
    args = p.parse_args(argv)

    back = Path(args.back)
    ref_dir = Path(args.ref)
    meta = json.loads((ref_dir / "meta.json").read_text())
    want = np.frombuffer((ref_dir / "expected.bin").read_bytes(), np.uint8)

    chans = []
    for c in sorted(meta["channels"]):
        b = (back / f"read_ch{c}.bin").read_bytes()
        n = int(meta["channels"][c]["bytes"])
        if len(b) != n:
            print(f"FAIL channel {c}: read {len(b)} bytes, expected {n}")
            return 1
        chans.append(np.frombuffer(b, np.uint8))

    # Undo the card's interleave with openTPU's own merge: this bitstream has CAPS.chash,
    # so chunk m's two 64-byte beats are swapped between channels when m has odd parity.
    # A plain (non-hashed) merge makes even the untouched inputs look wrong.
    from opentpu.host.board import join
    chash = bool(meta.get("chash", True))
    nch, beat = len(chans), int(meta.get("beat", 64))
    got = join(chans, 0, chash=chash, beat=beat)[:len(want)]

    bad = np.nonzero(got != want)[0]
    gw, ww = got.view("<u4"), want.view("<u4")
    icount = meta.get("icount")
    print(f"compared {len(want)} bytes ({len(want) // 4} words)")
    print(f"oracle retired {icount} instructions; result region has "
          f"{int(np.count_nonzero(want))} nonzero bytes")

    # Per-region breakdown: inputs must match trivially, the outputs are the real check.
    regions = {"DATA": (0, 0x10000), "W8": (0x10000, 0x11000), "SC": (0x20000, 0x20100),
               "OUT": (0x30000, 0x40000), "ZERO": (0x40000, min(0x80000, len(want)))}
    for name, (a, b) in regions.items():
        if b > len(want):
            continue
        n = int(np.count_nonzero(got[a:b] != want[a:b]))
        print(f"  {name:5} [{a:#07x},{b:#07x}) nonzero={int(np.count_nonzero(want[a:b])):6d} "
              f"mismatch={n:6d}")

    if len(bad) == 0:
        print("COMPUTE_PASS the card's DRAM equals the ISA simulator, byte for byte")
        return 0

    print(f"COMPUTE_FAIL {len(bad)} of {len(want)} bytes differ")
    for a in sorted({int(b) // 4 * 4 for b in bad[:256]})[:8]:
        print(f"  {a:#08x}: card {int(gw[a // 4]):#010x}  oracle {int(ww[a // 4]):#010x}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
