<#
.SYNOPSIS
  Remove the telegram-muse-bridge scheduled tasks (current user).

.DESCRIPTION
  Stops and unregisters <Prefix>-Daemon and <Prefix>-Keepalive, and by
  default also stops the running daemon process (verified via
  daemon.pid + its command line, so a reused pid is never killed):
  stopping the task alone can leave the Python daemon orphaned and
  still polling. Pass -KeepDaemonRunning to leave the daemon up.

  Nothing else is touched: config.json, the queue, logs, and the
  TELEGRAM_BOT_TOKEN user environment variable are left as they are.
  To remove the token variable yourself:

      [Environment]::SetEnvironmentVariable("TELEGRAM_BOT_TOKEN", $null, "User")
#>
[CmdletBinding()]
param(
    [string]$BridgeDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$TaskNamePrefix = "TelegramMuseBridge",
    [switch]$KeepDaemonRunning
)

$ErrorActionPreference = "Stop"

foreach ($name in @("$TaskNamePrefix-Daemon", "$TaskNamePrefix-Keepalive")) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "Removed scheduled task: $name"
    } else {
        Write-Host "Scheduled task not found (already removed?): $name"
    }
}

if (-not $KeepDaemonRunning) {
    $pidFile = Join-Path $BridgeDir "daemon.pid"
    $daemonPy = Join-Path $BridgeDir "daemon.py"
    if (Test-Path -LiteralPath $pidFile) {
        $daemonPid = $null
        [void][int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(),
                              [ref]$daemonPid)
        if ($daemonPid) {
            $proc = Get-CimInstance Win32_Process `
                -Filter "ProcessId = $daemonPid" -ErrorAction SilentlyContinue
            # Only kill when the command line proves it is this bridge's
            # daemon; a stale pidfile may point at a reused pid.
            if ($proc -and $proc.CommandLine -and
                $proc.CommandLine.Contains($daemonPy)) {
                Stop-Process -Id $daemonPid -Force
                Write-Host "Stopped daemon process $daemonPid."
            } elseif ($proc) {
                Write-Host "daemon.pid points at pid $daemonPid but its command line is not this bridge's daemon; not killing it."
            } else {
                Write-Host "Daemon process $daemonPid is not running."
            }
        }
    }
}

Write-Host "Done. config.json, queue, logs and the TELEGRAM_BOT_TOKEN user variable were left untouched."
