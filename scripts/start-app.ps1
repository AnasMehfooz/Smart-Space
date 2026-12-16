<#
.SYNOPSIS
  Runs Smart Space from the sources as the desktop app (Tauri dev mode).

.DESCRIPTION
  Starts the Tauri shell in frontend\src-tauri with the Vite dev server (port 5173). The app starts the backend
  from backend\ itself (port 8765, token "dev") and stops it when you quit from the tray. If a backend already
  runs on port 8765, the app uses that one. Data lives in %APPDATA%\SmartSpace unless -DataDir is given.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\start-app.ps1
  powershell -ExecutionPolicy Bypass -File scripts\start-app.ps1 -DataDir D:\ss-test
#>
param([string]$DataDir = "")
$ErrorActionPreference = "Stop"

$frontend = Join-Path $PSScriptRoot "..\frontend"
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
if ($DataDir) { $env:SS_DATA_DIR = $DataDir }

Push-Location $frontend
try {
    if (-not (Test-Path "node_modules")) { npm install }
    npx tauri dev
} finally {
    Pop-Location
}
