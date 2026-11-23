$ErrorActionPreference = 'Stop'

# Foreground body of the agent task: compute the device path, then run the agent.
# Kept in its own script so the scheduled task's command line has no nested quotes.

$py = 'C:\xdma\py\python.exe'
$agent = 'C:\xdma\otpu_agent.py'
$log = 'C:\xdma\otpu_agent.log'
$err = 'C:\xdma\otpu_agent.err'

$inst = (Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '*VEN_10EE*' } |
         Select-Object -First 1).InstanceId
if (-not $inst) { throw 'no 10EE device present' }
$guid = '{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}'
$dev = '\\?\' + $inst.ToLower().Replace('\', '#') + '#' + $guid

# One agent at a time.
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.ExecutablePath -eq $py } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

"[{0:o}] agent_service start dev={1}" -f (Get-Date), $dev | Out-File -Append -Encoding utf8 $log
& $py $agent --host 192.168.3.13 --port 9555 --dev $dev *>> $log
"[{0:o}] agent_service exit={1}" -f (Get-Date), $LASTEXITCODE | Out-File -Append -Encoding utf8 $log
