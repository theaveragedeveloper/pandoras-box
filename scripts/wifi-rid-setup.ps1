# One-time admin setup for Wi-Fi Remote ID (bug-log item 42).
# Puts the monitor-mode Wi-Fi adapter in monitor mode and creates
# the WiFiRID-ChannelHop scheduled task (a startup task that runs
# scripts/wifi-rid-hop.ps1, a forever loop hopping channels 1/6/11
# every 2 seconds). The hub itself cannot do this: it runs
# non-admin, and WlanHelper needs Administrator.
#
# Run ONCE, as Administrator, on the laptop:
#   scp wifi-rid-setup.ps1 + wifi-rid-hop.ps1 to the laptop home dir, then:
#   powershell -ExecutionPolicy Bypass -File wifi-rid-setup.ps1 -InterfaceName "Wi-Fi 2"
# (Use the adapter's name from scapy get_if_list() or Wireshark's
# interface list - usually "Wi-Fi 2" for the second adapter.)
# ASCII-only.
#
# What this script does NOT do:
# - It does NOT install Npcap. Install Npcap once from
#   https://npcap.com/#download with BOTH boxes checked
#   ("Support raw 802.11 traffic (and monitor mode) for
#   wireless adapters" and "Install Npcap in WinPcap
#   API-compatible Mode"), then reboot. If Npcap is missing
#   this script stops and says so.
# - It does NOT set wifi_rid_interface in the hub config. After
#   this script, edit C:\Library\search-hub\config.json and set
#   "wifi_rid_interface" to the same adapter name, then restart
#   the hub (or re-run deploy-wifirid.ps1).
# - It does NOT touch the hotspot. Switching the adapter to
#   monitor mode disconnects THAT adapter from its access
#   point - the laptop's built-in Wi-Fi stays connected and
#   keeps serving the hotspot.
#
# The built-in Wi-Fi is refused: its Windows driver cannot do
# monitor mode (netsh wlan show wirelesscapabilities reports
# "Network monitor mode: Not supported"), so capturing on it
# would hear zero management frames and look like "no signal".
# Use a monitor-mode adapter (Alfa AWUS036NHA, Atheros AR9271).

param(
    [Parameter(Mandatory = $true)]
    [string]$InterfaceName
)

$ErrorActionPreference = "Stop"
$Hub = "C:\Library\search-hub"
$HomeDir = $env:USERPROFILE

# Must run as Administrator (WlanHelper needs it, and so does
# the scheduled-task creation).
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "[setup] This script must run as Administrator. Right-click PowerShell -> Run as administrator, then re-run it." -ForegroundColor Red
    exit 1
}

# Npcap (with WlanHelper) must be installed first. This script
# never installs it - the GUI installer has the raw 802.11 box
# that must be checked, and it needs a reboot.
$wlanHelper = "$env:SystemRoot\System32\Npcap\WlanHelper.exe"
if (-not (Test-Path $wlanHelper)) {
    Write-Host "[setup] Npcap is not installed (no WlanHelper.exe at $wlanHelper)." -ForegroundColor Red
    Write-Host "[setup] Install Npcap from https://npcap.com/#download with BOTH boxes checked (raw 802.11 traffic + WinPcap API-compatible mode), reboot, then re-run this script." -ForegroundColor Red
    exit 1
}
Write-Host "[setup] Npcap present (WlanHelper found)."

# Refuse the built-in Wi-Fi: monitor mode must be Supported for
# the named interface. netsh lists one block per interface,
# starting with "Interface name: <name>"; the "Network monitor
# mode" line inside that block is the answer.
$cap = netsh wlan show wirelesscapabilities
$block = $null
$current = $null
foreach ($line in $cap) {
    if ($line -match '^\s*Interface name:\s*(.+?)\s*$') {
        $current = $Matches[1].Trim()
        if ($current -eq $InterfaceName) { $block = @() }
        continue
    }
    if ($null -ne $block -and $current -eq $InterfaceName) {
        $block += $line
        if ($line -match '^\s*Interface name:\s*') { break }
    }
}
if ($null -eq $block) {
    Write-Host ("[setup] Interface '{0}' not found in netsh wlan show wirelesscapabilities. Check the name (scapy get_if_list() or Wireshark's interface list)." -f $InterfaceName) -ForegroundColor Red
    exit 1
}
$monitorLine = $block | Where-Object { $_ -match 'Network monitor mode' }
if ($null -eq $monitorLine) {
    Write-Host ("[setup] Could not read the monitor-mode capability for '{0}' - the netsh output did not include a 'Network monitor mode' line." -f $InterfaceName) -ForegroundColor Red
    exit 1
}
if ($monitorLine -notmatch 'Supported') {
    Write-Host ("[setup] Interface '{0}' cannot do monitor mode on Windows ({1})." -f $InterfaceName, $monitorLine.Trim()) -ForegroundColor Red
    Write-Host "[setup] This is the built-in Wi-Fi trap: its driver locks monitor mode off. Use a monitor-mode adapter (Alfa AWUS036NHA) and re-run with its name." -ForegroundColor Red
    exit 1
}
Write-Host ("[setup] Interface '{0}' supports monitor mode." -f $InterfaceName)

# Put the adapter in monitor mode. This disconnects THAT adapter
# from its access point; the laptop's built-in Wi-Fi is untouched.
& $wlanHelper $InterfaceName mode monitor
if ($LASTEXITCODE -ne 0) {
    Write-Host ("[setup] WlanHelper failed to set monitor mode on '{0}' (exit {1})." -f $InterfaceName, $LASTEXITCODE) -ForegroundColor Red
    exit 1
}
$mode = (& $wlanHelper $InterfaceName mode) -join " "
if ($mode -notmatch 'monitor') {
    Write-Host ("[setup] Monitor mode did not stick on '{0}' (WlanHelper reports: {1})." -f $InterfaceName, $mode) -ForegroundColor Red
    exit 1
}
Write-Host ("[setup] '{0}' is now in monitor mode." -f $InterfaceName)

# The channel-hop loop script lives with the hub so it survives
# (the home-dir copy is staging). Copy it in, then create the
# startup task that runs it.
$hopSrc = Join-Path $HomeDir "wifi-rid-hop.ps1"
$hopDst = Join-Path $Hub "scripts\wifi-rid-hop.ps1"
if (-not (Test-Path $hopSrc)) {
    Write-Host ("[setup] MISSING wifi-rid-hop.ps1 at {0} - did you scp it first?" -f $hopSrc) -ForegroundColor Red
    exit 1
}
Copy-Item $hopSrc $hopDst -Force
Write-Host ("[setup] wifi-rid-hop.ps1 -> {0}" -f $hopDst)

$taskName = "WiFiRID-ChannelHop"
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "[setup] WiFiRID-ChannelHop task already exists - removing it so the new one is clean."
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
}
# A startup task, running as SYSTEM with highest privileges
# (WlanHelper needs admin), running the forever hop loop.
# -InterfaceName is passed through so the loop hops the right adapter.
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ("-ExecutionPolicy Bypass -WindowStyle Hidden -File `"{0}`" -InterfaceName `"{1}`"" -f $hopDst, $InterfaceName)
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
Write-Host "[setup] WiFiRID-ChannelHop scheduled task created (runs at startup as SYSTEM)."

# Start the hopper now (it also starts itself at every boot).
Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 3
$task = Get-ScheduledTask -TaskName $taskName
Write-Host ("[setup] Task state: {0}." -f $task.State)

Write-Host ""
Write-Host "[setup] Done. Two steps remain (by hand):"
Write-Host ("[setup] 1. Edit {0}\config.json and set `"wifi_rid_interface`": `"{1}`", then restart the hub (or re-run deploy-wifirid.ps1)." -f $Hub, $InterfaceName)
Write-Host "[setup] 2. Check /api/drones: the wifi sub-object should report connected (or no_signal with no Wi-Fi drone heard), with monitor true and channel 1/6/11 hopping."
Write-Host ""
Write-Host "[setup] Verify the adapter (run these in a new PowerShell window):"
Write-Host "[setup]   netsh wlan show wirelesscapabilities"
Write-Host "[setup]   - the adapter must show 'Network monitor mode: Supported'."
Write-Host "[setup]   In Wireshark: Capture -> Options -> the adapter must show a"
Write-Host "[setup]   'Monitor mode' checkbox (checked) - if the checkbox is missing,"
Write-Host "[setup]   the driver does not expose monitor mode and the adapter will"
Write-Host "[setup]   hear no management frames."
