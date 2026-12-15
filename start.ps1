param(
    [int]$Port = 8000,
    [string]$LanHost = "",
    [switch]$Background
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Missing virtual environment. Run: python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements.txt"
}
if (-not (Test-Path (Join-Path $PSScriptRoot "ui\dist\index.html"))) {
    throw "Missing UI build. Run: Set-Location ui; npm install; npm run build"
}
$bindHost = "127.0.0.1"
if ($LanHost) {
    $address = $null
    if (-not [System.Net.IPAddress]::TryParse($LanHost, [ref]$address) -or
        $address.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork -or
        $LanHost -eq "0.0.0.0") {
        throw "LanHost must be the IPv4 address of this machine on the trusted LAN."
    }
    $bindHost = "0.0.0.0"
    Write-Host "NPCSIM admin (LAN): http://${LanHost}:$Port"
} else {
    Write-Host "NPCSIM admin: http://127.0.0.1:$Port"
}
$env:NPCSIM_LAN_HOST = $LanHost
if ($Background) {
    if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
        throw "Port $Port already has a listener. The existing process was not changed."
    }
    $dataPath = if ($env:NPCSIM_DATA) { [IO.Path]::GetFullPath($env:NPCSIM_DATA) } else { Join-Path $PSScriptRoot "data" }
    $logDir = Join-Path $dataPath "logs"
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $logId = [guid]::NewGuid().ToString("N")
    $stdout = Join-Path $logDir "backend-$Port-$logId.out.log"
    $stderr = Join-Path $logDir "backend-$Port-$logId.err.log"
    $launcher = @'
import subprocess
import sys

python, root, host, port, stdout_path, stderr_path = sys.argv[1:]
startup = subprocess.STARTUPINFO()
startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
startup.wShowWindow = subprocess.SW_HIDE
with open(stdout_path, 'wb') as stdout, open(stderr_path, 'wb') as stderr:
    process = subprocess.Popen(
        [python, '-m', 'uvicorn', 'npc_sim.app:app', '--host', host, '--port', port],
        cwd=root, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
        close_fds=True, startupinfo=startup,
        creationflags=subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP)
print(process.pid)
'@
    $launchedPid = & $python -c $launcher $python $PSScriptRoot $bindHost "$Port" $stdout $stderr
    if ($LASTEXITCODE -ne 0) {
        throw "Could not launch the background backend. Check $stderr."
    }
    $process = Get-Process -Id ([int]$launchedPid) -ErrorAction Stop
    $statePath = Join-Path $dataPath "npcsim-background-$($process.Id).json"
    @{
        pid = $process.Id
        start_ticks = $process.StartTime.ToUniversalTime().Ticks.ToString()
        port = $Port
        stdout = $stdout
        stderr = $stderr
    } | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8
    Write-Host "Background backend PID: $($process.Id). Stop it with: .\stop.ps1 -ProcessId $($process.Id)"
    Write-Host "Backend logs: $stdout and $stderr"
    $deadline = (Get-Date).AddSeconds(90)
    while ((Get-Date) -lt $deadline) {
        if ($process.HasExited) {
            throw "Background backend exited before becoming ready. Check $stderr"
        }
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 2
            $listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
            $owner = if ($listener) { Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)" } else { $null }
            if ($health.status -eq "ok" -and $owner -and
                ($owner.ProcessId -eq $process.Id -or $owner.ParentProcessId -eq $process.Id)) {
                Write-Host "Background backend is ready."
                exit 0
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
        Start-Sleep -Milliseconds 500
    }
    throw "Background backend did not become ready. Check $stderr; use stop.ps1 with PID $($process.Id) if it is still running."
}
& $python -m uvicorn npc_sim.app:app --host $bindHost --port $Port
exit $LASTEXITCODE
