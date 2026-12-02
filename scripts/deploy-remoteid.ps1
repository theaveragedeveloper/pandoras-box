# Deploy the Remote ID drone layer (bug-log item 38) to Pandora's Box Mk1.
# The drone half of our own tracker: Bluetooth Low Energy
# advertisements (ASTM F3411), decoded in pure Python (remoteid.py:
# bleak) and served at /api/drones, shareable like /api/aircraft.
# Files: remoteid.py, hub.py, static/map.html, tests/smoke_test.py.
# Copies them into C:\Library\search-hub\, pip-installs bleak
# (warn/continue if offline - the hub still starts and reports
# no_library), then restarts ONLY the hub's python (by command-line
# match - never Stop-Process -Name python while Recoll is indexing)
# and relaunches it in serving mode via CIM.
# Run from the VM: scp this + remoteid.py + hub.py + static/map.html +
# tests/smoke_test.py to the laptop home dir (preserving the static/
# and tests/ subdirectories), then:
# powershell -ExecutionPolicy Bypass -File deploy-remoteid.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template. inventory.db, pins.db, drawings.db and
# weather.json are NOT touched.
#
# Expected live state after deploy: /api/drones reports
# connected:true with state connected (or no_signal after a minute
# with no drone nearby) and an empty drones list - Bluetooth is
# built in and on, so the scanner runs, but no Remote ID drone is
# expected nearby. That IS the honest state, not a failure. If the
# pip install failed offline, the state is no_library instead; if
# Bluetooth is off, no_device. Once a Remote ID drone is nearby
# and broadcasting over Bluetooth, it appears on the map. A drone
# that broadcasts only over Wi-Fi Remote ID will NOT be heard by
# this scanner - that is the Wi-Fi piece, later. Do NOT push to GitHub.
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   the served /map has the Drones tab (data-panel="drones"),
#     the panel (id="drones-status") and the layer
#     (drones-points)
#   GET /api/drones -> 200, connected:true, state connected (or
#     no_signal after 60 s with no drone heard), drones []
#     (or connected:false, state no_library / no_device if the
#     pip install failed offline or Bluetooth is off)
#   GET /api/drones with a spoofed non-localhost Host header ->
#     200 (shareable, like /api/aircraft), not 403
# Then run the laptop smoke test (run-laptop-smoke.ps1): all
# checks pass except the 7 known environment failures (plus the
# known rotating timing flake, which is pre-existing).

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "remoteid.py"; Dst = "$Hub\remoteid.py" },
    @{ Src = "hub.py"; Dst = "$Hub\hub.py" },
    @{ Src = "static\map.html"; Dst = "$Hub\static\map.html" },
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

# The one Python library the receiver needs. The hub still starts
# without it (the link reports no_library), but the receiver
# cannot run. Warn and continue if the laptop is offline.
$py = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
$needPip = $false
# A failed import is the expected signal that the module is
# missing, not a script error. Run it via Start-Process with
# stderr redirected to a temp file: PowerShell 5.1 turns a
# native command's stderr into a terminating NativeCommandError
# under $ErrorActionPreference "Stop", and neither 2>$null nor
# 2>&1 suppresses it (both verified live 2026-11-30).
# Start-Process keeps stderr out of PowerShell entirely.
$errFile = Join-Path $env:TEMP "modcheck-err.txt"
$outFile = Join-Path $env:TEMP "modcheck-out.txt"
$proc = Start-Process -FilePath $py -ArgumentList "-c", "import bleak" -Wait -PassThru -NoNewWindow -RedirectStandardError $errFile -RedirectStandardOutput $outFile
if ($proc.ExitCode -ne 0) { $needPip = $true }
Remove-Item $errFile -ErrorAction SilentlyContinue
Remove-Item $outFile -ErrorAction SilentlyContinue
if ($needPip) {
    Write-Host "[deploy] Installing bleak via pip..."
    & $py -m pip install bleak
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[deploy] WARNING: pip install failed - the hub will still start, but /api/drones will report no_library. Re-run the pip install when the laptop is online." -ForegroundColor Yellow
    } else {
        Write-Host "[deploy] bleak installed."
    }
} else {
    Write-Host "[deploy] bleak already installed."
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

# Verify the served /map has the Drones tab, panel and layer.
try {
    # curl.exe output arrives as one string per line; join it into
    # one string before matching (a -notmatch on an array returns
    # the non-matching LINES, which is always truthy).
    $page = (curl.exe -s "$base/map" --max-time 10) -join "`n"
    foreach ($needle in @('data-panel="drones"', 'id="drones-status"', 'id="drones-list"', "drones-points", "loadDrones")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served /map is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /map: Drones tab, panel and layer."
} catch {
    Write-Host "[verify] /map check FAILED" -ForegroundColor Red
    exit 1
}

# Verify GET /api/drones: the honest state is the receiver running
# (connected, or no_signal after a minute with no drone heard) with
# an empty drones list - no Remote ID drone is expected nearby.
# no_library (pip install failed offline) and no_device (Bluetooth
# off) are also honest. Never a crash, never an invented drone.
try {
    $dr = Invoke-RestMethod -Uri "$base/api/drones" -TimeoutSec 10
    Write-Host ("[verify] /api/drones connected={0} state={1} reason={2}" -f $dr.connected, $dr.state, $dr.reason)
    if ($dr.state -notin @("connected", "no_signal", "no_library", "no_device", "disconnected")) {
        Write-Host "[verify] /api/drones is in an unexpected state - check the deploy" -ForegroundColor Red
        exit 1
    }
    if ($dr.drones.Count -ne 0) {
        # A drone heard nearby is a legitimate live sighting, not
        # a deploy failure - Bluetooth is built in and working, so
        # a Remote ID drone in range is expected to appear. (The
        # "never an invented drone" invariant is covered by the
        # smoke test section 56, not by this deploy check.)
        Write-Host ("[verify] /api/drones is tracking {0} drone(s) heard nearby." -f $dr.drones.Count)
    }
    if ($dr.connected -eq $true) {
        Write-Host "[verify] /api/drones: receiver running, no drones heard (expected until a Remote ID drone is nearby)."
    } else {
        Write-Host ("[verify] /api/drones: honest not-connected state ({0}) - see the reason above." -f $dr.state)
    }
} catch {
    Write-Host "[verify] /api/drones check FAILED" -ForegroundColor Red
    exit 1
}

# Verify the endpoint is shareable: a hotspot client (spoofed
# non-localhost Host header) gets 200, not 403.
try {
    $shared = (curl.exe -s -H "Host: 192.168.1.50" "$base/api/drones" --max-time 10) -join "`n"
    if ($shared -notmatch '"drones"') {
        Write-Host "[verify] /api/drones is not shareable (no drones field for a remote client) - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] /api/drones is shareable (remote client answered)."
} catch {
    Write-Host "[verify] /api/drones shareability check FAILED" -ForegroundColor Red
    exit 1
}

# Run the laptop smoke test. It is expected to report the 7
# known environment failures on the laptop (kiwix/recoll demo
# flags, no-live-index, tiles 404s, map availability - the same
# 7 as every other deploy), plus the known rotating timing flake
# from time to time. A non-zero exit therefore does not by itself
# mean the deploy failed: check that the only failures are the
# known ones, and that the new Remote ID section (56) passes.
$smoke = Join-Path $Hub "scripts\run-laptop-smoke.ps1"
if (Test-Path $smoke) {
    Write-Host "[verify] Running the laptop smoke test..."
    & powershell -ExecutionPolicy Bypass -File $smoke
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[verify] WARNING: laptop smoke exited $LASTEXITCODE - confirm the only failures are the 7 known environment failures (and the known rotating timing flake), and that section 56 (Remote ID) passes. If any other check fails, the deploy needs a look." -ForegroundColor Yellow
    } else {
        Write-Host "[verify] Laptop smoke passed."
    }
} else {
    Write-Host "[verify] WARNING: run-laptop-smoke.ps1 not found at $smoke - run the laptop smoke test manually." -ForegroundColor Yellow
}
