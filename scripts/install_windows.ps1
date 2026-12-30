# Windows: run the relay at logon via a Scheduled Task, restarting it if it exits.
#   powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1            install + start
#   powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Uninstall stop + remove
#   -ExtensionId abc...   pin your extension's ID (or run `hermes-bridge secure` afterwards)
# NOTE: written for Windows but not exercised on a Windows machine by the project's tests.
param([switch]$Uninstall, [string]$ExtensionId = "")
$ErrorActionPreference = "Stop"
$Task = "HermesChromeBridge"
$Here = Split-Path -Parent $PSScriptRoot
$Dest = Join-Path $env:LOCALAPPDATA "hermes-chrome-bridge"
$Log  = Join-Path $Dest "relay.log"

if ($Uninstall) {
  Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
  Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue
  Remove-Item -Recurse -Force $Dest -ErrorAction SilentlyContinue
  Write-Host "removed $Task"; exit 0
}

$Py = (Get-Command python -ErrorAction Stop).Source
New-Item -ItemType Directory -Force -Path (Join-Path $Dest "relay") | Out-Null
Copy-Item (Join-Path $Here "relay\server.py"), (Join-Path $Here "relay\__init__.py") (Join-Path $Dest "relay") -Force
$Args = "`"$(Join-Path $Dest 'relay\server.py')`" --log-file `"$Log`""
if ($ExtensionId) { $Args += " --extension-id $ExtensionId" }
$Action   = New-ScheduledTaskAction -Execute $Py -Argument $Args -WorkingDirectory $Dest
$Trigger  = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
Register-ScheduledTask -TaskName $Task -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Start-ScheduledTask -TaskName $Task
Write-Host "installed $Task (log: $Log)"
