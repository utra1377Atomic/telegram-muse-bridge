<#
.SYNOPSIS
  Install telegram-muse-bridge as Windows scheduled tasks (current user).

.DESCRIPTION
  Registers two tasks for the current user (no admin rights needed).
  Requires Windows 10 22H2 (build 19045+) or Windows 11, and a real
  Python 3.11+ installation (the Microsoft Store stub is rejected).

    <Prefix>-Daemon     At logon, runs scripts\windows\run-daemon.ps1
                        hidden; Task Scheduler restarts it on failure
                        (RestartInterval 1 minute is the Task
                        Scheduler minimum). This task owns the daemon
                        lifecycle. A daemon exit code 78 (config /
                        token / another instance) is mapped to
                        success by run-daemon.ps1 so it does not
                        restart-loop; fix the cause and start the
                        task manually.
    <Prefix>-Keepalive  Every -KeepaliveMinutes minutes, runs
                        hooks\keepalive.py --daemon-managed hidden,
                        appending to keepalive.log (rotated at 1 MB).
                        It only revives a dead/stale daemon (by
                        killing a wedged one so the daemon task
                        restarts it); it NEVER claims queue requests.
                        Answering messages still needs the agent
                        runtime's wake hook running
                        hooks\queue_wake.py --daemon-managed every
                        ~5 seconds.

  LIMITATION (Interactive logon): both tasks run only while you are
  logged on. The daemon does NOT run before logon or after logoff,
  and there is no boot-time start. Running without logon would need
  storing your Windows password with Task Scheduler (S4U/password
  logon), which this installer deliberately does not do.

  The keepalive repetition is finite (10 years from install; Task
  Scheduler has no truly unlimited repetition). The expiry date is
  printed at install; re-run this installer before then to renew.

  ACL hardening: by default this script restricts the bridge folder
  ACL to you + SYSTEM (inheritance removed, verified afterwards),
  because chmod does not exist on Windows and the queue/config are
  plaintext. Pass -SkipAclHardening if your agent runtime runs as a
  different user or the folder must stay shared -- then restrict the
  ACL yourself. Administrators/root-equivalent access is outside
  the threat model either way.

  No secret is written into the tasks or this script. The bot token
  comes from the TELEGRAM_BOT_TOKEN *user* environment variable
  (preferred; tasks running as you inherit it) or bot_token in
  config.json. Set the user variable once in your own session:

      [Environment]::SetEnvironmentVariable("TELEGRAM_BOT_TOKEN", "<token>", "User")

  A user environment variable is PLAIN TEXT in your registry profile
  (HKCU\Environment), readable by any process running as you;
  config.json is plain text on disk. For a stronger option, keep
  the token in Windows Credential Manager / DPAPI and have your
  runtime inject TELEGRAM_BOT_TOKEN at launch -- the bridge itself
  does not read Credential Manager (see SECURITY.md). Never commit
  a token. If you set the variable after installing, log off/on (or
  restart the tasks) so the task process picks it up.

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
    [switch]$SkipTokenCheck,
    [switch]$SkipAclHardening
)

$ErrorActionPreference = "Stop"

# --- Windows version: 10 22H2 (19045+) or 11 ------------------------------
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 19045) {
    throw "Windows 10 22H2 (build 19045) or Windows 11 is required; this is build $build."
}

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

# --- Resolve a REAL Python 3.11+ (reject the Microsoft Store stub) -------
function Resolve-BridgePython([string]$Candidate) {
    $cmd = Get-Command $Candidate -ErrorAction SilentlyContinue
    if (-not $cmd) {
        throw "Python not found: '$Candidate'. Install Python 3.11+ from python.org or pass -Python <path-to-python.exe> (or set BRIDGE_PYTHON)."
    }
    if ($cmd.Source -like "*\Microsoft\WindowsApps\*") {
        throw "Python resolved to the Microsoft Store stub ($($cmd.Source)), which cannot run the daemon. Install Python 3.11+ from python.org, disable the python.exe app execution alias, or pass -Python <path-to-python.exe>."
    }
    # Ask the interpreter itself: the stub prints nothing / opens the
    # Store; a real interpreter reports its path and version.
    $probe = & $cmd.Source -c "import sys; print(sys.executable); print('%d.%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $probe -or $probe.Count -lt 2) {
        throw "Python candidate '$Candidate' ($($cmd.Source)) did not run as an interpreter (Microsoft Store stub?). Install Python 3.11+ from python.org or pass -Python <path-to-python.exe>."
    }
    $exe = $probe[0].Trim()
    $ver = [version]$probe[1].Trim()
    if ($ver -lt [version]"3.11") {
        throw "Python 3.11+ required, got $ver at $exe. Install a newer Python or pass -Python <path-to-python.exe>."
    }
    if ($exe -like "*\Microsoft\WindowsApps\*") {
        throw "Python resolved to the Microsoft Store stub ($exe). Install Python 3.11+ from python.org or pass -Python <path-to-python.exe>."
    }
    return $exe
}
$pythonExe = Resolve-BridgePython $Python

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

# --- ACL hardening: bridge folder = current user + SYSTEM only -----------
if (-not $SkipAclHardening) {
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    Write-Host "Restricting bridge folder ACL to $me + SYSTEM (inheritance removed)..."
    & icacls.exe $BridgeDir /inheritance:r /grant:r "${me}:(OI)(CI)F" "SYSTEM:(OI)(CI)F" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "icacls failed to restrict the ACL of $BridgeDir. Fix the folder permissions manually, or re-run with -SkipAclHardening if you accept the wider ACL."
    }
    # Verify: no Allow entry for anyone but the current user / SYSTEM.
    $mySid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $acl = Get-Acl -LiteralPath $BridgeDir
    $unexpected = @()
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne "Allow") { continue }
        try {
            $sid = $rule.IdentityReference.Translate(
                [System.Security.Principal.SecurityIdentifier]).Value
        } catch { $sid = $rule.IdentityReference.Value }
        if ($sid -ne $mySid -and $sid -ne "S-1-5-18") {
            $unexpected += $rule.IdentityReference.Value
        }
    }
    if ($unexpected.Count -gt 0) {
        throw "Bridge folder ACL still allows: $($unexpected -join ', '). Restrict $BridgeDir to your user + SYSTEM manually, or re-run with -SkipAclHardening if you accept this."
    }
    Write-Host "Bridge folder ACL verified: only $me + SYSTEM."
} else {
    Write-Warning "Skipping ACL hardening (-SkipAclHardening): restrict $BridgeDir to your user + SYSTEM yourself; config/queue are plaintext."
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
    -Description "telegram-muse-bridge daemon (one poller per bot token, runs only while logged on). Token from TELEGRAM_BOT_TOKEN user env or config.json." `
    -Force | Out-Null

# --- keepalive task: revive only, never claims ---------------------------
# --daemon-managed: kill a heartbeat-stale daemon so the daemon task
# restarts it; never spawn a second poller from here. keepalive.log
# is rotated (1 MB, one backup) before each run.
$keepaliveLog = Join-Path $BridgeDir "keepalive.log"
# Single-quoted paths inside the -Command string (doubling any embedded
# single quote) so spaces in paths survive powershell.exe parsing.
function ConvertTo-PSLiteral([string]$Value) {
    return "'" + ($Value -replace "'", "''") + "'"
}
$logLit = ConvertTo-PSLiteral $keepaliveLog
$rotateCmd = "if ((Test-Path -LiteralPath $logLit) -and (Get-Item -LiteralPath $logLit).Length -gt 1MB) { Move-Item -LiteralPath $logLit -Destination ($logLit + '.1') -Force }"
$keepaliveCmd = "$rotateCmd; & $(ConvertTo-PSLiteral $pythonExe) $(ConvertTo-PSLiteral $keepalive) --daemon-managed --bridge-dir $(ConvertTo-PSLiteral $BridgeDir) >> $logLit 2>&1"
$keepaliveAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"$keepaliveCmd`"" `
    -WorkingDirectory $BridgeDir
$repetitionDays = 3650
$keepaliveTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $KeepaliveMinutes) `
    -RepetitionDuration (New-TimeSpan -Days $repetitionDays)
$keepaliveSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "$TaskNamePrefix-Keepalive" `
    -Action $keepaliveAction -Trigger $keepaliveTrigger `
    -Principal $principal -Settings $keepaliveSettings `
    -Description "telegram-muse-bridge keepalive: revive daemon only, never claims queue requests. Runs only while logged on." `
    -Force | Out-Null

Write-Host "Installed scheduled tasks:"
Write-Host "  $TaskNamePrefix-Daemon     (at logon, restarts on failure; runs only while you are logged on)"
Write-Host "  $TaskNamePrefix-Keepalive  (every $KeepaliveMinutes min, revive only; repetition expires $((Get-Date).AddDays($repetitionDays).ToString('yyyy-MM-dd')), re-run this installer before then)"
Write-Host "Bridge: $BridgeDir"
Write-Host "Python: $pythonExe"
Write-Host "Reminder: register the wake hook in your agent runtime:"
Write-Host "  `"$pythonExe`" `"$BridgeDir\hooks\queue_wake.py`" --daemon-managed   (every ~5s; wake a worker only on wake:true)"

if ($Start) {
    Start-ScheduledTask -TaskName "$TaskNamePrefix-Daemon"
    Write-Host "Started $TaskNamePrefix-Daemon. Check daemon.log and status.json, then message your bot."
}
