# Wi-Fi Remote ID channel hopper (bug-log item 42).
# A forever loop: hop the monitor-mode adapter through channels
# 1, 6, 11 (the 2.4 GHz channels Remote ID beacons use), 2
# seconds each. Runs as the WiFiRID-ChannelHop scheduled task
# (created by wifi-rid-setup.ps1), at startup, as SYSTEM.
# The hub never hops the channel itself: it runs non-admin, and
# WlanHelper needs Administrator.
# ASCII-only.
#
# A single instance only: a second hopper would fight the first
# one over the channel. The named mutex below makes the second
# copy exit at once.
#
# Logging: the start and any WlanHelper failure go to
# C:\Library\search-hub\wifi-rid-hop.log. A hop every 2 seconds
# is not logged (that would flood the file).

param(
    [Parameter(Mandatory = $true)]
    [string]$InterfaceName
)

$ErrorActionPreference = "Continue"
$Hub = "C:\Library\search-hub"
$Log = Join-Path $Hub "wifi-rid-hop.log"
$wlanHelper = "$env:SystemRoot\System32\Npcap\WlanHelper.exe"

function Write-HopLog([string]$msg) {
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    Add-Content -Path $Log -Value ("{0} {1}" -f $ts, $msg) -ErrorAction SilentlyContinue
}

# Single-instance guard: if another hopper is already running,
# exit at once (the mutex is released when this process exits).
$mutex = New-Object System.Threading.Mutex($false, "WiFiRID-ChannelHop")
if (-not $mutex.WaitOne(0)) {
    exit 0
}

Write-HopLog ("hopper started on interface '{0}' (channels 1/6/11, 2 s each)" -f $InterfaceName)

$channels = @(1, 6, 11)
while ($true) {
    foreach ($ch in $channels) {
        & $wlanHelper $InterfaceName channel $ch 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-HopLog ("WlanHelper failed to set channel {0} on '{1}' (exit {2})" -f $ch, $InterfaceName, $LASTEXITCODE)
        }
        Start-Sleep -Seconds 2
    }
}
