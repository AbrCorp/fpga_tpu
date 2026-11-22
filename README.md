# openTPU on this card (Celestica SCH-001-003 / Inspur YPCB-00338)

Integration of [FeSens/openTPU](https://github.com/FeSens/openTPU) for the
Kintex-7 `xc7k480tffg1156-2` on the Celestica SCH-001-003 REV 3.3 board.

## Why this upstream fits

The card is the Inspur YPCB-00338 (the Celestica SCH-001-003 is the same
board); openTPU already ships a board target for it:

```text
targets/ypcb-00338.toml   xc7k480t, 2 x DDR3-1066 (LiteDRAM), PCIe Gen2 x8
boards/ypcb-00338/        Makefile, constraints, pre-generated LiteDRAM core,
                          JTAG program script, Vivado flow
```

So "integration" means pinning the upstream commit, building its board image
for this exact part, loading it over JTAG, and running a model — not writing a
new accelerator.

## Provenance

| Item | Value |
|---|---|
| Upstream | `https://github.com/FeSens/openTPU` |
| Commit | `d84db55712aba0d40811d7762cb052f05d55b7e5` (2026-11-11) |
| Location | `external/openTPU` (git submodule) |
| License | Apache-2.0 |
| Board target | `boards/ypcb-00338`, default variant `m4` |

Models and the Python environment are kept outside the submodule:
`projects/opentpu/models/` (symlinked as `external/openTPU/models`) and
`projects/opentpu/venv/`. Both are gitignored.

## Build the card image

```sh
cd projects/opentpu
./build_board.sh                 # build/vivado/otpu.bit
```

`build_board.sh` wraps the upstream flow with the two host-specific pieces:
it points Vivado at the patched XDMA catalog (the stock 4.2 in Vivado 2025.1
cannot customize for Kintex-7: `Unrecognized device query 'DeviceData.PS_TYPE'`)
and runs `python3` from the project venv so the arch hash is real. The hook is
kept as `patches/0001-xdma-k7-ip-repo.patch` and applied to the pinned
submodule only for the build; the recorded commit stays pristine.

The board Makefile drives `run_vivado.sh` (native `vivado` on PATH, or Docker).
The LiteDRAM core is pre-generated (`boards/ypcb-00338/litedram/`), so no
Migen/LiteDRAM flow is needed. Defaults: `m4` (4 MXU columns, 64K TMEM words),
133.33 MHz core, PCIe Gen2 x8.

`VIVADO_SETTINGS` selects the toolchain if Vivado is not on PATH. The part
needs a licence; this host already builds `xc7k480t` designs.

## Load it (volatile)

```sh
cd projects/opentpu
vivado -mode batch -nojournal -notrace -source program_board.tcl
```

`program_board.tcl` is the same proven JTAG sequence as `projects/hft`
(target opened explicitly because of the Inspur CPLD, device selected by part).
**Never** write the BPI flash: this project is volatile-only.

## Run a model

On a Linux host that owns the card (see the constraint below):

```sh
sudo otpu-setup                 # once per host: XDMA driver (DKMS) + udev rules
sudo otpu-setup --rescan        # after every JTAG load
otpu-setup --check              # driver, rules, card, link
otpu-chat --model lfm2 --backend board
```

The smallest checkpoint, `LiquidAI/LFM2.5-230M`, is what this integration
uses:

```sh
hf download LiquidAI/LFM2.5-230M --local-dir models/LFM2.5-230M
otpu-chat --model lfm2 --backend isa --prompt "..." --plain   # simulator
```

## Hardware constraint on this stand

The upstream host stack is Linux + XDMA: it opens `/dev/xdma0_user`,
`/dev/xdma0_h2c_0`, `/dev/xdma0_c2h_0` and maps BAR0. On this stand the card
sits in the **DTB**, a physical Windows machine, while the Linux host only has
the JTAG cable:

```text
 Linux host 192.168.3.13 ── JTAG (Vivado hw_server) ──► card in the DTB
 DTB 192.168.3.67 (Windows) ── PCIe ──► card          (10EE:7024 after reload)
```

`lspci` on the Linux host shows no `10ee` device; the DTB has no Linux
installation and the stand has no PXE/DHCP server, so the card cannot be
driven by the upstream Linux host without moving the card or installing Linux
on the DTB. The ypcb-00338 image also has no JTAG-to-AXI master (that exists
only in the BCU1525 memory-test image), so the JTAG transport cannot drive the
accelerator.

What is therefore verifiable end-to-end here:

1. the upstream board image builds for this part;
2. the image loads over JTAG and configures the FPGA (`DONE=1`, `EOS=1`);
3. the host stack and a real model run on the Linux host (`--backend isa`,
   bit-exact simulator);
4. a model runs on the card as soon as the card is in a Linux host (the
   commands above, no changes).

## Records

- `database/experiments/opentpu/` — build/load logs and the model run.
- HFT bring-up that shares this card and JTAG setup:
  `projects/hft/docs/hardware-bringup.md`.
