param(
    [Parameter(Mandatory = $true)]
    [int]$ProcessId
)

$ErrorActionPreference = "Stop"
$dataPath = if ($env:NPCSIM_DATA) { [IO.Path]::GetFullPath($env:NPCSIM_DATA) } else { Join-Path $PSScriptRoot "data" }
$statePath = Join-Path $dataPath "npcsim-background-$ProcessId.json"
if (-not (Test-Path -LiteralPath $statePath)) {
    throw "No background-launch record for PID $ProcessId. No process was changed."
}
$state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
$process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
if (-not $process -or [string]$state.pid -ne [string]$ProcessId -or
    $process.StartTime.ToUniversalTime().Ticks.ToString() -ne [string]$state.start_ticks) {
    throw "Background process identity does not match its launch record. No process was changed."
}
$details = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if ($details.ExecutablePath -ne $python -or $details.CommandLine -notmatch '\-m\s+uvicorn\s+npc_sim\.app:app') {
    throw "PID $ProcessId is not this repository's background backend. No process was changed."
}
$children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$ProcessId" |
    Where-Object { $_.CommandLine -match '\-m\s+uvicorn\s+npc_sim\.app:app' } |
    ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue })
$signal = @'
import ctypes
import sys
from ctypes import wintypes

kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.FreeConsole()
if not kernel.AttachConsole(int(sys.argv[1])):
    raise ctypes.WinError(ctypes.get_last_error())
handler = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(lambda event: True)
if not kernel.SetConsoleCtrlHandler(handler, True):
    raise ctypes.WinError(ctypes.get_last_error())
if not kernel.GenerateConsoleCtrlEvent(1, int(sys.argv[1])):
    raise ctypes.WinError(ctypes.get_last_error())
kernel.FreeConsole()
'@
& $python -c $signal "$ProcessId"
if ($LASTEXITCODE -ne 0) {
    throw "Could not signal the backend. It was not forcibly terminated."
}
$deadline = (Get-Date).AddSeconds(30)
foreach ($member in @($process) + $children) {
    $remaining = [Math]::Max(0, [int](($deadline - (Get-Date)).TotalMilliseconds))
    if (-not $member.WaitForExit($remaining)) {
        throw "Backend did not stop within 30 seconds. It was not forcibly terminated; check $($state.stderr)."
    }
}
Remove-Item -LiteralPath $statePath
Write-Host "Background backend stopped. Logs remain at $($state.stdout) and $($state.stderr)."
