# Deploy the Power management calculator + nav dropdowns (2026-11-28)
# to Pandora's Box Mk1. New power_calc.py (pure calculator logic +
# device library + SQLite store), hub.py (Hub.power_state() /
# power_write() + GET/POST /api/power, localhost-only), static/ui.html
# (dropdown menus under each top-nav item + a new power view
# ?view=power reachable from the Inventory dropdown), tests/smoke_test.py
# (section 46). Copies the files into C:\Library\search-hub\, then
# restarts ONLY the hub's python (by command-line match - never
# Stop-Process -Name python while Recoll is indexing) and relaunches
# it in serving mode via CIM.
# Run from the VM: scp this + power_calc.py + hub.py +
# static/ui.html + tests/smoke_test.py to the laptop home dir
# (preserving the static/ and tests/ subdirectories), then:
# powershell -ExecutionPolicy Bypass -File deploy-power.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template, and the store defaults to power.db next to
# hub.py (config "power_db" can point it elsewhere). inventory.db,
# pins.db and drawings.db are NOT touched.
#
# EXPECTED live state: the tool starts EMPTY (no generator, battery,
# or devices invented for the owner) - GET /api/power returns the empty
# setup with zero totals. The script POSTs one test setup (100 W load
# on a 1000 Wh usable battery -> 10 hours), verifies the math, then
# POSTs the empty setup back so the live store is left empty.
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   /api/power -> empty setup, totals zero, generator/battery null
#   the served Command Center contains the nav dropdowns and the
#     Power management link, and the power view renders
#   /api/frequencies still returns 91 entries (Radio tile intact)
# Then run the laptop smoke test (run-laptop-smoke.ps1): all checks
# pass except the 7 known environment failures (plus the known
# rotating timing flake, which is pre-existing). Do NOT push to
# GitHub.

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "power_calc.py"; Dst = "$Hub\power_calc.py" },
    @{ Src = "hub.py"; Dst = "$Hub\hub.py" },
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

# Restart ONLY the hub's python (command-line match). Recoll's filters
# also run as python - never Stop-Process -Name python.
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

# Wait for the hub to answer health (it binds 8899; the routing graph
# loads lazily on the first route, so health should come up quickly).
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

# Verify the power endpoint serves the empty setup (the tool starts
# empty - no generator, battery, or devices invented for the owner).
try {
    $p = Invoke-RestMethod -Uri "$base/api/power" -TimeoutSec 15
    Write-Host ("[verify] /api/power devices={0} peak={1} generator={2} battery={3}" -f $p.setup.devices.Count, $p.totals.peak_w, ($null -eq $p.generator), ($null -eq $p.battery))
    if ($p.setup.devices.Count -ne 0 -or $p.totals.peak_w -ne 0 -or $null -ne $p.generator -or $null -ne $p.battery) {
        Write-Host "[verify] /api/power is not the empty setup - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] /api/power serves the empty setup."
} catch {
    Write-Host "[verify] /api/power FAILED" -ForegroundColor Red
    exit 1
}

# POST one test setup (100 W load on a 1000 Wh usable battery) and
# verify the math (10 hours), then POST the empty setup back so the
# live store is left empty. POSTs need the hub's Origin header.
$testSetup = @{
    devices = @(@{ name = "Test load"; running_w = 100; surge_w = 100; qty = 1; hours_per_day = 24 })
    generator = @{}
    battery = @{ capacity_wh = 1000; inverter_w = 500; efficiency_pct = 100; dod_pct = 100 }
} | ConvertTo-Json -Depth 5
$emptySetup = @{ devices = @(); generator = @{}; battery = @{} } | ConvertTo-Json -Depth 5
try {
    $r = Invoke-RestMethod -Uri "$base/api/power" -Method Post -ContentType "application/json" -Headers @{ Origin = "$base" } -Body $testSetup -TimeoutSec 15
    Write-Host ("[verify] POST test setup: battery runtime={0} h (expect 10)" -f $r.battery.runtime_hours)
    if ($r.battery.runtime_hours -ne 10) {
        Write-Host "[verify] Battery math wrong (expected 10 h) - check the deploy" -ForegroundColor Red
        exit 1
    }
    $r2 = Invoke-RestMethod -Uri "$base/api/power" -Method Post -ContentType "application/json" -Headers @{ Origin = "$base" } -Body $emptySetup -TimeoutSec 15
    if ($r2.setup.devices.Count -ne 0) {
        Write-Host "[verify] Reset to empty setup FAILED - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] Test setup math correct (10 h); live store reset to empty."
} catch {
    Write-Host "[verify] POST /api/power FAILED" -ForegroundColor Red
    exit 1
}

# Verify the served Command Center has the nav dropdowns, the Power
# management link, and the power view.
try {
    # curl.exe output arrives as one string per line; -notmatch on
    # an array returns the non-matching LINES (always truthy), so
    # join the page into one string before matching (2026-11-28:
    # the un-joined check falsely reported "missing nav-menu" on a
    # page that had it).
    $page = (curl.exe -s "$base/" --max-time 10) -join "`n"
    foreach ($needle in @("nav-menu", "Power management", "power-view", "/api/power")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served homepage is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served homepage has nav dropdowns, Power management link, and power view."
} catch {
    Write-Host "[verify] Homepage check FAILED" -ForegroundColor Red
    exit 1
}
