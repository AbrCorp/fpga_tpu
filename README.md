# openTPU on the Celestica / YPCB Kintex-7 card

Goal: get [FeSens/openTPU](https://github.com/FeSens/openTPU) running on this
board — an open-source AI accelerator (RTL, ISA, simulator, compiler, host
tools) that already targets the **YPCB-00338** card: Xilinx Kintex-7
`xc7k480t`, two DDR3 channels, PCIe.

That is the same card family as the Celestica SCH-001-003 used in the `dma`
project, which makes this a realistic target rather than a port.

## Why this project exists

The `dma` project proves the PCIe path: enumeration, driver, 4 KB DMA, pictures
over DMA. openTPU needs exactly that foundation plus DDR3 and a large RTL
design. Reusing the verified PCIe bring-up removes the hardest unknown.

## Upstream status (as of 2026-11)

- Apache-2.0, ~1k stars, one monorepo: RTL (SystemVerilog), ISA, bit-exact
  simulator, kernel language and compiler, host tools (`otpu-chat`, `otpu-smi`,
  `otpu-lens`).
- Runs Qwen3, LFM2.5, Qwen3.5 and Gemma 4 on the YPCB-00338 card, token-for-token
  against the simulator.
- Board bring-up: `boards/ypcb-00338`, `make bit`, load over JTAG, then
  `otpu-setup` / `otpu-chat --backend board`.
- Upstream reports WNS +0.032 ns at 133.33 MHz on that card — tight timing, so
  expect iteration.

## Plan

1. **Bring up the card** (shared with `dma`): voltatile JTAG load, PCIe
   enumeration, XDMA driver. Done on this board at Gen2 x1.
2. **DDR3**: the upstream uses LiteDRAM controllers calibrated by an in-core
   CPU; it also has a MIG-based earlier image. Choose one and pin it out for
   this PCB from the vendor board files.
3. **Build upstream unchanged** for `boards/ypcb-00338`; confirm timing and
   resource fit on `xc7k480tffg1156-2`.
4. **Run the ISA simulator** on the host first (`otpu-chat --backend isa`), so
   the software stack is known-good before the card.
5. **Card test**: `otpu-setup`, `otpu-diag`, `otpu-chat --backend board`, then
   `tools/validate.py --backend board --against isa` for bit-exactness.

## Layout

```text
opentpu/
├── README.md            this file
└── docs/                our notes (bring-up, blockers)
```

The shared stand infrastructure is a single repository at
[`../../stand`](../../stand/README.md); this project does not vendor a copy.

The upstream tree is **not vendored yet**. Clone it beside this repo or into
`upstream/` (gitignored) so it stays a clean, updatable checkout:

```sh
git clone https://github.com/FeSens/openTPU.git upstream
```

## Dependencies / risks

- DDR3 pinout and calibration on this exact PCB are the main hardware risk.
- Upstream timing margin is small; a -2 speed grade part may need work.
- PCIe currently trains at x1; the DDR3-bound workloads mostly care about
  on-card bandwidth, but host streaming (MoE offload) would care.
- Everything here is volatile-JTAG only: no flash writes.

## Related

- `../dma` — verified PCIe/Xilinx DMA bring-up on this board.
- `../../stand` — power/reset/diagnostics used by every project.
