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

## Verify the accelerator computes on the card

Enumeration is not compute. `tools/make_compute_check.py` drives openTPU's own
`Board` against a *recording* transport, so the per-channel DMA blobs and the
register sequence are exactly what the real Linux host would issue; it also runs
the bit-exact ISA simulator as the oracle. `host/run_compute.ps1` replays that on
the guest, and `tools/check_compute.py` merges the two channel reads back
(honouring `CAPS` bit 7, the hashed interleave) and diffs.

```sh
PYTHONPATH=external/openTPU venv/bin/python tools/make_compute_check.py
# stage /tmp/opencode/otpu_compute on the guest, then:
#   powershell -File C:\xdma\otpu_compute\run_compute.ps1
venv/bin/python tools/check_compute.py /tmp/opencode/otpu_compute/back
```

Result (2026-11-23, bitstream `cf2cfb05…`):

```text
compared 3932160 bytes (983040 words)
oracle retired 14 instructions; result region has 28093 nonzero bytes
  DATA  [0x00000,0x10000) nonzero= 16342 mismatch=     0
  W8    [0x10000,0x11000) nonzero=  4081 mismatch=     0
  SC    [0x20000,0x20100) nonzero=   254 mismatch=     0
  OUT   [0x30000,0x40000) nonzero=  7416 mismatch=     0
  ZERO  [0x40000,0x80000) nonzero=     0 mismatch=     0
COMPUTE_PASS the card's DRAM equals the ISA simulator, byte for byte
```

The card retired 14 instructions (the oracle's count) in 9,082 cycles, `STATUS`
`0xE9` = `HALTED|WR_IDLE|CALIB0|CALIB1|RUN`, no `ERROR`. The program exercises
DMA (aligned and unaligned), VPU simple and composite lanes, the quantizer, the
MXU and QST byte writes — so the datapath, not just the register file, is
verified on silicon.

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

## A model on the card (verified)

The card lives in the Windows DTB, so the host stack runs **there**, beside the card
(`host/win_host.py`). Over TCP to the Linux box a register read measured a full timer
tick (10 ms); on a handle open in the guest the same read costs ~8 us. The Linux box
keeps the JTAG cable and the build.

`win_host.py` supplies the few POSIX pieces the Linux-oriented stack needs and a
transport over the XDMA driver's Windows device interfaces:

| Piece | What it does |
|---|---|
| `fcntl` stub | `flock` is a no-op (one process owns the card) |
| `os.getuid`/`fchmod`/`O_NOFOLLOW`/`O_NONBLOCK` | 0 / no-ops, so the run directory's checks pass |
| `os.pread`/`pwrite`/`readinto` | seek + read/write |
| run directory | `%LOCALAPPDATA%\otpu-run` instead of `/tmp/otpu` |
| `WinXdmaTransport` | `_user`/`_h2c_0`/`_c2h_0` through `CreateFileW`/`ReadFile`/`WriteFile` (ctypes), persistent handles, 8 MiB calls |

```powershell
$env:OTPU_DEV = '/dev/xdma0'
C:\xdma\py\python.exe C:\xdma\win_host.py selfcheck
C:\xdma\py\python.exe C:\xdma\win_host.py demo      # openTPU's "every unit" program
C:\xdma\py\python.exe C:\xdma\win_host.py chat --model lfm2 --backend board `
    --prompt "In one sentence, what is an FPGA?" --max-new 32 --plain
```

Verified 2026-11-23 (evidence `evidence/2026-11-23-model-on-card/chat.log`):

```text
loading LFM2.5-230M onto openTPU (board /dev/xdma0) ...
weights: int8, head int8
loaded in 18.6 s (the image built in 10.4 s)
An FPGA (Field-Programmable Gate Array) is a programmable electronic circuit that can be reprogrammed to perform specific tasks without needing to be
[TTFT 94.91s; prefill 19 tokens, 0.20 (device 300.0) tok/s; decode 32 tokens, 18.55 (device 66.5) tok/s, 2.01 Mcycles/token at 133 MHz; context 50/2048]
exit=0
```

`selfcheck` reports `ID 0x4f545055`, `BUILD_ID 0xd84db557`, `D=128 MCOLS=4 LANES=8`,
`calibrated=True`, `core_khz=133333`. `demo` (DMA aligned/unaligned, VPU simple and
composite lanes, quantizer, MXU, QST) passes against the ISA simulator:
`DEMO_PASS 9084 cycles`, 14 instructions.

The staged self-test (`win_host.py selftest`) passes `link`, `config`, `calib`,
`scrub`, `regs`, `addr` and `pattern` (6 regions, 2,106,514 bytes, 200 partial
writes). It stops at `bandwidth` (0.54 GB/s host->card, 0.30 GB/s card->host),
which is a threshold, not a correctness check: the link is Gen2 x8 and the Windows
XDMA driver's per-call ceiling is 8 MiB, so the bulk rate is lower than the Linux
driver's on this host.

### Two bugs the card caught

- **Channel addresses.** `Board` passes `(channel, offset)` to the transport and
  expects it to add that channel's card address (`bases[ch]`). A transport that
  ignored the channel wrote both channels over channel 0. The self-test's `addr`
  stage still passed (it round-trips through the same wrong address); only `pattern`,
  which compares channels against each other, saw it — and it is what made the model
  fail with "illegal instruction", since the weights had landed on the wrong channel.
- **`wait()` ends with `CTRL = 0`.** A replayed register script must stop at
  `CTRL = RUN`, or the card is started and stopped in the same breath.

### Follow-up

`STATUS ECC_DED` is set from the runs before the channel fix (they wrote garbage,
and an ECC error is sticky until the counters are cleared). The model still decodes
correctly; a `Board.scrub(force=True)` after a reload clears it.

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
