# Deploy the ADS-B plane layer (bug-log item 37) to Pandora's Box Mk1.
# Our own drone+plane tracker, plane half first: the RTL-SDR on
# 1090 MHz, decoded in pure Python (adsb.py: pyrtlsdr + pyModeS +
# numpy) and served at /api/aircraft, shareable like /api/repeaters.
# Files: adsb.py, hub.py, static/map.html, tests/smoke_test.py.
# Copies them into C:\Library\search-hub\, pip-installs the three
# Python libraries (warn/continue if offline - the hub still starts
# and reports no_library), places rtlsdr.dll next to adsb.py so
# pyrtlsdr can load it (see adsb.py: it adds its own directory to
# the DLL search path), then restarts ONLY the hub's python (by
# command-line match - never Stop-Process -Name python while Recoll
# is indexing) and relaunches it in serving mode via CIM.
# Run from the VM: scp this + adsb.py + hub.py + static/map.html +
# tests/smoke_test.py to the laptop home dir (preserving the static/
# and tests/ subdirectories), then:
# powershell -ExecutionPolicy Bypass -File deploy-adsb.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template. inventory.db, pins.db, drawings.db and
# weather.json are NOT touched.
#
# Expected live state after deploy: /api/aircraft reports
# connected:false with state no_device and a human reason - the
# dongle is plugged in but the Zadig WinUSB driver is NOT installed
# yet, so there is no device for pyrtlsdr to open. That IS the
# honest state, not a failure. Once the Zadig driver is installed
# (install-sdr-drivers.ps1 + the one GUI click), the receiver
# reports connected and aircraft appear. Do NOT push to GitHub.
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   the served /map has the Aircraft tab (data-panel="aircraft"),
#     the panel (id="aircraft-status") and the layer
#     (aircraft-points)
#   GET /api/aircraft -> 200, connected:false, state no_device
#     (or no_library if the pip install failed offline), aircraft []
#   GET /api/aircraft with a spoofed non-localhost Host header ->
#     200 (shareable, like /api/repeaters), not 403
# Then run the laptop smoke test (run-laptop-smoke.ps1): all
# checks pass except the 7 known environment failures (plus the
# known rotating timing flake, which is pre-existing).

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "adsb.py"; Dst = "$Hub\adsb.py" },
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

# The three Python libraries the receiver needs. The hub still
# starts without them (the link reports no_library), but the
# receiver cannot run. Warn and continue if the laptop is offline.
$py = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
$needPip = $false
foreach ($mod in @("rtlsdr", "pyModeS", "numpy")) {
    # A failed import is the expected signal that the module is
    # missing, not a script error. Run it via Start-Process with
    # stderr redirected to a temp file: PowerShell 5.1 turns a
    # native command's stderr into a terminating NativeCommandError
    # under $ErrorActionPreference "Stop", and neither 2>$null
    # nor 2>&1 suppresses it (both verified live 2026-11-30).
    # Start-Process keeps stderr out of PowerShell entirely.
    $errFile = Join-Path $env:TEMP "modcheck-err.txt"
    $outFile = Join-Path $env:TEMP "modcheck-out.txt"
    $proc = Start-Process -FilePath $py -ArgumentList "-c", "import $mod" -Wait -PassThru -NoNewWindow -RedirectStandardError $errFile -RedirectStandardOutput $outFile
    if ($proc.ExitCode -ne 0) { $needPip = $true }
    Remove-Item $errFile -ErrorAction SilentlyContinue
    Remove-Item $outFile -ErrorAction SilentlyContinue
}
if ($needPip) {
    # The [lib] extra is required, not optional: pyrtlsdr 0.4+
    # binds rtlsdr_set_dithering and the GPIO helpers at import
    # time, and only the librtlsdr fork's bundled DLL (from
    # pyrtlsdrlib) exports them. A plain `pip install pyrtlsdr`
    # fails to import against both the SDR++ DLL and the
    # rtl-sdr-blog release DLL (verified live 2026-11-30).
    Write-Host "[deploy] Installing pyrtlsdr[lib] + pyModeS + numpy via pip..."
    & $py -m pip install "pyrtlsdr[lib]" pyModeS numpy
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[deploy] WARNING: pip install failed - the hub will still start, but /api/aircraft will report no_library. Re-run the pip install when the laptop is online." -ForegroundColor Yellow
    } else {
        Write-Host "[deploy] pyrtlsdr[lib] + pyModeS + numpy installed."
    }
} else {
    Write-Host "[deploy] pyrtlsdr + pyModeS + numpy already installed."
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

# No rtlsdr.dll is placed next to adsb.py: pyrtlsdrlib (from
# the [lib] extra above) bundles the librtlsdr DLL that
# pyrtlsdr loads. A stale hub rtlsdr.dll would take precedence
# over the bundled one and break the import (it lacks
# rtlsdr_set_dithering), so delete any that an earlier deploy
# left behind. This runs AFTER the hub is stopped: the running
# hub has the DLL loaded, so Windows refuses to delete it
# while the process is alive. (The SDR++ folder keeps its own
# DLL for SDR++ itself - that one is untouched.)
$hubDll = Join-Path $Hub "rtlsdr.dll"
$hubDllOld = Join-Path $Hub "rtlsdr.dll_old"
foreach ($stale in @($hubDll, $hubDllOld)) {
    if (Test-Path $stale) {
        Remove-Item $stale -Force
        Write-Host ("[deploy] Removed stale {0} (pyrtlsdrlib provides the DLL now)." -f (Split-Path $stale -Leaf))
    }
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

# Verify the served /map has the Aircraft tab, panel and layer.
try {
    # curl.exe output arrives as one string per line; join it into
    # one string before matching (a -notmatch on an array returns
    # the non-matching LINES, which is always truthy).
    $page = (curl.exe -s "$base/map" --max-time 10) -join "`n"
    foreach ($needle in @('data-panel="aircraft"', 'id="aircraft-status"', 'id="aircraft-list"', "aircraft-points", "loadAircraft")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served /map is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /map: Aircraft tab, panel and layer."
} catch {
    Write-Host "[verify] /map check FAILED" -ForegroundColor Red
    exit 1
}

# Verify GET /api/aircraft: the honest state until the Zadig driver
# is installed is connected:false with state no_device (or
# no_library if the pip install / dll step failed offline), and an
# empty aircraft list. Never a crash, never an invented aircraft.
try {
    $air = Invoke-RestMethod -Uri "$base/api/aircraft" -TimeoutSec 10
    Write-Host ("[verify] /api/aircraft connected={0} state={1} reason={2}" -f $air.connected, $air.state, $air.reason)
    if ($air.connected -ne $false -or $air.state -notin @("no_library", "no_device", "no_signal", "disconnected")) {
        Write-Host "[verify] /api/aircraft is in an unexpected state - check the deploy" -ForegroundColor Red
        exit 1
    }
    if ($air.aircraft.Count -ne 0) {
        Write-Host "[verify] /api/aircraft reports aircraft with no driver installed - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] /api/aircraft: honest no-device state (expected until the Zadig driver is installed)."
} catch {
    Write-Host "[verify] /api/aircraft check FAILED" -ForegroundColor Red
    exit 1
}

# Verify the endpoint is shareable: a hotspot client (spoofed
# non-localhost Host header) gets 200, not 403.
try {
    $shared = (curl.exe -s -H "Host: 192.168.1.50" "$base/api/aircraft" --max-time 10) -join "`n"
    if ($shared -notmatch '"aircraft"') {
        Write-Host "[verify] /api/aircraft is not shareable (no aircraft field for a remote client) - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host "[verify] /api/aircraft is shareable (remote client answered)."
} catch {
    Write-Host "[verify] /api/aircraft shareability check FAILED" -ForegroundColor Red
    exit 1
}

# Run the laptop smoke test. It is expected to report the 7
# known environment failures on the laptop (kiwix/recoll demo
# flags, no-live-index, tiles 404s, map availability - the same
# 7 as every other deploy), plus the known rotating timing flake
# from time to time. A non-zero exit therefore does not by itself
# mean the deploy failed: check that the only failures are the
# known ones, and that the new ADS-B section (55) passes.
$smoke = Join-Path $Hub "scripts\run-laptop-smoke.ps1"
if (Test-Path $smoke) {
    Write-Host "[verify] Running the laptop smoke test..."
    & powershell -ExecutionPolicy Bypass -File $smoke
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[verify] WARNING: laptop smoke exited $LASTEXITCODE - confirm the only failures are the 7 known environment failures (and the known rotating timing flake), and that section 55 (ADS-B) passes. If any other check fails, the deploy needs a look." -ForegroundColor Yellow
    } else {
        Write-Host "[verify] Laptop smoke passed."
    }
} else {
    Write-Host "[verify] WARNING: run-laptop-smoke.ps1 not found at $smoke - run the laptop smoke test manually." -ForegroundColor Yellow
}
