# Deploy map items 20-26 (2026-11-28) to Pandora's Box Mk1.
# 20 Light default + pin/drawing legibility; 21 slide-out panels;
# 22 ATAK area picker labels; 23 drawing measurements, shape
# editing, notes, import/export; 24 freehand draw tool; 25 thinner
# header + compact-on-scroll; 26 Radio tab on the top nav.
# Files: static/map.html, static/ui.html, hub.py, drawings.py,
# tests/smoke_test.py. Copies them into C:\Library\search-hub\,
# then restarts ONLY the hub's python (by command-line match -
# never Stop-Process -Name python while Recoll is indexing) and
# relaunches it in serving mode via CIM.
# Run from the VM: scp this + hub.py + drawings.py +
# static/map.html + static/ui.html + tests/smoke_test.py to the
# laptop home dir (preserving the static/ and tests/
# subdirectories), then:
# powershell -ExecutionPolicy Bypass -File deploy-map-20-26.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template. inventory.db, pins.db and drawings.db are
# NOT touched - the script only POSTs one test drawing with a
# note and deletes it again, leaving the live store unchanged.
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   the served /map defaults to Light ("Light - main map"
#     selected), has the slide-out (side-panel, Panels button),
#     the ATAK picker labels, the Freehand tool, and the
#     import/export controls
#   the served homepage has the compact header rules and the
#     Radio tab (radio-view-link, data-radio-group)
#   POST one test drawing (line + note) -> the note round-trips
#     through GET /api/drawings, then DELETE it again
# Then run the laptop smoke test (run-laptop-smoke.ps1): all
# checks pass except the 7 known environment failures (plus the
# known rotating timing flake, which is pre-existing). Do NOT
# push to GitHub.

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "hub.py"; Dst = "$Hub\hub.py" },
    @{ Src = "drawings.py"; Dst = "$Hub\drawings.py" },
    @{ Src = "static\map.html"; Dst = "$Hub\static\map.html" },
    @{ Src = "static\ui.html"; Dst = "$Hub\static\ui.html" },
    @{ Src = "tests\smoke_test.py"; Dst = "$Hub\tests\smoke_test.py" }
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
# filters also run as python - never Stop-Process -Name python.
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

# Verify the served /map (item 20 default, item 21 slide-out,
# item 22 ATAK labels, item 23 import/export, item 24 freehand).
try {
    # curl.exe output arrives as one string per line; join it into
    # one string before matching (a -notmatch on an array returns
    # the non-matching LINES, which is always truthy).
    $page = (curl.exe -s "$base/map" --max-time 10) -join "`n"
    foreach ($needle in @('value="light" selected', "main map", "side-panel", "panels-toggle", "Braintree", "data-tool=`"freehand`"", "draw-export", "draw-import", "draw-note")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served /map is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /map: Light default, slide-out, ATAK labels, Freehand, import/export, note field."
} catch {
    Write-Host "[verify] /map check FAILED" -ForegroundColor Red
    exit 1
}

# Verify the served homepage (item 25 compact header, item 26
# Radio tab).
try {
    $page = (curl.exe -s "$base/" --max-time 10) -join "`n"
    foreach ($needle in @("site-header.compact", "radio-view-link", "data-radio-group=`"noaa`"", "data-radio-group=`"ham`"", "data-radio-group=`"gmrs`"")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served homepage is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served homepage: compact header rules and Radio tab."
} catch {
    Write-Host "[verify] Homepage check FAILED" -ForegroundColor Red
    exit 1
}

# POST one test drawing (a line with a note) and verify the note
# round-trips through GET /api/drawings, then DELETE it again so
# the live store is left unchanged. POSTs need the hub's Origin
# header.
$testDrawing = @{
    action = "add"
    drawing = @{
        id = "deploy-test-20261128"
        label = "Deploy test line"
        type = "other"
        note = "Deploy test note - delete me"
        kind = "line"
        geometry = @{ points = @(@(42.20, -71.00), @(42.21, -71.01)) }
    }
} | ConvertTo-Json -Depth 5
try {
    $r = Invoke-RestMethod -Uri "$base/api/drawings" -Method Post -ContentType "application/json" -Headers @{ Origin = "$base" } -Body $testDrawing -TimeoutSec 15
    $id = $r.drawing.id
    Write-Host ("[verify] POST test drawing: id={0}" -f $id)
    $list = Invoke-RestMethod -Uri "$base/api/drawings" -TimeoutSec 15
    $found = $list.drawings | Where-Object { $_.id -eq $id }
    if (-not $found -or $found.note -ne "Deploy test note - delete me") {
        Write-Host "[verify] Test drawing note did not round-trip - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] Test drawing note round-trips through GET /api/drawings."
    $del = @{ action = "delete"; id = $id } | ConvertTo-Json
    Invoke-RestMethod -Uri "$base/api/drawings" -Method Post -ContentType "application/json" -Headers @{ Origin = "$base" } -Body $del -TimeoutSec 15 | Out-Null
    $list2 = Invoke-RestMethod -Uri "$base/api/drawings" -TimeoutSec 15
    if ($list2.drawings | Where-Object { $_.id -eq $id }) {
        Write-Host "[verify] Test drawing was NOT deleted - check the live store" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] Test drawing deleted; live drawings store unchanged."
} catch {
    Write-Host "[verify] Drawings round-trip FAILED" -ForegroundColor Red
    exit 1
}
