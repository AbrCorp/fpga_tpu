$ErrorActionPreference = 'Stop'

# Launch the XDMA agent: it holds the card's handles open and connects out to the
# Linux host (the guest reaches 192.168.3.13; nothing listens on the guest).

$py = 'C:\xdma\py\python.exe'
$agent = 'C:\xdma\otpu_agent.py'
if (-not (Test-Path $py)) { throw "no python at $py" }
if (-not (Test-Path $agent)) { throw "no agent at $agent" }

$inst = (Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '*VEN_10EE*' } |
         Select-Object -First 1).InstanceId
if (-not $inst) { throw 'no 10EE device present' }

# The XDMA driver's device interface GUID (from the xdma_rw error text).
$guid = '{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}'
$dev = '\\?\' + $inst.ToLower().Replace('\', '#') + '#' + $guid
"dev=$dev"

& $py $agent --host 192.168.3.13 --port 9555 --dev $dev
"agent_exit=$LASTEXITCODE"
