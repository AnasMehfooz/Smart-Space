<#
.SYNOPSIS
  Downloads the pinned cloudflared.exe that sharing uses, and verifies it (SHA-256 and Cloudflare's signature).

.DESCRIPTION
  Puts it in backend\bin\cloudflared.exe, where the backend looks for it in development; build_backend.ps1 copies it
  into the build (dist\smartspace-backend\bin\). Sharing runs it as a Cloudflare quick tunnel: no account, no cost.
  It is started with --no-autoupdate, so it never downloads anything by itself.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\fetch_cloudflared.ps1
#>
param([string]$Dest = (Join-Path $PSScriptRoot "..\backend\bin"))

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # Invoke-WebRequest is very slow with the progress bar

# Pinned release. To upgrade: change $Version and $Sha256 (download it once, check the signature, hash it).
$Version = "2026.12.0"
$Sha256 = "d0e5ea55d46d0d28e5b55029f5a960b08751594634eb75e43652aeeb0082bcba"
$Url = "https://github.com/cloudflare/cloudflared/releases/download/$Version/cloudflared-windows-amd64.exe"

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$target = Join-Path $Dest "cloudflared.exe"
if ((Test-Path $target) -and ((Get-FileHash $target -Algorithm SHA256).Hash -eq $Sha256)) {
    Write-Host "cloudflared $Version is already there: $target"
    exit 0
}

$tmp = "$target.download"
Write-Host "Downloading cloudflared $Version..."
Invoke-WebRequest -Uri $Url -OutFile $tmp -UseBasicParsing
$hash = (Get-FileHash $tmp -Algorithm SHA256).Hash
if ($hash -ne $Sha256) {
    Remove-Item $tmp -Force
    throw "SHA-256 mismatch for cloudflared: expected $Sha256, got $hash"
}
$sig = Get-AuthenticodeSignature $tmp
if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Subject -notmatch "Cloudflare, Inc\.") {
    Remove-Item $tmp -Force
    throw "cloudflared is not signed by Cloudflare (signature: $($sig.Status))"
}
Move-Item -Force $tmp $target
Write-Host "OK: $target"
