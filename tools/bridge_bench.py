"""Measure the guest bridge's DMA throughput and register latency.

A model run writes the weight image (hundreds of MB) and reads logits per token,
so the bridge's bulk rate and per-call cost decide whether it is viable.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from host.bridge_transport import accept  # noqa: E402


def main() -> int:
    t = accept(9555, timeout=180)
    if not t.ping():
        print("ping failed")
        return 1

    print(f"ID {t.reg_read(0x00):#010x}")

    # Raw round-trip cost, with no DMA in the way.
    n = 200
    t0 = time.perf_counter()
    for _ in range(n):
        t.ping()
    print(f"ping rtt {(time.perf_counter() - t0) / n * 1e6:.0f} us")

    # Register latency: a model run does thousands of these.
    n = 500
    t0 = time.perf_counter()
    for _ in range(n):
        t.reg_read(0x0C)
    per = (time.perf_counter() - t0) / n
    print(f"reg_read {per * 1e6:.0f} us  ({1 / per:.0f}/s)")

    # Bulk write/read at 1, 4, 8 MiB (the driver's per-call ceiling is 8 MiB).
    for mb in (1, 4, 8):
        size = mb << 20
        buf = np.arange(size, dtype=np.uint8)
        t0 = time.perf_counter()
        t.mem_write(0, 0, buf)
        wt = time.perf_counter() - t0
        t0 = time.perf_counter()
        back = t.mem_read(0, 0, size)
        rt = time.perf_counter() - t0
        ok = np.array_equal(back[:4096], buf[:4096]) and np.array_equal(back[-4096:], buf[-4096:])
        print(f"{mb} MiB: write {size / wt / 1e6:7.1f} MB/s ({wt * 1e3:6.1f} ms)  "
              f"read {size / rt / 1e6:7.1f} MB/s ({rt * 1e3:6.1f} ms)  edges_ok={ok}")

    print(f"calls={t.stats['calls']} in={t.stats['bytes_in']} out={t.stats['bytes_out']}")
    t.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
