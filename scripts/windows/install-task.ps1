<#
.SYNOPSIS
  Install telegram-muse-bridge as Windows scheduled tasks (current user).

.DESCRIPTION
  Registers two tasks for the current user (no admin rights needed):

    <Prefix>-Daemon     At logon, runs scripts\windows\run-daemon.ps1
                        hidden; Task Scheduler restarts it on failure.
                        This task owns the daemon lifecycle.
    <Prefix>-Keepalive  Every -KeepaliveMinutes minutes, runs
                        hooks\keepalive.py --daemon-managed hidden,
                        appending to keepalive.log. It only revives a
                        dead/stale daemon (by killing a wedged one so
                        the daemon task restarts it); it NEVER claims
                        queue requests. Answering messages still needs
                        the agent runtime's wake hook running
                        hooks\queue_wake.py --daemon-managed every
                        ~5 seconds.

  No secret is written into the tasks or this script. The bot token
  comes from the TELEGRAM_BOT_TOKEN *user* environment variable
  (preferred; tasks running as you inherit it) or bot_token in
  config.json. Set the user variable once in your own session:

      [Environment]::SetEnvironmentVariable("TELEGRAM_BOT_TOKEN", "<token>", "User")

  A user environment variable is plain text in your registry profile;
  config.json is plain text on disk. Either way, never commit a token.
  If you set the variable after installing, log off/on (or restart the
  tasks) so the task process picks it up.

  Exactly one poller per bot token: do not also run the same token in
  another checkout/runtime (Telegram 409 Conflict, lost replies).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\windows\install-task.ps1 -Start
#>
[CmdletBinding()]
param(
    [string]$BridgeDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$Python = $env:BRIDGE_PYTHON,
    [string]$TaskNamePrefix = "TelegramMuseBridge",
    [ValidateRange(1, 60)]
    [int]$KeepaliveMinutes = 5,
    [switch]$Start,
    [switch]$SkipTokenCheck
)

$ErrorActionPreference = "Stop"

if (-not $Python) { $Python = "python" }
$daemon = Join-Path $BridgeDir "daemon.py"
$config = Join-Path $BridgeDir "config.json"
$runDaemon = Join-Path $BridgeDir "scripts\windows\run-daemon.ps1"
$keepalive = Join-Path $BridgeDir "hooks\keepalive.py"
foreach ($required in @($daemon, $config, $runDaemon, $keepalive)) {
    if (-not (Test-Path -LiteralPath $required)) {
        throw "Required file missing: $required (is -BridgeDir the bridge folder, and config.json created from config.example.json?)"
    }
}
$pythonCmd = Get-Command $Python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    throw "Python not found: '$Python'. Install Python 3.11+ or pass -Python <path-to-python.exe> (or set BRIDGE_PYTHON)."
}
$pythonExe = $pythonCmd.Source

if (-not $SkipTokenCheck) {
    # Presence/shape only; the value is never printed.
    $token = $env:TELEGRAM_BOT_TOKEN
    if (-not $token) {
        $token = [Environment]::GetEnvironmentVariable("TELEGRAM_BOT_TOKEN", "User")
    }
    if (-not $token) {
        try {
            $cfg = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
            $token = $cfg.bot_token
        } catch {
            throw "config.json is not valid JSON: $($_.Exception.Message)"
        }
    }
    if (-not $token -or $token -notmatch '^\d+:[\w-]{30,}$') {
        throw "No valid bot token found in the TELEGRAM_BOT_TOKEN user environment variable or config.json. Set it first (see the header of this script), or re-run with -SkipTokenCheck to install anyway."
    }
    $token = $null
}

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME `
    -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0)

# --- daemon task: owns the daemon, restarts it on failure ---------------
$daemonAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runDaemon`" -BridgeDir `"$BridgeDir`" -Python `"$pythonExe`"" `
    -WorkingDirectory $BridgeDir
$daemonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
Register-ScheduledTask -TaskName "$TaskNamePrefix-Daemon" `
    -Action $daemonAction -Trigger $daemonTrigger `
    -Principal $principal -Settings $settings `
    -Description "telegram-muse-bridge daemon (one poller per bot token). Token from TELEGRAM_BOT_TOKEN user env or config.json." `
    -Force | Out-Null

# --- keepalive task: revive only, never claims ---------------------------
# --daemon-managed: kill a heartbeat-stale daemon so the daemon task
# restarts it; never spawn a second poller from here.
$keepaliveLog = Join-Path $BridgeDir "keepalive.log"
# Single-quoted paths inside the -Command string (doubling any embedded
# single quote) so spaces in paths survive powershell.exe parsing.
function ConvertTo-PSLiteral([string]$Value) {
    return "'" + ($Value -replace "'", "''") + "'"
}
$keepaliveCmd = "& $(ConvertTo-PSLiteral $pythonExe) $(ConvertTo-PSLiteral $keepalive) --daemon-managed --bridge-dir $(ConvertTo-PSLiteral $BridgeDir) >> $(ConvertTo-PSLiteral $keepaliveLog) 2>&1"
$keepaliveAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"$keepaliveCmd`"" `
    -WorkingDirectory $BridgeDir
$keepaliveTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $KeepaliveMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$keepaliveSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "$TaskNamePrefix-Keepalive" `
    -Action $keepaliveAction -Trigger $keepaliveTrigger `
    -Principal $principal -Settings $keepaliveSettings `
    -Description "telegram-muse-bridge keepalive: revive daemon only, never claims queue requests." `
    -Force | Out-Null

Write-Host "Installed scheduled tasks:"
Write-Host "  $TaskNamePrefix-Daemon     (at logon, restarts on failure)"
Write-Host "  $TaskNamePrefix-Keepalive  (every $KeepaliveMinutes min, revive only)"
Write-Host "Bridge: $BridgeDir"
Write-Host "Python: $pythonExe"
Write-Host "Reminder: register the wake hook in your agent runtime:"
Write-Host "  `"$pythonExe`" `"$BridgeDir\hooks\queue_wake.py`" --daemon-managed   (every ~5s; wake a worker only on wake:true)"

if ($Start) {
    Start-ScheduledTask -TaskName "$TaskNamePrefix-Daemon"
    Write-Host "Started $TaskNamePrefix-Daemon. Check daemon.log, then message your bot."
}
