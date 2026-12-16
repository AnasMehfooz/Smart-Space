# Starts Smart Space v1 as the desktop app: the Tauri shell from frontend\src-tauri with this frontend loaded.
# The app starts the backend itself (backend\ of the main checkout, branch Testing) and stops it when
# the window closes. If a backend is already running on port 8765, the app uses that one instead.
#
#   .\demo-v1\start-app.ps1          your normal data (C:\SmartSpaceDemo): opens on Home
#   .\demo-v1\start-app.ps1 -Fresh   an empty data folder: the full first start (onboarding), models found on
#                                    this PC are installed in seconds without downloading
param([switch]$Fresh)

$Demo = $PSScriptRoot
$Root = Split-Path -Parent $Demo
$Shell = Join-Path $Root "frontend"
# The backend of the main checkout (..\Smart-Space): Testing up to Share Anywhere M13 plus the encrypted share
# for Same Wi-Fi and Anywhere (PC + Cloudflare quick tunnel, 2026-12-16). Its bin\ holds cloudflared.exe.
$Backend = Join-Path (Split-Path -Parent $Root) "Smart-Space\backend"
if (-not (Test-Path (Join-Path $Backend "app"))) { $Backend = Join-Path $Root "backend" }

$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
$env:SS_BACKEND_DIR = $Backend
$env:SS_PORT = "8765"
$env:SS_TOKEN = "dev"

$Running = $false
try { $Running = (Invoke-RestMethod http://127.0.0.1:8765/api/v1/health -TimeoutSec 2).status -eq "ok" } catch {}

if ($Fresh) {
  if ($Running) {
    Write-Host "Stopping the running backend so the app can start one on an empty data folder..."
    try { Invoke-RestMethod http://127.0.0.1:8765/api/v1/system/shutdown -Method Post -Headers @{ Authorization = "Bearer dev" } -TimeoutSec 5 | Out-Null } catch {}
    Start-Sleep -Seconds 4
  }
  $env:SS_DATA_DIR = Join-Path $env:LOCALAPPDATA "SmartSpaceDemoFresh"
  if (Test-Path $env:SS_DATA_DIR) { Remove-Item -Recurse -Force $env:SS_DATA_DIR }
} elseif (-not $env:SS_DATA_DIR) {
  $env:SS_DATA_DIR = "C:\SmartSpaceDemo"
}
Write-Host "Backend code: $Backend"
Write-Host "Data folder:  $env:SS_DATA_DIR"

if (-not (Test-Path (Join-Path $Demo "node_modules"))) { Push-Location $Demo; npm install; Pop-Location }

# Load this frontend into the shell (dev server on port 5173); the shell's own files stay as they are.
# The window starts in the Windows background colour (light or dark), so it does not flash before the app paints.
$Light = (Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize" -ErrorAction SilentlyContinue).AppsUseLightTheme
$Background = if ($Light -eq 0) { "#202020" } else { "#f3f3f3" }
$Config = @{
  build = @{
    beforeDevCommand = @{ script = "npm run dev"; cwd = $Demo; wait = $false }
    devUrl = "http://localhost:5173"
  }
  app = @{
    # The shell (45bf600) also has a tray icon, Alt+Space quick search (loads /quick) and asks before closing;
    # its own main window starts hidden, this one is shown right away.
    windows = @(@{
      label = "main"; title = "Smart Space"; width = 1280; height = 840; minWidth = 900; minHeight = 600
      backgroundColor = $Background; center = $true; visible = $true
    })
  }
}
$ConfigPath = Join-Path $Demo "tauri.demo.json"
[IO.File]::WriteAllText($ConfigPath, ($Config | ConvertTo-Json -Depth 6))

Set-Location $Shell
npx tauri dev --config $ConfigPath
