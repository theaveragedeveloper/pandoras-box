# Deploy the map fixes for bug-log items 46, 47 and 48 to Pandora's Box Mk1.
# 46: the ATAK area picker was always visible - .tb-group sets
# display:inline-flex, which beats the [hidden] attribute's default
# display:none. A .tb-group[hidden] rule now restores the hiding.
# 47: the slide-out panel overlaid the right 340px of the map with
# no minimise. Now it docks (the map gives up the panel width and
# map.resize() is called), collapses to a slim side tab when closed,
# and has a minimise button inside the tab bar.
# 48: the ATAK zoom was clamped to the layer's range (z12-15 / z10-12).
# The clamp is gone - ATAK is free like the vector styles, and the
# vector street map under the raster fills in outside the range.
# Files: static/map.html, tests/smoke_test.py. Copies them into
# C:\Library\search-hub\, then restarts ONLY the hub's python (by
# command-line match - never stop python by name while Recoll is
# indexing) and relaunches it in serving mode via CIM.
# Run from the VM: scp this + static/map.html + tests/smoke_test.py
# to the laptop home dir (preserving the static/, tests/ and
# scripts/ subdirectories), then:
# powershell -ExecutionPolicy Bypass -File scripts\deploy-map-46-47-48.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template. inventory.db, pins.db, drawings.db and
# weather.json are NOT touched. Do NOT push to GitHub (a separate
# step does the push).
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   the served /map has the hidden-group rule, the side tab, the
#     minimise button, the dock rule, and map.resize() in the
#     panel open/close functions
# Then run the laptop smoke test (run-laptop-smoke.ps1): all
# checks pass except the 7 known environment failures (plus the
# known rotating timing flake, which is pre-existing). Sections
# 46-48 (the new checks) must pass live.

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "static\map.html"; Dst = "$Hub\static\map.html" },
    @{ Src = "tests\smoke_test.py"; Dst = "$Hub\tests\smoke_test.py" },
    @{ Src = "scripts\deploy-map-46-47-48.ps1"; Dst = "$Hub\scripts\deploy-map-46-47-48.ps1" }
)

foreach ($f in $files) {
    $src = Join-Path $HomeDir $f.Src
    if (-not (Test-Path $src)) {
        Write-Host "[deploy] MISSING source: $src - did you scp the files first?" -ForegroundColor Red
        exit 1
    }
    Copy-Item $src $f.Dst -Force
    $sz = (Get-Item $f.Dst).Length
    Write-Host ("[deploy] {0} -> {1} ({2} bytes)" -f $f.Src, $f.Dst, $sz)
}

# Restart ONLY the hub's python (command-line match). Recoll's
# filters also run as python - never stop python by name.
$hubProc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'hub\.py' }
if ($hubProc) {
    foreach ($p in $hubProc) {
        Write-Host ("[deploy] Stopping hub python PID {0}..." -f $p.ProcessId)
        Stop-Process -Id $p.ProcessId -Force
    }
    Start-Sleep -Seconds 2
} else {
    Write-Host "[deploy] No hub python running - will start it fresh."
}

# Relaunch in serving mode, detached via CIM (survives SSH teardown).
$cmd = 'cmd /c "C:\Library\search-hub\launch-hub-serve.bat"'
$rc = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd }
if ($rc.ReturnValue -ne 0) {
    Write-Host ("[deploy] CIM launch failed, ReturnValue={0}" -f $rc.ReturnValue) -ForegroundColor Red
    exit 1
}
Write-Host ("[deploy] CIM launch OK, PID {0}" -f $rc.ProcessId)

# Wait for the hub to answer health.
$base = "http://127.0.0.1:8899"
$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        $h = Invoke-RestMethod -Uri "$base/api/health" -TimeoutSec 5
        Write-Host ("[verify] /api/health ok={0} sources={1} plugins={2}" -f $h.ok, $h.sources, $h.plugins)
        $ok = $true
        break
    } catch {
        Start-Sleep -Seconds 2
    }
}
if (-not $ok) {
    Write-Host "[verify] /api/health FAILED after 60s" -ForegroundColor Red
    exit 1
}

# Verify the served /map carries the three fixes.
try {
    $page = (curl.exe -s "$base/map" --max-time 10) -join "`n"
    foreach ($needle in @('.tb-group[hidden] { display: none; }', 'id="side-tab"', 'id="side-minimize"', 'body.panel-open #map', 'map.resize()')) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served /map is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /map: hidden-group rule, side tab, minimise button, dock rule, map.resize() all present."
} catch {
    Write-Host "[verify] /map check FAILED" -ForegroundColor Red
    exit 1
}

# Run the laptop smoke test. It is expected to report the 7
# known environment failures on the laptop (kiwix/recoll demo
# flags, no-live-index, tiles 404s, map availability - the same
# 7 as every other deploy), plus the known rotating timing flake
# from time to time. A non-zero exit therefore does not by itself
# mean the deploy failed: check that the only failures are the
# known ones, and that the new checks (items 46-48) pass.
$smoke = Join-Path $Hub "scripts\run-laptop-smoke.ps1"
if (Test-Path $smoke) {
    Write-Host "[verify] Running the laptop smoke test..."
    & powershell -ExecutionPolicy Bypass -File $smoke
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[verify] WARNING: laptop smoke exited $LASTEXITCODE - confirm the only failures are the 7 known environment failures (and the known rotating timing flake), and that the item 46-48 checks pass. If any other check fails, the deploy needs a look." -ForegroundColor Yellow
    } else {
        Write-Host "[verify] Laptop smoke passed."
    }
} else {
    Write-Host "[verify] WARNING: run-laptop-smoke.ps1 not found at $smoke - run the laptop smoke test manually." -ForegroundColor Yellow
}
