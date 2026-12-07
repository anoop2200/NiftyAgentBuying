$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = ".venv\Scripts\python.exe"
$port = if ($env:OBA_PORT) { $env:OBA_PORT } else { "8780" }          # same default as src/oba/__main__.py (PORT)
$url = "http://127.0.0.1:$port"
Write-Host "Nifty options platform - SHADOW live session (no orders are ever sent)" -ForegroundColor Cyan

if (-not (Test-Path $py)) { Write-Host "Python environment missing (.venv). Create it and run: .venv\Scripts\pip install -e ." -ForegroundColor Red; Read-Host "Press Enter"; exit 1 }

# 1. Control-room UI: rebuild when the source is newer than the last build (needs Node/npm; skipped if npm is missing)
$dist = "ui\dist\index.html"
$newestSrc = Get-ChildItem "ui\src", "ui\index.html", "ui\package.json" -Recurse -File | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not (Test-Path $dist) -or (Get-Item $dist).LastWriteTime -lt $newestSrc.LastWriteTime) {
    if (Get-Command npm -ErrorAction SilentlyContinue) {
        Write-Host "Building the control-room UI (about 20 s) ..." -ForegroundColor DarkGray
        Push-Location ui
        try {
            if (-not (Test-Path "node_modules")) { npm install --no-audit --no-fund | Out-Null }
            npm run build | Out-Null
        } finally { Pop-Location }
        if ($LASTEXITCODE -ne 0) { Write-Host "UI build failed: the control room may show an older screen." -ForegroundColor Yellow }
    } elseif (-not (Test-Path $dist)) {
        Write-Host "UI not built and npm not found: install Node.js, then run 'npm install' and 'npm run build' in the ui folder." -ForegroundColor Yellow
    }
}

# 2. Lab worker: separate low-priority process for research (history, ML models, backtests). Needs no token.
#    A worker started before the code changed is restarted when it is idle, so it always runs the current code.
$codeTime = (Get-ChildItem "src\oba" -Recurse -Filter *.py | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime
$workers = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match "oba lab-worker" })
foreach ($w in $workers) {
    if ($w.CreationDate -lt $codeTime) {
        & $py -m oba lab-status *> $null
        if ($LASTEXITCODE -eq 0) {
            Stop-Process -Id $w.ProcessId -Force
            Write-Host "Restarted the Lab worker to load the updated code." -ForegroundColor DarkGray
            $workers = @()
        } else {
            Write-Host "Lab worker is busy with research on older code; it keeps going and picks up the new code at the next start." -ForegroundColor DarkYellow
        }
    }
}
if (-not $workers) {
    Start-Process -FilePath $py -ArgumentList "-m", "oba", "lab-worker" -WindowStyle Minimized
    Write-Host "Lab worker started (minimised window)." -ForegroundColor DarkGray
}

# 3. PIN for the control room (this session only)
$pin = Read-Host "Choose a PIN for the control room"
if (-not $pin) { Write-Host "PIN is required." -ForegroundColor Red; Read-Host "Press Enter"; exit 1 }

# 4. Open the browser as soon as the control room answers (up to 3 minutes: the instrument master may download first)
Start-Job -ArgumentList $url -ScriptBlock {
    param($u)
    for ($i = 0; $i -lt 90; $i++) {
        try { Invoke-WebRequest -Uri $u -UseBasicParsing -TimeoutSec 2 | Out-Null; Start-Process $u; return } catch { Start-Sleep -Seconds 2 }
    }
} | Out-Null

# 5. Live shadow session. Token: the one saved (DPAPI-encrypted) by an earlier start; exit code 3 = none / expired -> ask once.
& $py -m oba live $pin
$code = $LASTEXITCODE
if ($code -eq 3) {
    $sec = Read-Host "Paste today's Dhan access token (hidden; saved encrypted for this Windows user)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    $env:DHAN_ACCESS_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    if ($env:DHAN_ACCESS_TOKEN) { & $py -m oba live $pin; $code = $LASTEXITCODE }
    Remove-Item Env:\DHAN_ACCESS_TOKEN -ErrorAction SilentlyContinue
}

# 6. No live session possible (weekend, holiday, no token, Dhan unreachable): open the control room in REVIEW mode
#    on the same data - trades, research, settings, the Needs-you list and token entry. Nothing trades in this mode.
if ($code -ne 0) {
    Write-Host ""
    Write-Host "No live session now. Opening the control room in REVIEW mode (no market feed, nothing trades)." -ForegroundColor Cyan
    Write-Host "Control room: $url   (close this window or press Ctrl+C to stop)" -ForegroundColor Cyan
    & $py -m oba review $pin
}

# 7. After-close research (evaluation, ML dataset and models, post-mortems) runs in the Lab worker. Show it until done.
$t0 = Get-Date
while ($true) {
    $st = & $py -m oba lab-status 2>$null
    if ($LASTEXITCODE -ne 1) { break }
    $mins = [int]((Get-Date) - $t0).TotalMinutes
    Write-Host ("[{0:HH:mm}] RESEARCH RUNNING - please do not shut down this PC: {1}" -f (Get-Date), $st) -ForegroundColor Yellow
    if ($mins -ge 25) { Write-Host "Still running after 25 min. Jobs resume next start if you shut down now (checkpointed)." -ForegroundColor DarkYellow; break }
    Start-Sleep -Seconds 30
}
if ($LASTEXITCODE -eq 0) { Write-Host "All research finished - safe to shut down." -ForegroundColor Green }
Read-Host "Session ended. Press Enter to close"
