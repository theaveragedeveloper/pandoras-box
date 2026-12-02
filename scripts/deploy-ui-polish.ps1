# Deploy the whole-UI polish (bug-log item 44) to Pandora's Box Mk1.
# Visual/UX polish only, no functionality change: one radius scale
# (6/8/12px), one type scale (11/12/13/14/16/18/22/26px), one menu
# shadow and one modal shadow (as tokens), visible keyboard focus
# on the map page, shared panel/toolbar control rules, a
# coarse-pointer 44px touch rule on the map, and one shared
# .empty-state class per page.
# Files: static/ui.html, static/map.html, tests/smoke_test.py.
# Copies them into C:\Library\search-hub\, then restarts ONLY
# the hub's python (by command-line match - never stop python
# by name while Recoll is indexing) and relaunches it in
# serving mode via CIM.
# Run from the VM: scp this + static/ui.html + static/map.html
# + tests/smoke_test.py to the laptop home dir (preserving the
# static/, tests/ and scripts/ subdirectories), then:
# powershell -ExecutionPolicy Bypass -File scripts\deploy-ui-polish.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template. inventory.db, pins.db, drawings.db and
# weather.json are NOT touched. Do NOT push to GitHub.
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   the served / (ui.html) has the radius, type and shadow
#     tokens and the .empty-state class
#   the served /map has the radius, type and shadow tokens,
#     the global :focus-visible ring, the coarse-pointer touch
#     rule, and the .empty-state class
#   the hub still serves the map, the aircraft/drones layers
#     and the radio endpoints exactly as before (no
#     functionality change)
# Then run the laptop smoke test (run-laptop-smoke.ps1): all
# checks pass except the 7 known environment failures (plus the
# known rotating timing flake, which is pre-existing). Section
# 60 (UI polish) must pass live.

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "static\ui.html"; Dst = "$Hub\static\ui.html" },
    @{ Src = "static\map.html"; Dst = "$Hub\static\map.html" },
    @{ Src = "tests\smoke_test.py"; Dst = "$Hub\tests\smoke_test.py" },
    @{ Src = "scripts\deploy-ui-polish.ps1"; Dst = "$Hub\scripts\deploy-ui-polish.ps1" }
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

# Verify the served / (ui.html) has the polish: the radius,
# type and shadow tokens, and the shared .empty-state class.
try {
    # curl.exe output arrives as one string per line; join it into
    # one string before matching (a -notmatch on an array returns
    # the non-matching LINES, which is always truthy).
    $page = (curl.exe -s "$base/" --max-time 10) -join "`n"
    foreach ($needle in @("--radius-sm:", "--radius-md:", "--radius-lg:", "--text-xs:", "--text-3xl:", "--shadow-menu:", "--shadow-modal:", ".empty-state {", "var(--radius-sm)", "var(--text-xl)")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served / is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /: radius, type and shadow tokens, .empty-state."
} catch {
    Write-Host "[verify] / check FAILED" -ForegroundColor Red
    exit 1
}

# Verify the served /map has the polish: the same tokens, the
# global :focus-visible ring, the coarse-pointer touch rule, the
# slide-out shadow, and the shared .empty-state class.
try {
    $page = (curl.exe -s "$base/map" --max-time 10) -join "`n"
    foreach ($needle in @("--radius-sm:", "--text-xs:", "--shadow-menu:", ".empty-state {", ":focus-visible {", "@media (pointer: coarse)", "box-shadow: var(--shadow-menu)")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served /map is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /map: tokens, focus ring, touch rule, slide-out shadow, .empty-state."
} catch {
    Write-Host "[verify] /map check FAILED" -ForegroundColor Red
    exit 1
}

# Verify nothing functional regressed: the radio endpoints
# still answer with their honest states (the polish changed
# no Python and no API).
try {
    $ac = Invoke-RestMethod -Uri "$base/api/aircraft" -TimeoutSec 10
    Write-Host ("[verify] /api/aircraft connected={0} state={1}" -f $ac.connected, $ac.state)
    $dr = Invoke-RestMethod -Uri "$base/api/drones" -TimeoutSec 10
    Write-Host ("[verify] /api/drones connected={0} state={1}" -f $dr.connected, $dr.state)
} catch {
    Write-Host "[verify] Radio endpoint check FAILED" -ForegroundColor Red
    exit 1
}

# Run the laptop smoke test. It is expected to report the 7
# known environment failures on the laptop (kiwix/recoll demo
# flags, no-live-index, tiles 404s, map availability - the same
# 7 as every other deploy), plus the known rotating timing flake
# from time to time. A non-zero exit therefore does not by itself
# mean the deploy failed: check that the only failures are the
# known ones, and that the new UI polish section (60) passes.
$smoke = Join-Path $Hub "scripts\run-laptop-smoke.ps1"
if (Test-Path $smoke) {
    Write-Host "[verify] Running the laptop smoke test..."
    & powershell -ExecutionPolicy Bypass -File $smoke
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[verify] WARNING: laptop smoke exited $LASTEXITCODE - confirm the only failures are the 7 known environment failures (and the known rotating timing flake), and that section 60 (UI polish) passes. If any other check fails, the deploy needs a look." -ForegroundColor Yellow
    } else {
        Write-Host "[verify] Laptop smoke passed."
    }
} else {
    Write-Host "[verify] WARNING: run-laptop-smoke.ps1 not found at $smoke - run the laptop smoke test manually." -ForegroundColor Yellow
}
