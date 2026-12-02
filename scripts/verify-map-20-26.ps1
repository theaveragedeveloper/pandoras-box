# Standalone verification for the map 20-26 deploy (runs after the
# deploy script already copied the files and restarted the hub).
# Checks the served homepage and the drawings note round-trip.
# ASCII-only.
$ErrorActionPreference = "Stop"
$base = "http://127.0.0.1:8899"

$page = (curl.exe -s "$base/" --max-time 10) -join "`n"
foreach ($needle in @("site-header.compact", "radio-view-link", "data-radio-group=`"noaa`"", "data-radio-group=`"ham`"", "data-radio-group=`"gmrs`"")) {
    if ($page -notmatch [regex]::Escape($needle)) {
        Write-Host ("[verify] Served homepage is missing {0}" -f $needle) -ForegroundColor Red
        exit 1
    }
}
Write-Host "[verify] Served homepage: compact header rules and Radio tab."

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
$r = Invoke-RestMethod -Uri "$base/api/drawings" -Method Post -ContentType "application/json" -Headers @{ Origin = "$base" } -Body $testDrawing -TimeoutSec 15
$id = $r.drawing.id
Write-Host ("[verify] POST test drawing: id={0}" -f $id)
$list = Invoke-RestMethod -Uri "$base/api/drawings" -TimeoutSec 15
$found = $list.drawings | Where-Object { $_.id -eq $id }
if (-not $found -or $found.note -ne "Deploy test note - delete me") {
    Write-Host "[verify] Test drawing note did not round-trip" -ForegroundColor Red
    exit 1
}
Write-Host "[verify] Test drawing note round-trips through GET /api/drawings."
$del = @{ action = "delete"; id = $id } | ConvertTo-Json
Invoke-RestMethod -Uri "$base/api/drawings" -Method Post -ContentType "application/json" -Headers @{ Origin = "$base" } -Body $del -TimeoutSec 15 | Out-Null
$list2 = Invoke-RestMethod -Uri "$base/api/drawings" -TimeoutSec 15
if ($list2.drawings | Where-Object { $_.id -eq $id }) {
    Write-Host "[verify] Test drawing was NOT deleted" -ForegroundColor Red
    exit 1
}
Write-Host "[verify] Test drawing deleted; live drawings store unchanged."
