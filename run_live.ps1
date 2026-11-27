$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
Write-Host "Nifty options platform - SHADOW live session (no orders are ever sent)" -ForegroundColor Cyan

# Lab worker: separate low-priority process that runs queued research (strategy generation, backtests). Needs no token.
if (-not (Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match "lab-worker" })) {
    Start-Process -FilePath ".venv\Scripts\python.exe" -ArgumentList "-m","oba","lab-worker" -WindowStyle Minimized
    Write-Host "Lab worker started (minimised window)." -ForegroundColor DarkGray
}

$pin = Read-Host "Choose a PIN for the control room"
if (-not $pin) { Write-Host "PIN is required." -ForegroundColor Red; Read-Host "Press Enter"; exit 1 }
if (-not (Test-Path "ui\dist\index.html")) { Write-Host "UI not built: run 'npm run build' in the ui folder first." -ForegroundColor Yellow }

# open the control room once the server is up
Start-Job -ScriptBlock { Start-Sleep -Seconds 15; Start-Process "http://127.0.0.1:8765" } | Out-Null

# 1st try: the token saved (DPAPI-encrypted) by an earlier start. Exit code 3 = none saved / expired -> ask once.
& ".venv\Scripts\python.exe" -m oba live $pin
if ($LASTEXITCODE -eq 3) {
    $sec = Read-Host "Paste today's Dhan access token (hidden; saved encrypted for this Windows user)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    $env:DHAN_ACCESS_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    if ($env:DHAN_ACCESS_TOKEN) { & ".venv\Scripts\python.exe" -m oba live $pin }
    Remove-Item Env:\DHAN_ACCESS_TOKEN -ErrorAction SilentlyContinue
}
# After-close research (evaluation, ML dataset, post-mortem) runs in the Lab worker. Show it until it is done.
$t0 = Get-Date
while ($true) {
    $st = & ".venv\Scripts\python.exe" -m oba lab-status 2>$null
    if ($LASTEXITCODE -ne 1) { break }
    $mins = [int]((Get-Date) - $t0).TotalMinutes
    Write-Host ("[{0:HH:mm}] RESEARCH RUNNING - please do not shut down this PC: {1}" -f (Get-Date), $st) -ForegroundColor Yellow
    if ($mins -ge 25) { Write-Host "Still running after 25 min. Jobs resume next start if you shut down now (checkpointed)." -ForegroundColor DarkYellow; break }
    Start-Sleep -Seconds 30
}
if ($LASTEXITCODE -eq 0) { Write-Host "All research finished - safe to shut down." -ForegroundColor Green }
Read-Host "Session ended. Press Enter to close"
