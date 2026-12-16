<#
.SYNOPSIS
  Runs Smart Space from the sources as the desktop app (Tauri dev mode).

.DESCRIPTION
  Starts the Tauri shell in frontend\src-tauri with the Vite dev server (port 5173). The app starts the backend
  from backend\ itself (port 8765, token "dev") and stops it when you quit from the tray. If a backend already
  runs on port 8765, the app uses that one. Data lives in %APPDATA%\SmartSpace unless -DataDir is given.
  On a fresh checkout it first downloads llama-server and cloudflared (pinned, SHA-256 checked); git doesn't keep them.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\start-app.ps1
  powershell -ExecutionPolicy Bypass -File scripts\start-app.ps1 -DataDir D:\ss-test
#>
param([string]$DataDir = "")
$ErrorActionPreference = "Stop"

$frontend = Join-Path $PSScriptRoot "..\frontend"
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
if ($DataDir) { $env:SS_DATA_DIR = $DataDir }

$bin = Join-Path $PSScriptRoot "..\backend\bin"
if (-not (Get-ChildItem (Join-Path $bin "llama\*\llama-server.exe") -ErrorAction SilentlyContinue)) {
    & (Join-Path $PSScriptRoot "fetch_llama_server.ps1")
}
if (-not (Test-Path (Join-Path $bin "cloudflared.exe"))) {
    & (Join-Path $PSScriptRoot "fetch_cloudflared.ps1")
}

Push-Location $frontend
try {
    if (-not (Test-Path "node_modules")) { npm install }
    npx tauri dev
} finally {
    Pop-Location
}
