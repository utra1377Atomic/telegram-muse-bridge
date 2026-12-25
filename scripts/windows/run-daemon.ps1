<#
.SYNOPSIS
  Run the telegram-muse-bridge daemon in the foreground (Windows).

.DESCRIPTION
  Started by the "TelegramMuseBridge-Daemon" scheduled task created by
  install-task.ps1, or manually for a foreground test:

      powershell -ExecutionPolicy Bypass -File scripts\windows\run-daemon.ps1

  Requires Windows 10 22H2 / 11 and a real Python 3.11+ (the
  Microsoft Store stub is rejected). The task runs only while you
  are logged on (Interactive logon; see install-task.ps1).

  Exit codes: the daemon exits 78 for config/token/state problems
  or when another instance already owns the folder. This wrapper
  maps 78 to 0 so Task Scheduler does not restart-loop a daemon
  that cannot start; the reason is in daemon.log / status.json.
  Fix the cause, then start the task again manually. Any other
  nonzero exit propagates so Task Scheduler restarts the daemon.

  No secret lives in this script. The bot token is taken from the
  TELEGRAM_BOT_TOKEN environment variable of the user running the task
  (preferred), or from bot_token in config.json. To set the user
  environment variable once, in your own PowerShell session:

      [Environment]::SetEnvironmentVariable("TELEGRAM_BOT_TOKEN", "<token>", "User")

  Note: a user environment variable is stored in your registry profile
  (HKCU\Environment) in PLAIN TEXT, readable by processes running as
  you. The alternative is bot_token in config.json (also plain text;
  restrict its ACL -- install-task.ps1 does this by default). For a
  stronger option keep the token in Windows Credential Manager /
  DPAPI and inject TELEGRAM_BOT_TOKEN at launch; the bridge does not
  read Credential Manager itself (see SECURITY.md). Never paste a
  real token into this script or commit it.

  Exactly one poller per bot token: do not run this while the same
  token is polling elsewhere (Telegram 409 Conflict, lost replies).
  The daemon itself enforces one instance per bridge folder via
  daemon.instance.lock and logs to daemon.log.
#>
[CmdletBinding()]
param(
    [string]$BridgeDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$Python = $env:BRIDGE_PYTHON
)

$ErrorActionPreference = "Stop"

if ([Environment]::OSVersion.Version.Build -lt 19045) {
    throw "Windows 10 22H2 (build 19045) or Windows 11 is required."
}
if (-not $Python) { $Python = "python" }
$daemon = Join-Path $BridgeDir "daemon.py"
$config = Join-Path $BridgeDir "config.json"
if (-not (Test-Path -LiteralPath $daemon)) {
    throw "daemon.py not found in BridgeDir: $BridgeDir"
}
if (-not (Test-Path -LiteralPath $config)) {
    throw "config.json missing in $BridgeDir - copy config.example.json to config.json and edit it first."
}
$pythonCmd = Get-Command $Python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    throw "Python not found: '$Python'. Install Python 3.11+ or pass -Python <path-to-python.exe> (or set BRIDGE_PYTHON)."
}
if ($pythonCmd.Source -like "*\Microsoft\WindowsApps\*") {
    throw "Python resolved to the Microsoft Store stub ($($pythonCmd.Source)). Install Python 3.11+ from python.org or pass -Python <path-to-python.exe>."
}
$probe = & $pythonCmd.Source -c "import sys; print(sys.executable); print('%d.%d' % sys.version_info[:2])" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $probe -or $probe.Count -lt 2) {
    throw "Python candidate '$Python' did not run as an interpreter (Microsoft Store stub?). Install Python 3.11+ from python.org."
}
$pythonExe = $probe[0].Trim()
if ([version]$probe[1].Trim() -lt [version]"3.11") {
    throw "Python 3.11+ required, got $($probe[1].Trim()) at $pythonExe."
}

# Token presence check only; the value is never printed or logged.
$token = $env:TELEGRAM_BOT_TOKEN
if (-not $token) {
    $token = [Environment]::GetEnvironmentVariable("TELEGRAM_BOT_TOKEN", "User")
    if ($token) { $env:TELEGRAM_BOT_TOKEN = $token }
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
    throw "No valid bot token: set the TELEGRAM_BOT_TOKEN user environment variable (preferred) or replace the placeholder bot_token in config.json. See the header of this script."
}
$token = $null

$env:BRIDGE_DIR = $BridgeDir
Set-Location -LiteralPath $BridgeDir
& $pythonExe -u $daemon
$code = $LASTEXITCODE
if ($code -eq 78) {
    $msg = "$(Get-Date -Format o) run-daemon: daemon exited 78 (config/token/state/another instance); not restart-looping. See daemon.log/status.json, fix the cause, start the task manually."
    Add-Content -LiteralPath (Join-Path $BridgeDir "daemon.log") -Value $msg
    Write-Host $msg
    exit 0
}
exit $code
