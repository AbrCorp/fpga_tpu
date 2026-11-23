param(
    [Parameter(Mandatory = $true)][string]$TaskName,
    [Parameter(Mandatory = $true)][string]$Script
)

# Run a script as a scheduled task (own session, survives ssh exit) and report its pid.
#
# param() must be the first statement in the file: only comments may precede it, so
# no assignment above this point.
#
# schtasks writes warnings and errors to stderr; PowerShell 5.1 promotes native
# stderr to a terminating error under ErrorActionPreference Stop, so every call runs
# with 'Continue' and is judged by its exit code.

$ErrorActionPreference = 'Stop'

if (-not (Test-Path $Script)) { throw "missing $Script" }

function Invoke-SchTasks([string[]]$Arguments) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & schtasks.exe @Arguments 2>&1
        return @{ rc = $LASTEXITCODE; out = ($out | Out-String).Trim() }
    } finally {
        $ErrorActionPreference = $old
    }
}

Invoke-SchTasks @('/delete', '/tn', $TaskName, '/f') | Out-Null

$action = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`""
$r = Invoke-SchTasks @('/create', '/tn', $TaskName, '/tr', $action, '/sc', 'once', '/st', '00:00',
                      '/ru', $env:USERNAME, '/rl', 'HIGHEST', '/f')
if ($r.rc -ne 0) { throw "create failed rc=$($r.rc): $($r.out)" }

$r = Invoke-SchTasks @('/run', '/tn', $TaskName)
if ($r.rc -ne 0) { throw "run failed rc=$($r.rc): $($r.out)" }

Start-Sleep -Milliseconds 1500
$p = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
     Where-Object { $_.CommandLine -like "*$Script*" }
if ($p) { 'task_pid=' + ($p.ProcessId -join ',') } else { 'task_started' }
