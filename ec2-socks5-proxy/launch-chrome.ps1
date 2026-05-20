# Launch Chrome with an isolated profile ("threat") routed through the
# SOCKS5 proxy opened by `python proxy.py tunnel`.
#
# Usage:
#   .\launch-chrome.ps1                  # uses defaults / config.yaml
#   .\launch-chrome.ps1 -Port 1080
#   .\launch-chrome.ps1 -ProfileName threat -ChromePath "C:\path\to\chrome.exe"

[CmdletBinding()]
param(
    [string]$ProfileName = "threat",
    [string]$BindAddress,
    [int]$Port,
    [string]$ChromePath,
    [string]$StartUrl = "https://ifconfig.me"
)

$ErrorActionPreference = "Stop"
$scriptRoot = $PSScriptRoot

# --- read tunnel.* from config.yaml if available, else defaults ---
$cfgPath = Join-Path $scriptRoot "config.yaml"
$cfgBind = "127.0.0.1"
$cfgPort = 1080
if (Test-Path $cfgPath) {
    $inTunnel = $false
    foreach ($line in Get-Content $cfgPath) {
        if ($line -match '^\s*tunnel:\s*$') { $inTunnel = $true; continue }
        if ($inTunnel -and $line -match '^\S') { $inTunnel = $false }
        if ($inTunnel) {
            if ($line -match '^\s*local_port:\s*(\d+)')          { $cfgPort = [int]$Matches[1] }
            elseif ($line -match '^\s*bind_address:\s*(\S+)')    { $cfgBind = $Matches[1] }
        }
    }
}
if (-not $BindAddress) { $BindAddress = $cfgBind }
if (-not $Port)        { $Port = $cfgPort }

# --- locate chrome.exe ---
if (-not $ChromePath) {
    $ChromePath = "C:\Program Files\Google\Chrome\Application\chrome.exe"
}
if (-not (Test-Path $ChromePath)) {
    throw "chrome.exe not found at '$ChromePath'. Pass -ChromePath '<full path>'."
}

# --- profile dir lives next to this script so it's easy to wipe ---
$profileDir = Join-Path $scriptRoot ".chrome-profiles\$ProfileName"
if (-not (Test-Path $profileDir)) {
    New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
}

$proxy = "socks5://${BindAddress}:${Port}"
# MAP * ~NOTFOUND forces all DNS through the proxy (no leaks); EXCLUDE 127.0.0.1
# keeps loopback resolvable so devtools etc. still work.
$resolverRules = "MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"

# Build the command line by hand. Start-Process's -ArgumentList array form
# splits on whitespace inside individual values (so a value like
# "MAP * ~NOTFOUND , EXCLUDE 127.0.0.1" becomes multiple args, which Chrome
# then opens as separate tabs). Wrap any value with whitespace/comma in
# double quotes ourselves and pass one already-quoted string.
function Quote-CmdArg([string]$v) {
    if ($v -match '[\s,"]') {
        return '"' + ($v -replace '"', '\"') + '"'
    }
    return $v
}

$rawArgs = @(
    "--user-data-dir=$profileDir",
    "--proxy-server=$proxy",
    "--host-resolver-rules=$resolverRules",
    "--no-first-run",
    "--no-default-browser-check",
    $StartUrl
)
$cmdLine = ($rawArgs | ForEach-Object { Quote-CmdArg $_ }) -join ' '

Write-Host "Chrome:   $ChromePath"
Write-Host "Profile:  $profileDir"
Write-Host "Proxy:    $proxy"
Write-Host "Opening   $StartUrl ..."

Start-Process -FilePath $ChromePath -ArgumentList $cmdLine
