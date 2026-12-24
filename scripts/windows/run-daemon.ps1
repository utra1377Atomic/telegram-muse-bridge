<#
.SYNOPSIS
  Run the telegram-muse-bridge daemon in the foreground (Windows).

.DESCRIPTION
  Started by the "TelegramMuseBridge-Daemon" scheduled task created by
  install-task.ps1, or manually for a foreground test:

      powershell -ExecutionPolicy Bypass -File scripts\windows\run-daemon.ps1

  No secret lives in this script. The bot token is taken from the
  TELEGRAM_BOT_TOKEN environment variable of the user running the task
  (preferred), or from bot_token in config.json. To set the user
  environment variable once, in your own PowerShell session:

      [Environment]::SetEnvironmentVariable("TELEGRAM_BOT_TOKEN", "<token>", "User")

  Note: a user environment variable is stored in your registry profile
  in plain text, readable by processes running as you. The alternative
  is bot_token in config.json (also plain text; restrict its ACL).
  Never paste a real token into this script or commit it.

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
& $pythonCmd.Source -u $daemon
exit $LASTEXITCODE
