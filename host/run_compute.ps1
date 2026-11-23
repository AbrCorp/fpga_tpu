param([string]$Dir = 'C:\xdma\otpu_compute')

# Replay openTPU's own host sequence on the card.
#
# script.json is recorded from opentpu.host.board.Board (Board.write / load / start /
# wait) running against a recording transport, so the register order and the
# per-channel DMA blobs are exactly what the real Linux host would issue.

$ErrorActionPreference = 'Stop'
$rw = 'C:\xdma\bin\xdma_rw.exe'
$tmp = Join-Path $Dir 'reg.bin'

$R_CTRL = 0x08; $R_STATUS = 0x0C; $R_ICOUNT = 0x20; $R_CYCLES = 0x18
$ST_HALTED = 1; $ST_ERROR = 2; $ST_LOADING = 4; $ST_RUN = 128

function RegWrite([int]$addr, [uint32]$val) {
    [IO.File]::WriteAllBytes($tmp, [BitConverter]::GetBytes($val))
    & $rw user write $addr -b -f $tmp -l 4 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw ("reg write {0:X} failed rc={1}" -f $addr, $LASTEXITCODE) }
}

function RegRead([int]$addr) {
    & $rw user read $addr -b -f $tmp -l 4 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw ("reg read {0:X} failed rc={1}" -f $addr, $LASTEXITCODE) }
    $b = [IO.File]::ReadAllBytes($tmp)
    return ([uint32]$b[3] -shl 24) -bor ([uint32]$b[2] -shl 16) -bor ([uint32]$b[1] -shl 8) -bor [uint32]$b[0]
}

$meta = Get-Content (Join-Path $Dir 'meta.json') -Raw | ConvertFrom-Json
$script = Get-Content (Join-Path $Dir 'script.json') -Raw | ConvertFrom-Json

"status_before=0x{0:X}" -f (RegRead $R_STATUS)

# 1. DRAM: one H2C call per channel (Board already split the beats).
foreach ($c in $meta.channels.PSObject.Properties.Name) {
    $ch = $meta.channels.$c
    $f = Join-Path $Dir ("writes\ch{0}.bin" -f $c)
    & $rw h2c_0 write ([int64]$ch.card_addr) -b -f $f -l ([int]$ch.bytes) | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "channel $c write failed rc=$LASTEXITCODE" }
    "wrote ch$c $($ch.bytes)B @ 0x{0:X}" -f [int64]$ch.card_addr
}

# 2. The recorded register sequence, with the waits the host performs at LOAD and RUN.
$sw = [Diagnostics.Stopwatch]::StartNew()
foreach ($w in $script) {
    RegWrite ([int]$w.addr) ([uint32]$w.val)
    if ([int]$w.addr -eq $R_CTRL -and [int]$w.val -eq 2) {
        while ((RegRead $R_STATUS) -band $ST_LOADING) {
            if ($sw.Elapsed.TotalSeconds -gt 30) { throw "load timeout" }
        }
    }
    if ([int]$w.addr -eq $R_CTRL -and [int]$w.val -eq 1) {
        $st = RegRead $R_STATUS
        if (($st -band $ST_RUN) -eq 0) { throw ("run did not start: status=0x{0:X}" -f $st) }
    }
}

# 3. Wait for HALT, then read the counters the host reports.
$sw.Restart()
while ($true) {
    $st = RegRead $R_STATUS
    if ($st -band $ST_HALTED) { break }
    if ($st -band $ST_ERROR) { throw ("card error: status=0x{0:X}" -f $st) }
    if ($sw.Elapsed.TotalSeconds -gt 120) { throw ("halt timeout: status=0x{0:X}" -f $st) }
}
"halted status=0x{0:X} icount={1} cycles={2} seconds={3:n3}" -f (RegRead $R_STATUS), (RegRead $R_ICOUNT), (RegRead $R_CYCLES), $sw.Elapsed.TotalSeconds

# 4. Read the result region back, one C2H call per channel.
foreach ($c in $meta.channels.PSObject.Properties.Name) {
    $ch = $meta.channels.$c
    $f = Join-Path $Dir ("read_ch{0}.bin" -f $c)
    & $rw c2h_0 read ([int64]$ch.card_addr) -b -f $f -l ([int]$ch.bytes) | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "channel $c read failed rc=$LASTEXITCODE" }
}
"DONE"
