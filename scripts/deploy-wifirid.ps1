# Deploy the Wi-Fi Remote ID drone layer (bug-log item 42) to Pandora's Box Mk1.
# The Wi-Fi half of our own tracker: Wi-Fi beacon frames carrying
# ASTM F3411 Remote ID (vendor IE, OUI FA:0B:BC), captured in
# monitor mode via Npcap/scapy (wifirid.py) and served at
# /api/drones alongside the Bluetooth drones (remoteid.py),
# shareable like /api/aircraft.
# Files: wifirid.py, remoteid.py, hub.py, static/map.html,
# tests/smoke_test.py. Copies them into C:\Library\search-hub\,
# pip-installs scapy (warn/continue if offline - the hub still
# starts and reports no_library), then restarts ONLY the hub's
# python (by command-line match - never stop python by name
# while Recoll is indexing) and relaunches it in serving mode
# via CIM.
# Run from the VM: scp this + wifirid.py + remoteid.py + hub.py +
# static/map.html + tests/smoke_test.py to the laptop home dir
# (preserving the static/, tests/ and scripts/ subdirectories),
# then:
# powershell -ExecutionPolicy Bypass -File scripts\deploy-wifirid.ps1
# ASCII-only.
#
# config.json is NOT copied: the live config differs from the
# workspace template. inventory.db, pins.db, drawings.db and
# weather.json are NOT touched.
#
# The Wi-Fi receiver also needs the adapter step, which this
# script does NOT do (it needs Administrator and a monitor-mode
# adapter): install Npcap with the raw 802.11 box checked, plug
# in the Alfa AWUS036NHA, run scripts/wifi-rid-setup.ps1 once as
# Administrator (puts the adapter in monitor mode and creates
# the WiFiRID-ChannelHop scheduled task), and set
# "wifi_rid_interface" in the hub config to the adapter's name.
# Until then the Wi-Fi receiver reports no_device (no interface
# configured) or no_library (scapy not yet installed).
#
# Expected live state after deploy (before the adapter step):
# /api/drones reports the Bluetooth receiver running (connected,
# or no_signal with no drone heard) and a "wifi" sub-object with
# state no_device or no_library and an empty drones list. That IS
# the honest state, not a failure. After the adapter step, the
# wifi sub-object reports connected (or no_signal with no Wi-Fi
# drone heard) and a Wi-Fi Remote ID drone nearby appears on the
# map with a Wi-Fi tag. A drone that broadcasts only over
# Bluetooth will NOT be heard by the Wi-Fi receiver - that is
# the BLE piece (item 38). Do NOT push to GitHub.
#
# After deploy, verify live:
#   /api/health -> ok true, sources 6, plugins 6
#   the served /map has the Drones tab (data-panel="drones"),
#     the panel (id="drones-status") and the layer
#     (drones-points), and the Wi-Fi tag (via Wi-Fi)
#   GET /api/drones -> 200, connected:true, state connected (or
#     no_signal after 60 s with no drone heard), drones [], and
#     a "wifi" object with state no_device / no_library
#     (before the adapter step) or connected / no_signal
#     (after it)
#   GET /api/drones with a spoofed non-localhost Host header ->
#     200 (shareable, like /api/aircraft), not 403
# Then run the laptop smoke test (run-laptop-smoke.ps1): all
# checks pass except the 7 known environment failures (plus the
# known rotating timing flake, which is pre-existing).

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

$files = @(
    @{ Src = "wifirid.py"; Dst = "$Hub\wifirid.py" },
    @{ Src = "remoteid.py"; Dst = "$Hub\remoteid.py" },
    @{ Src = "hub.py"; Dst = "$Hub\hub.py" },
    @{ Src = "static\map.html"; Dst = "$Hub\static\map.html" },
    @{ Src = "tests\smoke_test.py"; Dst = "$Hub\tests\smoke_test.py" },
    @{ Src = "scripts\deploy-wifirid.ps1"; Dst = "$Hub\scripts\deploy-wifirid.ps1" },
    @{ Src = "scripts\wifi-rid-setup.ps1"; Dst = "$Hub\scripts\wifi-rid-setup.ps1" },
    @{ Src = "scripts\wifi-rid-hop.ps1"; Dst = "$Hub\scripts\wifi-rid-hop.ps1" }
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

# The two Python libraries the receivers need: bleak for the
# Bluetooth Remote ID link (remoteid.py, copied by this script
# too) and scapy for the Wi-Fi Remote ID link (wifirid.py). The
# hub still starts without either (each link reports
# no_library), but the receiver cannot run. Warn and continue
# if the laptop is offline.
$py = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
$needPip = @()
foreach ($mod in @("bleak", "scapy")) {
    # A failed import is the expected signal that the module is
    # missing, not a script error. Run it via Start-Process with
    # stderr redirected to a temp file: PowerShell 5.1 turns a
    # native command's stderr into a terminating NativeCommandError
    # under $ErrorActionPreference "Stop", and neither 2>$null nor
    # 2>&1 suppresses it (both verified live 2026-11-30).
    # Start-Process keeps stderr out of PowerShell entirely.
    $errFile = Join-Path $env:TEMP "modcheck-err.txt"
    $outFile = Join-Path $env:TEMP "modcheck-out.txt"
    $proc = Start-Process -FilePath $py -ArgumentList "-c", "import $mod" -Wait -PassThru -NoNewWindow -RedirectStandardError $errFile -RedirectStandardOutput $outFile
    if ($proc.ExitCode -ne 0) { $needPip += $mod }
    Remove-Item $errFile -ErrorAction SilentlyContinue
    Remove-Item $outFile -ErrorAction SilentlyContinue
}
if ($needPip.Count -gt 0) {
    Write-Host ("[deploy] Installing {0} via pip..." -f ($needPip -join " + "))
    & $py -m pip install @needPip
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[deploy] WARNING: pip install failed - the hub will still start, but /api/drones will report no_library for the missing receiver(s). Re-run the pip install when the laptop is online." -ForegroundColor Yellow
    } else {
        Write-Host ("[deploy] {0} installed." -f ($needPip -join " + "))
    }
} else {
    Write-Host "[deploy] bleak + scapy already installed."
}

# Npcap is also required on Windows (the raw 802.11 / monitor
# mode provider scapy uses). It is NOT installed here: it needs
# the GUI installer with the raw 802.11 box checked, and a
# reboot. Report whether it is present so the runner knows.
$wlanHelper = "$env:SystemRoot\System32\Npcap\WlanHelper.exe"
if (Test-Path $wlanHelper) {
    Write-Host "[deploy] Npcap present (WlanHelper found)."
} else {
    Write-Host "[deploy] WARNING: Npcap not found (no WlanHelper.exe) - install Npcap from https://npcap.com/#download with BOTH boxes checked (raw 802.11 traffic + WinPcap API-compatible mode), then reboot. Until then the Wi-Fi receiver cannot capture." -ForegroundColor Yellow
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

# Verify the served /map has the Drones tab, panel and layer,
# plus the Wi-Fi tag (the "via Wi-Fi" footer and the Source line
# in the detail card).
try {
    # curl.exe output arrives as one string per line; join it into
    # one string before matching (a -notmatch on an array returns
    # the non-matching LINES, which is always truthy).
    $page = (curl.exe -s "$base/map" --max-time 10) -join "`n"
    foreach ($needle in @('data-panel="drones"', 'id="drones-status"', 'id="drones-list"', "drones-points", "loadDrones", "via Wi-Fi", "dronesState.wifi")) {
        if ($page -notmatch [regex]::Escape($needle)) {
            Write-Host ("[verify] Served /map is missing {0} - check the deploy" -f $needle) -ForegroundColor Red
            exit 1
        }
    }
    Write-Host "[verify] Served /map: Drones tab, panel, layer and Wi-Fi tag."
} catch {
    Write-Host "[verify] /map check FAILED" -ForegroundColor Red
    exit 1
}

# Verify GET /api/drones: the Bluetooth receiver running
# (connected, or no_signal after a minute with no drone heard)
# with an empty drones list, AND a "wifi" sub-object. Before the
# adapter step the wifi state is no_device (no interface
# configured) or no_library (scapy not yet installed); after the
# adapter step it is connected or no_signal. Never a crash, never
# an invented drone.
try {
    $dr = Invoke-RestMethod -Uri "$base/api/drones" -TimeoutSec 10
    Write-Host ("[verify] /api/drones connected={0} state={1} reason={2}" -f $dr.connected, $dr.state, $dr.reason)
    if ($dr.state -notin @("connected", "no_signal", "no_library", "no_device", "disconnected")) {
        Write-Host "[verify] /api/drones is in an unexpected state - check the deploy" -ForegroundColor Red
        exit 1
    }
    if ($null -eq $dr.wifi) {
        Write-Host "[verify] /api/drones has no wifi sub-object - check the deploy" -ForegroundColor Red
        exit 1
    }
    Write-Host ("[verify] /api/drones wifi connected={0} state={1} reason={2}" -f $dr.wifi.connected, $dr.wifi.state, $dr.wifi.reason)
    if ($dr.wifi.state -notin @("connected", "no_signal", "no_library", "no_device", "disconnected")) {
        Write-Host "[verify] /api/drones wifi is in an unexpected state - check the deploy" -ForegroundColor Red
        exit 1
    }
    if ($dr.drones.Count -ne 0) {
        # A drone heard nearby is a legitimate live sighting, not
        # a deploy failure - a Remote ID drone in range is
        # expected to appear. (The "never an invented drone"
        # invariant is covered by the smoke test section 58, not
        # by this deploy check.)
        Write-Host ("[verify] /api/drones is tracking {0} drone(s) heard nearby." -f $dr.drones.Count)
    }
    if ($dr.connected -eq $true) {
        Write-Host "[verify] /api/drones: receiver running, no drones heard (expected until a Remote ID drone is nearby)."
    } else {
        Write-Host ("[verify] /api/drones: honest not-connected state ({0}) - see the reason above." -f $dr.state)
    }
    if ($dr.wifi.state -eq "no_device") {
        Write-Host "[verify] Wi-Fi receiver: no interface configured yet - run wifi-rid-setup.ps1 as Administrator and set wifi_rid_interface in the hub config."
    } elseif ($dr.wifi.state -eq "no_library") {
        Write-Host "[verify] Wi-Fi receiver: scapy (or Npcap) not installed yet - see the note above."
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
# known ones, and that the new Wi-Fi Remote ID section (58) passes.
$smoke = Join-Path $Hub "scripts\run-laptop-smoke.ps1"
if (Test-Path $smoke) {
    Write-Host "[verify] Running the laptop smoke test..."
    & powershell -ExecutionPolicy Bypass -File $smoke
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[verify] WARNING: laptop smoke exited $LASTEXITCODE - confirm the only failures are the 7 known environment failures (and the known rotating timing flake), and that section 58 (Wi-Fi Remote ID) passes. If any other check fails, the deploy needs a look." -ForegroundColor Yellow
    } else {
        Write-Host "[verify] Laptop smoke passed."
    }
} else {
    Write-Host "[verify] WARNING: run-laptop-smoke.ps1 not found at $smoke - run the laptop smoke test manually." -ForegroundColor Yellow
}
