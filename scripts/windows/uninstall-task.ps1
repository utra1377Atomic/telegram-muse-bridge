<#
.SYNOPSIS
  Remove the telegram-muse-bridge scheduled tasks (current user).

.DESCRIPTION
  Stops and unregisters <Prefix>-Daemon and <Prefix>-Keepalive, and by
  default also stops the running daemon process: stopping the task
  alone can leave the Python daemon orphaned and still polling.
  Pass -KeepDaemonRunning to leave the daemon up.

  The daemon process is identified strictly, so a reused pid is
  never killed: pid + started_at come from daemon.instance.lock
  (JSON record written by the daemon) or daemon.pid, and the
  process must be a Python interpreter whose command line runs this
  bridge's daemon.py AND whose creation time sits just before the
  recorded started_at. Creation time is re-checked immediately
  before Stop-Process.

  Nothing else is touched: config.json, the queue, logs, the folder
  ACL, and the TELEGRAM_BOT_TOKEN user environment variable are
  left as they are. To remove the token variable yourself:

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

function Get-DaemonIdentity([string]$Dir) {
    # daemon.instance.lock JSON record first, then daemon.pid
    # (pid line + optional started_at epoch line).
    $lockFile = Join-Path $Dir "daemon.instance.lock"
    if (Test-Path -LiteralPath $lockFile) {
        try {
            $firstLine = (Get-Content -LiteralPath $lockFile -TotalCount 1)
            $record = $firstLine | ConvertFrom-Json
            if ($record.pid) {
                return @{ Pid = [int]$record.pid
                          StartedAt = [double]$record.started_at }
            }
        } catch { }
    }
    $pidFile = Join-Path $Dir "daemon.pid"
    if (Test-Path -LiteralPath $pidFile) {
        $lines = @(Get-Content -LiteralPath $pidFile)
        $parsedPid = $null
        if ($lines.Count -ge 1 -and
            [int]::TryParse($lines[0].Trim(), [ref]$parsedPid)) {
            $started = $null
            if ($lines.Count -ge 2) {
                $parsedStart = $null
                if ([double]::TryParse($lines[1].Trim(),
                        [ref]$parsedStart)) { $started = $parsedStart }
            }
            return @{ Pid = $parsedPid; StartedAt = $started }
        }
    }
    return $null
}

function Test-IsBridgeDaemon($Proc, [string]$DaemonPy, $StartedAt) {
    if (-not $Proc -or -not $Proc.CommandLine) { return $false }
    # Executable must be a Python interpreter (not an editor that
    # merely mentions daemon.py) running this bridge's daemon.py.
    $exeName = [IO.Path]::GetFileName($Proc.ExecutablePath)
    if ($exeName -notmatch '^python(\d+(\.\d+)?)?\.exe$') { return $false }
    if (-not $Proc.CommandLine.Contains($DaemonPy)) { return $false }
    if ($StartedAt) {
        # Creation must sit just before the recorded start; a reused
        # pid was created later and fails this.
        $createdEpoch = [DateTimeOffset]::new(
            $Proc.CreationDate.ToUniversalTime()).ToUnixTimeSeconds()
        $delta = $StartedAt - $createdEpoch
        if ($delta -lt -5 -or $delta -gt 600) { return $false }
    }
    return $true
}

if (-not $KeepDaemonRunning) {
    $daemonPy = Join-Path $BridgeDir "daemon.py"
    $identity = Get-DaemonIdentity $BridgeDir
    if ($identity) {
        $daemonPid = $identity.Pid
        $proc = Get-CimInstance Win32_Process `
            -Filter "ProcessId = $daemonPid" -ErrorAction SilentlyContinue
        if (-not $proc) {
            Write-Host "Daemon process $daemonPid is not running."
        } elseif (Test-IsBridgeDaemon $proc $daemonPy $identity.StartedAt) {
            # Re-verify creation time immediately before the kill.
            $again = Get-CimInstance Win32_Process `
                -Filter "ProcessId = $daemonPid" -ErrorAction SilentlyContinue
            if ($again -and (Test-IsBridgeDaemon $again $daemonPy $identity.StartedAt) -and
                $again.CreationDate -eq $proc.CreationDate) {
                Stop-Process -Id $daemonPid -Force
                Write-Host "Stopped daemon process $daemonPid."
            } else {
                Write-Host "Daemon identity changed before stop; not killing pid $daemonPid."
            }
        } else {
            Write-Host "Recorded pid $daemonPid does not verify as this bridge's daemon (interpreter/command line/creation time); not killing it."
        }
    }
}

Write-Host "Done. config.json, queue, logs, folder ACL and the TELEGRAM_BOT_TOKEN user variable were left untouched."
